"""Client for any OpenAI-compatible chat API (Cloudflare Workers AI, Claude, OpenAI, Ollama, ...).

Only asks for what they all support: there's no response_format, because JSON modes differ by
provider and model. The prompt asks for JSON and callers validate every field.
"""
import base64
import io
import json
import logging
import re
from urllib.parse import urlsplit

import requests

from app.models import AppSettings

logger = logging.getLogger(__name__)

# Sent explicitly because some providers default to a few hundred tokens and cut answers off;
# leaves room for models that think before answering
MAX_TOKENS = 4096
SAMPLE_READING = 52304


def get_config():
    return {
        'base_url': AppSettings.get('ai_base_url') or '',
        'api_key': AppSettings.get('ai_api_key') or '',
        'model': AppSettings.get('ai_model') or '',
    }


def is_configured(config=None):
    config = config or get_config()
    return bool(config['base_url'] and config['model'])  # local servers need no key


def same_server(url_a, url_b):
    """Whether a saved API key may be reused: never send it to a different server."""
    a, b = urlsplit(url_a), urlsplit(url_b)
    return (a.scheme, a.netloc) == (b.scheme, b.netloc)


def image_part(data, mime_type):
    encoded = base64.b64encode(data).decode('ascii')
    return {'type': 'image_url', 'image_url': {'url': f'data:{mime_type};base64,{encoded}'}}


def _error_text(response):
    """The provider's own explanation, from the error shapes in common use."""
    try:
        data = response.json()
        if isinstance(data, list):
            data = data[0]
        error = data.get('error') or (data.get('errors') or [None])[0]
        detail = error.get('message') if isinstance(error, dict) else error
    except (ValueError, AttributeError, IndexError, KeyError, TypeError):
        detail = None
    return f'AI API error {response.status_code}' + (f': {str(detail)[:200]}' if detail else '')


def _chat(messages, config, timeout):
    """Returns (success, message content or error)"""
    headers = {'Authorization': f"Bearer {config['api_key']}"} if config['api_key'] else {}
    url = f"{config['base_url'].rstrip('/')}/chat/completions"
    body = {'model': config['model'], 'messages': messages, 'max_tokens': MAX_TOKENS}
    try:
        response = requests.post(url, json=body, headers=headers, timeout=timeout)
        if response.status_code == 400 and 'max_completion_tokens' in response.text:
            # Newer OpenAI models renamed the parameter and reject the old one
            body['max_completion_tokens'] = body.pop('max_tokens')
            response = requests.post(url, json=body, headers=headers, timeout=timeout)
    except requests.exceptions.Timeout:
        return False, 'AI API request timed out'
    except requests.exceptions.RequestException as e:
        return False, f'AI API connection error ({type(e).__name__})'

    if response.status_code != 200:
        return False, _error_text(response)
    try:
        return True, response.json()['choices'][0]['message']['content']
    except (ValueError, KeyError, IndexError, TypeError):
        return False, 'AI API returned an unexpected response (check the base URL)'


def extract_json(content):
    """The first JSON object in a model's answer, or None. Copes with thinking, prose and code fences."""
    if isinstance(content, dict):
        return content
    if isinstance(content, list):
        content = ''.join(part.get('text') or '' for part in content if isinstance(part, dict))
    text = re.sub(r'<think>.*?</think>', '', content or '', flags=re.DOTALL)
    for match in re.finditer(r'\{', text):
        try:
            return json.JSONDecoder().raw_decode(text, match.start())[0]
        except ValueError:
            continue
    return None


def ask_json(system, user_content, config=None, timeout=60):
    """Ask for a JSON object; tries once more if the answer isn't one. Returns (success, dict or error)."""
    config = config or get_config()
    if not is_configured(config):
        return False, 'AI is not configured'
    messages = [{'role': 'system', 'content': system}, {'role': 'user', 'content': user_content}]
    for _attempt in range(2):
        success, result = _chat(messages, config, timeout)
        if not success:
            return False, result
        data = extract_json(result)
        if data is not None:
            return True, data
    return False, 'The model did not answer with JSON'


def _sample_photo():
    from PIL import Image, ImageDraw, ImageFont
    image = Image.new('RGB', (640, 240), '#111')
    draw = ImageDraw.Draw(image)
    draw.text((60, 60), f'{SAMPLE_READING}', fill='#f5f5f5', font=ImageFont.load_default(120))
    draw.text((480, 120), 'mi', fill='#f5f5f5', font=ImageFont.load_default(60))
    buffer = io.BytesIO()
    image.save(buffer, 'JPEG')
    return buffer.getvalue()


def test_connection(config):
    """Have the model read a sample odometer photo; tells "no connection" apart from "no photo support"."""
    system = 'Answer with only a JSON object like {"reading": 123}.'
    question = {'type': 'text', 'text': 'What number does this odometer show?'}
    success, result = ask_json(system, [image_part(_sample_photo(), 'image/jpeg'), question], config, timeout=30)
    if success:
        reading = result.get('reading')
        if re.sub(r'\D', '', str(reading)) == str(SAMPLE_READING):
            return True, f'Connected - the model read the sample odometer photo correctly ({SAMPLE_READING})'
        return False, f'Connected, but the model read a sample odometer showing {SAMPLE_READING} as {str(reading)[:50]}'

    text_ok, _result = ask_json(system, 'The odometer shows 7. What is the reading?', config, timeout=30)
    if text_ok:
        return False, f"Texts work, but this model can't read photos ({result})"
    return False, result

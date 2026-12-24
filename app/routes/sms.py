"""Incoming texts from voip.ms (the "SMS/MMS URL Callback" set on each number)."""
import hmac
import re

from flask import Blueprint, abort, request

from app.models import AppSettings
from app.services import sms_inbox

bp = Blueprint('sms', __name__, url_prefix='/api/sms')

# Filled in by voip.ms for every message
CALLBACK_QUERY = 'to={TO}&from={FROM}&message={MESSAGE}&files={MEDIA}&id={ID}'


def _param(name):
    """A callback parameter, or '' if voip.ms left the {PLACEHOLDER} as it was."""
    value = request.args.get(name, '').strip()
    return '' if re.fullmatch(r'\{[A-Z]+\}', value) else value


@bp.route('/<secret>')
def incoming(secret):
    """voip.ms can't log in or sign requests, so the secret in the URL is what authenticates it."""
    expected = AppSettings.get('sms_webhook_secret') or ''
    if not expected or not hmac.compare_digest(secret.encode(), expected.encode()) or not sms_inbox.is_enabled():
        abort(404)

    sms_inbox.receive(
        from_number=_param('from'),
        to_number=_param('to'),
        # Not through _param: a text that happens to look like "{HELLO}" is still a text
        body=request.args.get('message', ''),
        media_urls=re.findall(r'https?://[^\s,]+', _param('files')),
        provider_id=_param('id'),
    )
    # voip.ms retries until it reads exactly this
    return 'ok', 200, {'Content-Type': 'text/plain'}

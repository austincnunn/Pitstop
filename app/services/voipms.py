"""voip.ms SMS client: sending texts and checking the account.

API: GET https://voip.ms/api/v1/rest.php with api_username, api_password and method.
Every response is JSON with a `status` that is "success" or an error code.
"""
import logging
import re

import requests

from app.models import AppSettings

logger = logging.getLogger(__name__)

API_URL = 'https://voip.ms/api/v1/rest.php'
SMS_MAX_LENGTH = 160
MMS_MAX_LENGTH = 2048

ERRORS = {
    'invalid_credentials': 'Wrong API username or password',
    'api_not_enabled': 'API access is turned off in your voip.ms account',
    'ip_not_enabled': "This server's IP address is not on the voip.ms API allowlist",
    'sms_apply_regulations': 'Blocked by SMS regulations (the number may need 10DLC registration)',
    'limit_reached': 'voip.ms daily message limit reached',
    'sms_failed': 'voip.ms could not deliver the message',
}


def normalize_phone(value):
    """A US/Canada number as 10 digits, or None if it isn't one."""
    digits = re.sub(r'\D', '', value or '')
    if len(digits) == 11 and digits[0] == '1':
        digits = digits[1:]
    return digits if re.fullmatch(r'[2-9]\d{9}', digits) else None


class VoipMsService:
    """Service for interacting with the voip.ms API"""

    TIMEOUT = 20

    @staticmethod
    def get_config():
        return {
            'username': AppSettings.get('voipms_api_username') or '',
            'password': AppSettings.get('voipms_api_password') or '',
        }

    @classmethod
    def _call(cls, method, config=None, **params):
        """Call an API method; returns (success, response dict or error message)"""
        config = config or cls.get_config()
        if not (config['username'] and config['password']):
            return False, 'voip.ms is not configured'

        try:
            response = requests.get(API_URL, params={
                'api_username': config['username'],
                'api_password': config['password'],
                'method': method,
                **params,
            }, timeout=cls.TIMEOUT)
            data = response.json()
        except requests.exceptions.Timeout:
            return False, 'voip.ms API request timed out'
        except ValueError:
            return False, 'voip.ms API returned an invalid response'
        except requests.exceptions.RequestException as e:
            # The exception text contains the URL, and so the API password: keep it out of messages and logs
            return False, f'voip.ms API connection error ({type(e).__name__})'

        status = data.get('status') if isinstance(data, dict) else None
        if status != 'success':
            return False, ERRORS.get(status, f'voip.ms API error: {status}')
        return True, data

    @classmethod
    def send_sms(cls, did, to, message):
        """Text `to` from `did`, one of the account's numbers. Returns (success, error)."""
        did, to = normalize_phone(did), normalize_phone(to)
        if not did or not to:
            return False, 'Invalid phone number'
        # Over 160 characters voip.ms rejects sendSMS; a text-only MMS takes up to 2048
        method = 'sendSMS' if len(message) <= SMS_MAX_LENGTH else 'sendMMS'
        success, result = cls._call(method, did=did, dst=to, message=message[:MMS_MAX_LENGTH])
        return success, None if success else result

    @classmethod
    def test_connection(cls, config=None):
        """Check the credentials and report which numbers can receive texts."""
        success, result = cls._call('getDIDsInfo', config=config)
        if not success:
            return False, result
        enabled = [d.get('did') for d in result.get('dids') or [] if str(d.get('sms_enabled')) == '1']
        if not enabled:
            return True, 'Connected, but SMS is not enabled on any of your numbers'
        return True, f"Connected - SMS is enabled on {', '.join(map(str, enabled))}"

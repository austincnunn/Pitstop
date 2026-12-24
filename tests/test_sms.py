"""Tests for texting Pitstop through voip.ms."""
import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests

from app import db
from app.models import AppSettings, SmsMessage, User
from app.services import sms_inbox
from app.services.voipms import VoipMsService, normalize_phone

SECRET = 'top-secret'
PHONE = '5551234567'
DID = '5559876543'


@pytest.fixture
def sms(app, test_user, monkeypatch):
    """SMS switched on, with outgoing calls captured."""
    AppSettings.set('sms_enabled', 'true')
    AppSettings.set('sms_webhook_secret', SECRET)
    test_user.phone_number = PHONE
    db.session.commit()
    # Still a thread, as in production (no request, no logged-in user), but waited for
    dispatch = sms_inbox.dispatch
    monkeypatch.setattr(sms_inbox, 'dispatch', lambda user_id: dispatch(user_id).join())
    with patch.object(VoipMsService, 'send_sms', return_value=(True, None)) as send, \
            patch.object(sms_inbox.NotificationService, 'send_notification', return_value=(True, None)) as notify:
        yield MagicMock(send=send, notify=notify)


def text(client, message='ping', secret=SECRET, **params):
    query = {'to': DID, 'from': PHONE, 'message': message, 'files': '', 'id': '1', **params}
    return client.get(f'/api/sms/{secret}', query_string=query)


@pytest.mark.parametrize('value,expected', [
    ('(555) 123-4567', PHONE), ('+1 555 123 4567', PHONE), ('15551234567', PHONE),
    ('123', None), ('', None), (None, None), ('+44 20 7946 0958', None), ('1551234567', None),
])
def test_normalize_phone(value, expected):
    assert normalize_phone(value) == expected


class TestIncoming:
    def test_ping_pong(self, client, sms):
        response = text(client, ' Ping ')
        assert response.status_code == 200 and response.data == b'ok'
        sms.send.assert_called_once_with(DID, PHONE, 'pong')
        assert SmsMessage.query.one().status == 'done'

    @pytest.mark.parametrize('secret', ['wrong', 'wröng'])
    def test_wrong_secret(self, client, sms, secret):
        assert text(client, secret=secret).status_code == 404
        assert SmsMessage.query.count() == 0

    def test_disabled(self, client, sms):
        AppSettings.set('sms_enabled', 'false')
        assert text(client).status_code == 404

    def test_no_secret_configured(self, client, sms):
        AppSettings.set('sms_webhook_secret', '')
        assert text(client, secret='x').status_code == 404

    def test_unknown_sender_gets_no_reply(self, client, sms):
        assert text(client, **{'from': '5550000000'}).data == b'ok'
        assert SmsMessage.query.count() == 0
        sms.send.assert_not_called()
        assert json.loads(AppSettings.get('sms_last_received'))['known'] is False

    def test_missing_sender_does_not_match_users_without_a_number(self, client, sms):
        text(client, **{'from': ''})
        assert SmsMessage.query.count() == 0

    def test_redelivery_is_ignored(self, client, sms):
        text(client)
        assert text(client).data == b'ok'
        assert SmsMessage.query.count() == 1
        sms.send.assert_called_once()

    def test_unexpanded_placeholders_are_not_values(self, client, sms):
        """Otherwise every message would share the id "{ID}" and look like a redelivery."""
        text(client, id='{ID}', files='{MEDIA}')
        text(client, id='{ID}', files='{MEDIA}')
        assert [json.loads(m.media_urls) for m in SmsMessage.query.all()] == [[], []]

    def test_photos(self, client, sms):
        urls = ['https://voip.ms/media.php?map=a==', 'https://voip.ms/media.php?map=b==']
        text(client, '', files=','.join(urls))
        assert json.loads(SmsMessage.query.one().media_urls) == urls
        assert 'photos' in sms.send.call_args.args[2]

    def test_daily_limit(self, client, sms, monkeypatch):
        monkeypatch.setattr(sms_inbox, 'DAILY_LIMIT', 1)
        text(client, id='1')
        assert text(client, id='2').data == b'ok'
        assert SmsMessage.query.count() == 1


class TestOrder:
    """One text at a time per user, oldest first."""

    def add(self, user, status='received', **kw):
        message = SmsMessage(user_id=user.id, from_number=PHONE, body='ping', status=status, **kw)
        db.session.add(message)
        db.session.commit()
        return message.id

    def test_oldest_first_and_only_once(self, app, test_user):
        first, second = self.add(test_user), self.add(test_user)
        assert sms_inbox._claim_next(test_user.id).id == first
        assert sms_inbox._claim_next(test_user.id) is None  # first is still being handled
        db.session.get(SmsMessage, first).status = 'done'
        db.session.commit()
        assert sms_inbox._claim_next(test_user.id).id == second

    def test_stuck_text_does_not_block_forever(self, app, test_user):
        self.add(test_user, 'processing', started_at=datetime.utcnow() - timedelta(minutes=11))
        waiting = self.add(test_user)
        assert sms_inbox._claim_next(test_user.id).id == waiting

    def test_leftover_text_is_skipped(self, app, test_user):
        self.add(test_user, created_at=datetime.utcnow() - timedelta(hours=2))
        assert sms_inbox._claim_next(test_user.id) is None


class TestReplies:
    def test_falls_back_to_notification(self, client, sms, test_user):
        sms.send.return_value = (False, 'blocked')
        sent = []
        sms.notify.side_effect = lambda user, title, body: sent.append((user.id, title, body)) or (True, None)
        text(client)
        assert sent == [(test_user.id, 'Pitstop', 'pong')]
        assert SmsMessage.query.one().status == 'done'

    def test_notification_only(self, client, sms):
        AppSettings.set('sms_reply_via', 'notification')
        text(client)
        sms.send.assert_not_called()
        sms.notify.assert_called_once()

    def test_both_fail(self, client, sms):
        sms.send.return_value = (False, 'blocked')
        sms.notify.return_value = (False, 'SMTP not configured')
        assert text(client).data == b'ok'
        message = SmsMessage.query.one()
        assert message.status == 'failed'
        assert 'blocked' in message.error and 'SMTP' in message.error

    def test_crash_is_recorded(self, client, sms):
        sms.send.side_effect = RuntimeError
        assert text(client).data == b'ok'
        assert SmsMessage.query.one().status == 'failed'


class TestVoipMsApi:
    @pytest.fixture(autouse=True)
    def credentials(self, app):
        AppSettings.set('voipms_api_username', 'me@example.com')
        AppSettings.set('voipms_api_password', 'hunter2')

    @pytest.mark.parametrize('length,method', [(160, 'sendSMS'), (161, 'sendMMS')])
    def test_send(self, length, method):
        with patch('app.services.voipms.requests.get') as get:
            get.return_value.json.return_value = {'status': 'success', 'sms': '1'}
            assert VoipMsService.send_sms(DID, '+1' + PHONE, 'x' * length) == (True, None)
        params = get.call_args.kwargs['params']
        assert (params['method'], params['did'], params['dst']) == (method, DID, PHONE)

    def test_api_error(self):
        with patch('app.services.voipms.requests.get') as get:
            get.return_value.json.return_value = {'status': 'ip_not_enabled'}
            ok, error = VoipMsService.send_sms(DID, PHONE, 'hi')
        assert not ok and 'IP' in error

    def test_password_stays_out_of_errors(self):
        error = requests.exceptions.ConnectionError('https://voip.ms/?api_password=hunter2')
        with patch('app.services.voipms.requests.get', side_effect=error):
            assert 'hunter2' not in VoipMsService.send_sms(DID, PHONE, 'hi')[1]

    def test_connection_lists_sms_numbers(self, admin_client):
        with patch('app.services.voipms.requests.get') as get:
            get.return_value.json.return_value = {'status': 'success', 'dids': [
                {'did': DID, 'sms_enabled': '1'}, {'did': '5550001111', 'sms_enabled': '0'}]}
            data = admin_client.post('/api/voipms/test').get_json()
        assert data['success'] and DID in data['message'] and '5550001111' not in data['message']

    def test_connection_is_admin_only(self, auth_client):
        assert auth_client.post('/api/voipms/test').status_code == 403


class TestSettings:
    def test_admin_saves_and_sees_callback_url(self, admin_client):
        form = {'sms_enabled': 'on', 'voipms_api_username': 'me@example.com', 'voipms_api_password': 'hunter2'}
        admin_client.post('/auth/sms-settings', data=form)
        secret = AppSettings.get('sms_webhook_secret')
        page = admin_client.get('/auth/settings').get_data(as_text=True)
        assert f'/api/sms/{secret}?to={{TO}}' in page
        assert 'hunter2' not in page

        # Blank password and no "new URL" tick keep both as they were
        admin_client.post('/auth/sms-settings', data={**form, 'voipms_api_password': ''})
        assert AppSettings.get('voipms_api_password') == 'hunter2'
        assert AppSettings.get('sms_webhook_secret') == secret
        admin_client.post('/auth/sms-settings', data={**form, 'sms_new_secret': 'on'})
        assert AppSettings.get('sms_webhook_secret') != secret

    def test_not_for_regular_users(self, auth_client, sms):
        auth_client.post('/auth/sms-settings', data={})
        assert AppSettings.get('sms_enabled') == 'true'
        assert SECRET not in auth_client.get('/auth/settings').get_data(as_text=True)

    def test_phone_number(self, auth_client, test_user):
        def save(number):
            auth_client.post('/auth/notifications', data={'phone_number': number})
            db.session.refresh(test_user)
            return test_user.phone_number

        assert save('(555) 123-4567') == PHONE
        assert save('nope') == PHONE
        User.query.filter_by(username='admin').one().phone_number = '5552223333'
        db.session.commit()
        assert save('555-222-3333') == PHONE
        assert save('') is None

    def test_deleting_a_user_deletes_their_texts(self, client, sms, test_user):
        text(client)
        db.session.delete(test_user)
        db.session.commit()
        assert SmsMessage.query.count() == 0

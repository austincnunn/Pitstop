"""Tests for turning texts into entries, and for the AI client behind it."""
import json
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests

from app import db
from app.models import AppSettings, Expense, FuelLog, SmsDraft, Vehicle
from app.services import ai, sms_agent

CONFIG = {'base_url': 'https://ai.example.com/v1', 'api_key': 'key', 'model': 'm'}


@pytest.fixture
def chat(app, test_user, sample_vehicle):
    """Send a text, with the model's answer to it given as keywords."""
    test_user.volume_unit, test_user.distance_unit, test_user.consumption_unit = 'us_gal', 'mi', 'mpg_us'
    db.session.commit()

    def send(text, error=None, **answer):
        result = (False, error) if error else (True, answer)
        with patch.object(ai, 'ask_json', return_value=result) as ask:
            reply = sms_agent.handle(test_user, text)
        send.prompt = ask.call_args.args[0] if ask.called else None
        return reply
    return send


FUEL = {'kind': 'fuel', 'volume': 12.4, 'total_cost': 41, 'odometer': 52300}


class TestFuel:
    def test_nothing_saved_until_yes(self, chat, sample_vehicle):
        reply = chat('12.4 gal $41 at 52300', **FUEL)
        assert reply.startswith('Fuel for Test Car: 12.4 gal, £41.00, 52,300 mi, regular, ')
        assert reply.endswith('Reply Y to save, N to cancel.')
        assert FuelLog.query.count() == 0

        assert chat('Y').startswith('Saved. Fuel for Test Car')
        log = FuelLog.query.one()
        assert (log.vehicle_id, log.volume, log.total_cost, log.odometer, log.price_per_unit) == \
            (sample_vehicle.id, 12.4, 41, 52300, 3.306)
        assert log.is_full_tank and log.date == date.today() and log.fuel_grade == 'regular'

    def test_yes_twice_saves_once(self, chat):
        chat('fuel', **FUEL)
        chat('yes')
        assert 'nothing to save' in chat('yes')
        assert FuelLog.query.count() == 1

    def test_no(self, chat):
        chat('fuel', **FUEL)
        assert 'nothing was saved' in chat('N')
        assert 'nothing to save' in chat('Y')
        assert FuelLog.query.count() == 0

    def test_asks_for_what_is_missing(self, chat):
        assert "What's the odometer reading?" in chat('12.4 gal $41', kind='fuel', volume=12.4, total_cost=41)
        assert "Can't save yet" in chat('Y')
        # An answer holding only the change is merged into the draft
        assert 'Reply Y' in chat('52300', kind='fuel', odometer=52300)
        assert "What's the odometer reading?" in chat.prompt
        chat('Y')
        assert FuelLog.query.one().volume == 12.4

    def test_correction(self, chat):
        chat('fuel', **FUEL)
        assert '14.2 gal' in chat('no, 14.2 gal', **{**FUEL, 'volume': 14.2})
        chat('Y')
        assert FuelLog.query.one().volume == 14.2

    def test_new_entry_says_the_old_draft_is_gone(self, chat):
        chat('fuel', **FUEL)
        reply = chat('parking $5', kind='expense', new_entry=True, cost=5, category='parking', description='Parking')
        assert reply.startswith('(Dropped the unsaved fuel entry.) Expense')
        chat('Y')
        assert FuelLog.query.count() == 0 and Expense.query.one().cost == 5

    def test_expired_draft_cannot_be_saved(self, chat):
        chat('fuel', **FUEL)
        SmsDraft.query.one().updated_at = datetime.utcnow() - timedelta(hours=25)
        db.session.commit()
        assert 'nothing to save' in chat('Y')

    def test_consumption_in_saved_reply(self, chat, sample_fuel_log):
        chat('fuel', **{**FUEL, 'odometer': 10310, 'volume': 10})
        assert chat('Y').endswith('31 MPG.')

    def test_warnings(self, chat, sample_fuel_log):
        reply = chat('fuel', **{**FUEL, 'odometer': 5230, 'price_per_unit': 2})
        assert 'the last reading was 10,000' in reply
        assert '12.4 x 2 is 24.80' in reply
        assert 'last reading' not in chat('last year', **{**FUEL, 'odometer': 5230, 'date': '2024-01-01'})

    def test_trip_meter_vehicle(self, chat, sample_vehicle):
        sample_vehicle.mileage_mode = 'trip'
        db.session.commit()
        assert 'trip meter reading' in chat('fuel', **FUEL)
        assert '310 mi trip' in chat('310', kind='fuel', trip_reading=310)
        chat('Y')
        log = FuelLog.query.one()
        assert (log.trip_reading, log.odometer) == (310, 310)


class TestVehicles:
    def test_asks_which(self, chat, test_user, sample_vehicle):
        other = Vehicle(owner_id=test_user.id, name='Truck', vehicle_type='truck')
        db.session.add(other)
        db.session.commit()
        assert 'Which vehicle: ' in chat('fuel', **FUEL)
        assert 'Fuel for Truck' in chat('truck', kind='fuel', vehicle_id=other.id)

    def test_other_users_vehicle_is_refused(self, chat, admin_user):
        theirs = Vehicle(owner_id=admin_user.id, name='Theirs', vehicle_type='car')
        db.session.add(theirs)
        db.session.commit()
        assert 'Theirs' not in chat('fuel', **{**FUEL, 'vehicle_id': theirs.id})
        assert 'Theirs' not in chat.prompt

    def test_no_vehicles(self, app, admin_user):
        assert 'Add a vehicle' in sms_agent.handle(admin_user, 'fuel')


class TestExpense:
    def test_save(self, chat):
        reply = chat('oil change $89 at Jiffy Lube', kind='expense', cost=89, category='maintenance',
                     description='Oil change', vendor='Jiffy Lube')
        assert 'Expense for Test Car: £89.00, Oil change, maintenance, ' in reply
        chat('Y')
        expense = Expense.query.one()
        assert (expense.cost, expense.category, expense.description, expense.vendor) == \
            (89, 'maintenance', 'Oil change', 'Jiffy Lube')

    def test_defaults(self, chat):
        assert 'What did it cost?' in chat('parking', kind='expense', category='made-up')
        chat('5', kind='expense', cost=5)
        chat('Y')
        assert (Expense.query.one().category, Expense.query.one().description) == ('other', 'Other')


class TestBadAnswers:
    @pytest.mark.parametrize('field,value', [
        ('volume', 'lots'), ('volume', -5), ('volume', float('nan')), ('volume', True), ('volume', [1]),
        ('odometer', 1e12), ('date', 'yesterday'), ('date', '2999-01-01'), ('vehicle_id', 999),
        ('vehicle_id', float('inf')), ('fuel_grade', 'rocket'), ('station', {'a': 1}), ('is_full_tank', 'no'),
    ])
    def test_dropped(self, field, value):
        assert sms_agent.clean({'kind': 'fuel', field: value}, {1: None}) == {'kind': 'fuel'}

    def test_number_text(self):
        assert sms_agent.clean({'kind': 'fuel', 'total_cost': '$1,041.50'}, {})['total_cost'] == 1041.5

    def test_unrelated_text(self, chat):
        assert "didn't get that" in chat('hello', kind='none')
        chat('fuel', **FUEL)
        assert 'Still waiting: Fuel' in chat('hello', kind='none')

    def test_ai_failure_keeps_the_draft(self, chat):
        chat('fuel', **FUEL)
        assert 'Try again' in chat('14 gal', error='AI API error 500')
        assert chat('Y').startswith('Saved')

    def test_ai_not_configured(self, chat, test_user):
        assert 'admin' in sms_agent.handle(test_user, 'fuel')


def test_whole_round_trip(client, app, test_user, sample_vehicle, monkeypatch):
    """Callback, thread, AI, reply. Fails if anything needs a request or a logged-in user."""
    from app.services import sms_inbox
    from app.services.voipms import VoipMsService
    for key, value in {'sms_enabled': 'true', 'sms_webhook_secret': 's', 'ai_base_url': CONFIG['base_url'],
                       'ai_model': 'm'}.items():
        AppSettings.set(key, value)
    test_user.phone_number = '5551234567'
    db.session.commit()
    dispatch = sms_inbox.dispatch
    monkeypatch.setattr(sms_inbox, 'dispatch', lambda user_id: dispatch(user_id).join())
    with patch.object(VoipMsService, 'send_sms', return_value=(True, None)) as send, \
            patch('app.services.ai.requests.post', return_value=answer(json.dumps(FUEL))):
        for number, message in enumerate(['12.4 gal $41 at 52300', 'Y']):
            client.get('/api/sms/s', query_string={
                'to': '5559876543', 'from': '5551234567', 'message': message, 'id': number})
    assert [call.args[2][:5] for call in send.call_args_list] == ['Fuel ', 'Saved']
    assert FuelLog.query.count() == 1


def answer(content, status=200, **body):
    response = MagicMock(status_code=status, text=json.dumps(body))
    response.json.return_value = body or {'choices': [{'message': {'content': content}}]}
    return response


class TestAiClient:
    @pytest.mark.parametrize('content', [
        '{"a": {"b": 1}}', '```json\n{"a": {"b": 1}}\n```', 'Sure {x}! {"a": {"b": 1}} Anything else?',
        '<think>{"a": 2}</think>{"a": {"b": 1}}', {'a': {'b': 1}}, [{'type': 'text', 'text': '{"a": {"b": 1}}'}],
    ])
    def test_extract_json(self, content):
        assert ai.extract_json(content) == {'a': {'b': 1}}

    @pytest.mark.parametrize('content', [None, '', 'no', '{oops', '[1]'])
    def test_no_json(self, content):
        assert ai.extract_json(content) is None

    def test_request(self):
        with patch('app.services.ai.requests.post', return_value=answer('{}')) as post:
            assert ai.ask_json('sys', 'hi', CONFIG) == (True, {})
        assert post.call_args.args[0] == 'https://ai.example.com/v1/chat/completions'
        assert post.call_args.kwargs['headers'] == {'Authorization': 'Bearer key'}

    def test_retries_bad_json_once(self):
        with patch('app.services.ai.requests.post', side_effect=[answer('hm'), answer('{"a": 1}')]):
            assert ai.ask_json('sys', 'hi', CONFIG) == (True, {'a': 1})
        with patch('app.services.ai.requests.post', return_value=answer('hm')) as post:
            assert not ai.ask_json('sys', 'hi', CONFIG)[0]
        assert post.call_count == 2

    def test_renamed_token_parameter(self):
        rejected = answer(None, 400, error={'message': "Use 'max_completion_tokens' instead."})
        with patch('app.services.ai.requests.post', side_effect=[rejected, answer('{}')]) as post:
            assert ai.ask_json('sys', 'hi', CONFIG)[0]
        assert 'max_tokens' not in post.call_args.kwargs['json']

    @pytest.mark.parametrize('body,expected', [
        ({'error': {'message': 'No such model'}}, 'AI API error 404: No such model'),
        ({'errors': [{'message': 'Bad account'}]}, 'AI API error 404: Bad account'),
        ({'detail': 'x'}, 'AI API error 404'),
    ])
    def test_errors(self, body, expected):
        with patch('app.services.ai.requests.post', return_value=answer(None, 404, **body)):
            assert ai.ask_json('sys', 'hi', CONFIG) == (False, expected)

    def test_connection_error(self):
        with patch('app.services.ai.requests.post', side_effect=requests.exceptions.ConnectionError):
            assert not ai.ask_json('sys', 'hi', CONFIG)[0]

    @pytest.mark.parametrize('answers,ok,expected', [
        ([answer('{"reading": "52,304"}')], True, 'correctly'),
        ([answer('{"reading": 52384}')], False, 'as 52384'),
        ([answer(None, 400, error={'message': 'no images'}), answer('{"reading": 7}')], False, "can't read photos"),
        ([answer(None, 401), answer(None, 401)], False, '401'),
    ])
    def test_connection_test(self, answers, ok, expected):
        with patch('app.services.ai.requests.post', side_effect=answers):
            success, message = ai.test_connection(CONFIG)
        assert success is ok and expected in message


class TestAiSettings:
    def save(self, client, **form):
        return client.post('/auth/ai-settings', data={
            'ai_base_url': CONFIG['base_url'] + '/', 'ai_model': 'm', 'ai_api_key': '', **form})

    def test_key_is_kept_hidden_and_tied_to_its_server(self, admin_client):
        self.save(admin_client, ai_api_key='sk-secret')
        self.save(admin_client, ai_model='m2')
        assert ai.get_config() == {'base_url': CONFIG['base_url'], 'api_key': 'sk-secret', 'model': 'm2'}
        assert 'sk-secret' not in admin_client.get('/auth/settings').get_data(as_text=True)

        with patch.object(ai, 'test_connection', return_value=(True, 'ok')) as test:
            admin_client.post('/api/ai/test', data={'ai_base_url': CONFIG['base_url'], 'ai_model': 'm'})
            assert test.call_args.args[0]['api_key'] == 'sk-secret'
            admin_client.post('/api/ai/test', data={'ai_base_url': 'https://evil.example', 'ai_model': 'm'})
            assert test.call_args.args[0]['api_key'] == ''

        self.save(admin_client, ai_base_url='https://other.example/v1')
        assert ai.get_config()['api_key'] == ''

    def test_admin_only(self, auth_client):
        self.save(auth_client)
        assert not ai.is_configured()
        assert auth_client.post('/api/ai/test').status_code == 403

    def test_bad_url(self, admin_client):
        self.save(admin_client, ai_base_url='file:///etc/passwd')
        assert not ai.is_configured()

"""Tests for filling in the fuel form from photos."""
import io
from unittest.mock import patch

import pytest
from PIL import Image

from app import db
from app.models import AppSettings, FuelLog, Vehicle
from app.services import ai, photo_reader

ANSWER = {'volume': 12.4, 'price_per_unit': 3.299, 'total_cost': 40.91, 'odometer': 52304, 'trip_reading': 301.5,
          'fuel_grade': 'plus', 'date': '2026-01-05', 'station': 'Shell'}


def photo(fmt='JPEG', size=(40, 20), **kw):
    buffer = io.BytesIO()
    Image.new('RGB', size, 'red').save(buffer, fmt, **kw)
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def configured(app):
    AppSettings.set('ai_base_url', 'https://ai.example.com/v1')
    AppSettings.set('ai_model', 'm')
    photo_reader._used.clear()


def read(client, vehicle, answer=None, photos=1, data=None):
    files = [(io.BytesIO(data or photo()), f'{n}.jpg') for n in range(photos)]
    result = answer if isinstance(answer, tuple) else (True, ANSWER if answer is None else answer)
    with patch.object(ai, 'ask_json', return_value=result) as ask:
        response = client.post('/fuel/read-photos', data={'vehicle_id': vehicle.id, 'photos': files})
    read.ask = ask
    return response


class TestReadPhotos:
    def test_fields(self, auth_client, sample_vehicle):
        data = read(auth_client, sample_vehicle, photos=2).get_json()
        assert data == {'success': True, 'warnings': [],
                        'fields': {k: v for k, v in ANSWER.items() if k != 'trip_reading'}}
        assert [part['type'] for part in read.ask.call_args.args[1]] == ['image_url', 'image_url', 'text']
        assert FuelLog.query.count() == 0

    def test_trip_meter_vehicle(self, auth_client, sample_vehicle):
        sample_vehicle.mileage_mode = 'trip'
        db.session.commit()
        fields = read(auth_client, sample_vehicle).get_json()['fields']
        assert fields['trip_reading'] == 301.5 and 'odometer' not in fields

    def test_bad_values_dropped_and_total_worked_out(self, auth_client, sample_vehicle):
        fields = read(auth_client, sample_vehicle, {'volume': '10', 'price_per_unit': 3, 'odometer': 'blurry',
                                                    'notes': '<b>', 'vehicle_id': 99}).get_json()['fields']
        assert fields == {'volume': 10, 'price_per_unit': 3, 'total_cost': 30}

    def test_warnings(self, auth_client, sample_vehicle, sample_fuel_log):
        data = read(auth_client, sample_vehicle, {'odometer': 5230}).get_json()
        assert 'the last reading was 10,000' in data['warnings'][0]

    @pytest.mark.parametrize('total', [40.91, 52.91])  # with the wash left out by the model, or missed by it
    def test_car_wash_is_left_out(self, auth_client, sample_vehicle, total):
        data = read(auth_client, sample_vehicle,
                    {**ANSWER, 'total_cost': total, 'other_cost': 12, 'other_items': 'car wash'}).get_json()
        assert data['fields']['total_cost'] == 40.91
        assert data['warnings'] == ['Left out £12.00 for car wash.']
        assert 'other_cost' not in data['fields']
        assert 'car wash' in read.ask.call_args.args[0]

    def test_unexplained_difference_is_flagged(self, auth_client, sample_vehicle):
        data = read(auth_client, sample_vehicle, {**ANSWER, 'total_cost': 52.91}).get_json()
        assert data['fields']['total_cost'] == 52.91 and 'Check: ' in data['warnings'][0]

    def test_other_users_vehicle(self, auth_client, admin_user):
        vehicle = Vehicle(owner_id=admin_user.id, name='Theirs', vehicle_type='car')
        db.session.add(vehicle)
        db.session.commit()
        assert read(auth_client, vehicle).status_code == 403
        read.ask.assert_not_called()

    def test_needs_login(self, client, sample_vehicle):
        assert read(client, sample_vehicle).status_code == 302

    @pytest.mark.parametrize('kwargs', [{'photos': 0}, {'photos': 5}, {'data': b'%PDF-1.4 not a photo'}])
    def test_bad_upload(self, auth_client, sample_vehicle, kwargs):
        assert read(auth_client, sample_vehicle, **kwargs).status_code == 400
        read.ask.assert_not_called()

    def test_daily_limit(self, auth_client, sample_vehicle, monkeypatch):
        monkeypatch.setattr(photo_reader, 'DAILY_LIMIT', 1)
        assert read(auth_client, sample_vehicle).status_code == 200
        assert read(auth_client, sample_vehicle).status_code == 429
        read.ask.assert_not_called()

    def test_provider_error_is_only_for_admins(self, auth_client, sample_vehicle):
        response = read(auth_client, sample_vehicle, (False, 'AI API error 401: bad key'))
        assert response.status_code == 502 and '401' not in response.get_json()['error']

    def test_not_configured(self, auth_client, sample_vehicle):
        AppSettings.set('ai_model', '')
        assert read(auth_client, sample_vehicle).status_code == 400


class TestPreparePhoto:
    def test_upright_small_and_without_location(self):
        exif = Image.Exif()
        exif[0x0112] = 6  # rotated 90 degrees
        exif.get_ifd(0x8825)[1] = 'N'  # GPS
        with Image.open(io.BytesIO(photo_reader.prepare_photo(photo(size=(4000, 3000), exif=exif)))) as image:
            assert image.format == 'JPEG' and image.size == (1500, 2000)
            assert not image.getexif() and 'exif' not in image.info

    @pytest.mark.parametrize('fmt', ['PNG', 'WEBP', 'GIF'])
    def test_formats(self, fmt):
        assert photo_reader.prepare_photo(photo(fmt))

    def test_rejects(self, monkeypatch):
        assert photo_reader.prepare_photo(b'nope') is None
        assert photo_reader.prepare_photo(photo()[:200]) is None
        assert photo_reader.prepare_photo(photo('TIFF')) is None
        monkeypatch.setattr(photo_reader, 'MAX_PIXELS', 100)
        assert photo_reader.prepare_photo(photo()) is None


def test_offered_only_when_configured_and_not_when_editing(auth_client, sample_vehicle, sample_fuel_log):
    def offered(url):
        return b'id="fuel-photos"' in auth_client.get(url).data
    assert offered('/fuel/new') and offered('/fuel/quick')
    assert not offered(f'/fuel/{sample_fuel_log.id}/edit')
    AppSettings.set('ai_model', '')
    assert not offered('/fuel/new') and not offered('/fuel/quick')

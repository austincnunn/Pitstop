"""Turns texts into fuel logs and expenses.

The AI model only fills in a draft. Everything it returns is validated here, and nothing is
saved until the user answers Y.

Runs on a background thread with no request, so no translated strings (gettext needs a request).
"""
import json
import logging
import math
from datetime import date, datetime, timedelta

from app import db
from app.models import (
    EXPENSE_CATEGORIES, FUEL_GRADES, TRIP_METER_ROLLOVER, Expense, SmsDraft, get_currency_symbol
)
from app.services import ai
from app.services.entries import add_fuel_log
from app.units import unit_label

logger = logging.getLogger(__name__)

DRAFT_LIFETIME = timedelta(hours=24)
YES = {'y', 'yes', 'save'}
NO = {'n', 'no', 'cancel'}
USAGE = 'Text me a fill-up or expense, like "12.4 gal $41 at 52300" or "oil change $89".'

CATEGORIES = [code for code, _label in EXPENSE_CATEGORIES]
GRADES = [code for code, _label in FUEL_GRADES]
VOLUME_UNITS = {'us_gal': 'US gallons', 'gal': 'UK gallons', 'L': 'liters'}
NUMBER_MAX = {
    'odometer': 9999999, 'trip_reading': TRIP_METER_ROLLOVER - 0.1, 'volume': 10000,
    'price_per_unit': 1000, 'total_cost': 100000, 'cost': 10000000,
}
TEXT_MAX = {'station': 100, 'vendor': 100, 'description': 200, 'notes': 1000}
FIELDS = {
    'fuel': {'vehicle_id', 'date', 'odometer', 'trip_reading', 'volume', 'price_per_unit', 'total_cost',
             'fuel_grade', 'is_full_tank', 'station', 'notes'},
    'expense': {'vehicle_id', 'date', 'odometer', 'category', 'description', 'cost', 'vendor', 'notes'},
}

SYSTEM_PROMPT = """You turn text messages into draft entries for a vehicle log. A message is either \
a fuel fill-up or an expense (anything else paid for a vehicle).

Answer with only a JSON object with these keys:
- "kind": "fuel", "expense", or "none" if the message is neither
- "new_entry": true if there is a current draft but the message describes a different entry; otherwise false
- "vehicle_id": id from the vehicle list
- "date": "YYYY-MM-DD"
- "odometer": total reading on the odometer
- "notes": only details that fit no other key
For fuel also:
- "trip_reading": distance since the last fill-up, only if the message says it is a trip reading
- "volume", "price_per_unit", "total_cost": numbers; "total_cost" is for the fuel alone, so subtract a car \
wash or anything else that isn't fuel if the message says it is included, and mention it in "notes"
- "fuel_grade": one of {grades}
- "is_full_tank": false only if the message says it was a partial fill
- "station": where the fuel was bought
For an expense also:
- "category": the best fit of {categories}
- "description": a few words saying what it was for
- "cost": number
- "vendor": who was paid

Use null for anything the message does not say. Otherwise never guess or calculate a missing value, and never \
use a vehicle's last reading as the new one. A null vehicle is fine: the user will be asked.
If there is a current draft, the message usually corrects it or answers what is missing: return the \
whole draft with the change applied. A lone number answers the first missing item.
Numbers are in the units below; convert if the message states another unit.

Today: {today}
Volume: {volume_unit}. Currency: {currency}.
Vehicles: {vehicles}
Current draft: {draft}
Missing from the draft: {missing}"""


def handle(user, text):
    """The reply to a text from a user."""
    word = text.strip().lower().rstrip('.!')
    if word == 'ping':
        return 'pong'
    if not word or word in ('help', '?'):
        return USAGE

    vehicles = {v.id: v for v in user.get_all_vehicles() if v.is_active is not False}
    if not vehicles:
        return 'Add a vehicle in Pitstop first, then text me again.'
    draft = SmsDraft.query.filter_by(user_id=user.id).first()
    if draft and draft.updated_at < datetime.utcnow() - DRAFT_LIFETIME:
        db.session.delete(draft)
        db.session.commit()
        draft = None

    if word in NO:
        if not draft:
            return 'There was nothing to cancel.'
        db.session.delete(draft)
        db.session.commit()
        return 'OK, nothing was saved.'
    if word in YES:
        return _save(user, draft, vehicles) if draft else f'There was nothing to save. {USAGE}'
    return _update_draft(user, draft, vehicles, text)


def _update_draft(user, draft, vehicles, text):
    old = json.loads(draft.data) if draft else None
    success, answer = ai.ask_json(_system_prompt(user, vehicles, old), text)
    if not success:
        logger.warning('Could not read a text from %s: %s', user.username, answer)
        if answer == 'AI is not configured':
            return "I can't read texts until an admin sets up AI in Pitstop's settings."
        return "Sorry, I couldn't read that just now. Nothing was saved. Try again in a minute."

    new = clean(answer, vehicles)
    if not new:
        if old:
            return f"I didn't get that. Still waiting: {_describe(old, vehicles, user)}"
        return f"I didn't get that. {USAGE}"

    dropped = ''
    if old and answer.get('new_entry') is True:
        dropped = f'(Dropped the unsaved {old["kind"]} entry.) '
    elif old and old['kind'] == new['kind']:
        # Models sometimes return only what changed
        new = {**old, **new}
    if 'vehicle_id' not in new and len(vehicles) == 1:
        new['vehicle_id'] = next(iter(vehicles))

    if not draft:
        draft = SmsDraft(user_id=user.id)
        db.session.add(draft)
    draft.data = json.dumps(new)
    draft.updated_at = datetime.utcnow()
    db.session.commit()
    return dropped + _describe(new, vehicles, user)


def _system_prompt(user, vehicles, draft):
    return SYSTEM_PROMPT.format(
        grades=json.dumps(GRADES),
        categories=json.dumps(CATEGORIES),
        today=date.today().strftime('%A %Y-%m-%d'),
        volume_unit=VOLUME_UNITS.get(user.volume_unit, user.volume_unit),
        currency=user.currency,
        vehicles=json.dumps([{
            'id': v.id, 'name': v.name, 'year': v.year, 'make': v.make, 'model': v.model,
            'fuel': v.fuel_type, 'reading_unit': reading_unit(v), 'last_reading': last_reading(v),
        } for v in vehicles.values()]),
        draft=json.dumps(draft),
        missing=json.dumps([question for _key, question in _missing(draft, vehicles, user)] if draft else []),
    )


def clean(answer, vehicles):
    """The usable parts of a model's answer, or None if it isn't an entry. Bad values are dropped."""
    kind = answer.get('kind')
    if kind not in FIELDS:
        return None
    data = {'kind': kind}
    for key in FIELDS[kind]:
        value = answer.get(key)
        if value is None:
            continue
        if key in NUMBER_MAX:
            value = to_number(value, NUMBER_MAX[key])
        elif key in TEXT_MAX:
            value = str(value).strip()[:TEXT_MAX[key]] if isinstance(value, (str, int, float)) else None
        elif key == 'vehicle_id':
            number = to_number(value, float('inf'))
            value = int(number) if number and int(number) in vehicles else None
        elif key == 'date':
            value = _date(value)
        elif key == 'fuel_grade':
            value = value if value in GRADES else None
        elif key == 'category':
            value = value if value in CATEGORIES else None
        elif key == 'is_full_tank':
            value = value if isinstance(value, bool) else None
        if value is not None and value != '':
            data[key] = value
    return data


def to_number(value, maximum):
    if isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace(',', '').strip().lstrip('$£€'))
    except ValueError:
        return None
    return number if math.isfinite(number) and 0 < number <= maximum else None


def _date(value):
    try:
        parsed = datetime.strptime(str(value), '%Y-%m-%d').date()
    except ValueError:
        return None
    # A day's grace: it may already be tomorrow where the user is
    return parsed.isoformat() if date(1980, 1, 1) <= parsed <= date.today() + timedelta(days=1) else None


def reading_unit(vehicle):
    return 'hours' if vehicle.tracking_unit == 'hours' else vehicle.get_effective_odometer_unit()


def last_reading(vehicle):
    return None if vehicle.uses_trip_meter() else vehicle.get_last_odometer(vehicle.get_effective_odometer_unit()) or None


def _missing(data, vehicles, user):
    """(field, question) for everything still needed before the draft can be saved."""
    missing = []
    vehicle = vehicles.get(data.get('vehicle_id'))
    if not vehicle:
        names = ', '.join(v.name for v in vehicles.values())
        missing.append(('vehicle_id', f'Which vehicle: {names}?'))
    if data['kind'] == 'expense':
        if 'cost' not in data:
            missing.append(('cost', 'What did it cost?'))
        return missing
    if 'volume' not in data:
        missing.append(('volume', f'How much fuel ({unit_label(user.volume_unit)})?'))
    if vehicle and vehicle.uses_trip_meter():
        if 'trip_reading' not in data:
            missing.append(('trip_reading', f"What's the trip meter reading ({reading_unit(vehicle)})?"))
    elif 'odometer' not in data:
        missing.append(('odometer', "What's the odometer reading?"))
    return missing


def _amount(number):
    return f'{number:,.3f}'.rstrip('0').rstrip('.')


def total_cost_of(data):
    if 'total_cost' in data:
        return data['total_cost']
    if 'volume' in data and 'price_per_unit' in data:
        return round(data['volume'] * data['price_per_unit'], 2)
    return None


def _grade(data, vehicle):
    fallback = 'diesel' if vehicle.fuel_type == 'diesel' else 'regular'
    return data.get('fuel_grade') or vehicle.default_fuel_grade or fallback


def _description(data):
    return data.get('description') or data.get('vendor') or data.get('category', 'other').capitalize()


def _entry_date(data):
    return date.fromisoformat(data['date']) if 'date' in data else date.today()


def _summary(data, vehicles, user):
    vehicle = vehicles.get(data.get('vehicle_id'))
    symbol = get_currency_symbol(user.currency)
    parts = []
    if data['kind'] == 'fuel':
        if 'volume' in data:
            parts.append(f"{_amount(data['volume'])} {unit_label(user.volume_unit)}")
        cost = total_cost_of(data)
        if cost is not None:
            parts.append(f'{symbol}{cost:,.2f}')
        if vehicle:
            key = 'trip_reading' if vehicle.uses_trip_meter() else 'odometer'
            if key in data:
                trip = ' trip' if key == 'trip_reading' else ''
                parts.append(f'{_amount(data[key])} {reading_unit(vehicle)}{trip}')
            parts.append(_grade(data, vehicle))
        if data.get('is_full_tank') is False:
            parts.append('partial fill')
        if 'station' in data:
            parts.append(data['station'])
    else:
        if 'cost' in data:
            parts.append(f"{symbol}{data['cost']:,.2f}")
        parts += [_description(data), data.get('category', 'other')]
        if 'odometer' in data and vehicle:
            parts.append(f"{_amount(data['odometer'])} {reading_unit(vehicle)}")
    # Always shown: the server's "today" may not be the user's
    day = _entry_date(data)
    parts.append(day.strftime('%b %d' if day.year == date.today().year else '%b %d %Y'))
    return f"{data['kind'].capitalize()}{f' for {vehicle.name}' if vehicle else ''}: {', '.join(parts)}."


def warnings_for(data, vehicles):
    vehicle = vehicles.get(data.get('vehicle_id'))
    warnings = []
    if vehicle and 'odometer' in data and not vehicle.uses_trip_meter():
        last = last_reading(vehicle)
        # An older entry may well be lower
        if last and data['odometer'] < last and _entry_date(data) >= date.today() - timedelta(days=1):
            warnings.append(f'Check: the last reading was {_amount(last)}.')
    if all(key in data for key in ('volume', 'price_per_unit', 'total_cost')):
        expected = data['volume'] * data['price_per_unit']
        if abs(expected - data['total_cost']) > max(0.05, 0.02 * expected):
            warnings.append(f"Check: {_amount(data['volume'])} x {_amount(data['price_per_unit'])} is {expected:,.2f}.")
    return warnings


def _describe(data, vehicles, user):
    """What the draft says now, plus either what's missing or how to save it."""
    questions = [question for _key, question in _missing(data, vehicles, user)]
    return ' '.join([
        _summary(data, vehicles, user),
        *warnings_for(data, vehicles),
        *(questions or ['Reply Y to save, N to cancel.']),
    ])


def _save(user, draft, vehicles):
    data = json.loads(draft.data)
    if _missing(data, vehicles, user):
        return f"Can't save yet. {_describe(data, vehicles, user)}"

    vehicle = vehicles[data['vehicle_id']]
    if data['kind'] == 'fuel':
        total, price = total_cost_of(data), data.get('price_per_unit')
        if price is None and total is not None:
            price = round(total / data['volume'], 3)
        trip = vehicle.uses_trip_meter()
        log = add_fuel_log(
            vehicle, user,
            odometer=None if trip else data['odometer'],
            trip_reading=data['trip_reading'] if trip else None,
            date=_entry_date(data),
            volume=data['volume'],
            price_per_unit=price,
            total_cost=total,
            fuel_grade=_grade(data, vehicle),
            is_full_tank=data.get('is_full_tank', True),
            station=data.get('station'),
            notes=data.get('notes'),
        )
    else:
        log = None
        db.session.add(Expense(
            vehicle_id=vehicle.id,
            user_id=user.id,
            date=_entry_date(data),
            category=data.get('category', 'other'),
            description=_description(data),
            cost=data['cost'],
            odometer=data.get('odometer'),
            vendor=data.get('vendor'),
            notes=data.get('notes'),
        ))
    summary = _summary(data, vehicles, user)
    db.session.delete(draft)  # in the same commit, so one draft can't be saved twice
    db.session.commit()

    consumption = log.get_consumption(user.consumption_unit) if log else None
    return f'Saved. {summary}' + (
        f' {_amount(round(consumption, 1))} {unit_label(user.consumption_unit)}.' if consumption else '')

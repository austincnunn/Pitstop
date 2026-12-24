"""Reads fill-up details off photos of pumps, receipts and odometers, for the fuel forms."""
import io
import json
import logging
from collections import Counter
from datetime import date

from PIL import Image, ImageOps

from app.models import get_currency_symbol
from app.services import ai
from app.services.sms_agent import (
    GRADES, VOLUME_UNITS, clean, last_reading, reading_unit, to_number, total_cost_of,
    warnings_for
)

logger = logging.getLogger(__name__)

MAX_PHOTOS = 4
MAX_PIXELS = 60_000_000
MAX_SIDE = 2000  # plenty for a pump display, and keeps requests small
DAILY_LIMIT = 50  # AI requests per user per day
TIMEOUT = 45  # the user is waiting, and proxies give up after a minute or two

# ponytail: counted per worker process and forgotten on restart; use a table if it ever has to be exact
_used = Counter()

SYSTEM_PROMPT = """You read photos of one fuel fill-up: a pump display, a receipt, a dashboard, or several of these.

Answer with only a JSON object with these keys:
- "volume": amount of fuel, in {volume_unit}
- "price_per_unit": price for one unit of volume
- "total_cost": amount paid for the fuel alone
- "other_cost": total of everything on the receipt that isn't fuel, such as a car wash, food, or drinks
- "other_items": a few words naming those items, for example "car wash"
- "odometer": total distance on the dashboard's odometer ({reading_unit}), not a trip meter or range
- "trip_reading": distance on the trip meter, if the dashboard shows one
- "fuel_grade": one of {grades}
- "date": date on the receipt as "YYYY-MM-DD"; printed dates are probably {date_format}
- "station": name of the station

Check every receipt for a car wash or other non-fuel items. Many stations add them to the same total. \
"total_cost" must leave them out: use the fuel line or fuel subtotal, not the grand total. If only a grand \
total is printed, subtract the non-fuel items from it.

Use null for anything you can't see or can't read clearly. Apart from that subtraction, never guess or calculate a value: a missing \
number is better than a wrong one. Mind the decimal point, and don't confuse the volume, price and total.

Today: {today}. The vehicle's last odometer reading was {last_reading}; use it only to tell the \
odometer from other numbers."""


def within_daily_limit(user_id):
    """Count one use, unless the user has none left today."""
    key = (date.today(), user_id)
    for old in [k for k in _used if k[0] != key[0]]:
        del _used[old]
    if _used[key] >= DAILY_LIMIT:
        return False
    _used[key] += 1
    return True


def prepare_photo(data):
    """A photo as an upright, reasonably sized JPEG without metadata (such as location), or None if unusable."""
    try:
        with Image.open(io.BytesIO(data), formats=('JPEG', 'PNG', 'WEBP', 'GIF')) as image:
            if image.width * image.height > MAX_PIXELS:
                return None
            image = ImageOps.exif_transpose(image).convert('RGB')
            image.thumbnail((MAX_SIDE, MAX_SIDE))
            clean_copy = Image.new('RGB', image.size)
            clean_copy.paste(image)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
    buffer = io.BytesIO()
    clean_copy.save(buffer, 'JPEG', quality=88)
    return buffer.getvalue()


def leave_out_extras(fields, answer, user):
    """Make sure the total is for fuel alone; returns a note about what was left out, or None.

    The model is told to do this, but volume x price shows when it gave the grand total anyway.
    """
    other = to_number(answer.get('other_cost'), 100000)
    if not other:
        return None
    if all(key in fields for key in ('volume', 'price_per_unit', 'total_cost')):
        fuel = fields['volume'] * fields['price_per_unit']
        without = round(fields['total_cost'] - other, 2)
        if without > 0 and abs(without - fuel) < abs(fields['total_cost'] - fuel):
            fields['total_cost'] = without
    items = str(answer.get('other_items') or 'non-fuel items')[:60]
    return f'Left out {get_currency_symbol(user.currency)}{other:,.2f} for {items}.'


def read_fuel_photos(photos, vehicle, user):
    """Returns (success, {'fields': ..., 'warnings': ...} or error). `photos` come from prepare_photo."""
    system = SYSTEM_PROMPT.format(
        volume_unit=VOLUME_UNITS.get(user.volume_unit, user.volume_unit),
        reading_unit=reading_unit(vehicle),
        grades=json.dumps(GRADES),
        date_format=user.date_format,
        today=date.today().isoformat(),
        last_reading=last_reading(vehicle) or 'unknown',
    )
    content = [ai.image_part(photo, 'image/jpeg') for photo in photos]
    content.append({'type': 'text', 'text': 'Read the fill-up details from these photos.'})
    success, answer = ai.ask_json(system, content, timeout=TIMEOUT)
    if not success:
        logger.warning('Could not read fuel photos for %s: %s', user.username, answer)
        return False, answer

    fields = clean({**answer, 'kind': 'fuel', 'vehicle_id': vehicle.id}, {vehicle.id: vehicle})
    extras = leave_out_extras(fields, answer, user)
    notes = ([extras] if extras else []) + warnings_for(fields, {vehicle.id: vehicle})
    total = total_cost_of(fields)
    if total is not None:
        fields['total_cost'] = total
    # The form shows one or the other, depending on the vehicle
    fields.pop('odometer' if vehicle.uses_trip_meter() else 'trip_reading', None)
    for key in ('kind', 'vehicle_id', 'is_full_tank', 'notes'):
        fields.pop(key, None)
    return True, {'fields': fields, 'warnings': notes}

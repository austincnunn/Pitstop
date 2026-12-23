"""Creating records the same way from the API and from texts."""
from app import db
from app.models import FuelLog


def add_fuel_log(vehicle, user, *, odometer=None, trip_reading=None, **fields):
    """Add a fuel log from validated values. The caller commits."""
    log = FuelLog(
        vehicle_id=vehicle.id,
        user_id=user.id,
        odometer=0 if trip_reading is not None else odometer,  # derived below for trip readings
        trip_reading=trip_reading,
        **fields,
    )
    # Auto-calculate total cost if not provided
    if log.volume and log.price_per_unit and not log.total_cost:
        log.total_cost = round(log.volume * log.price_per_unit, 2)
    db.session.add(log)
    vehicle.rebuild_trip_odometers()
    return log

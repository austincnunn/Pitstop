import os
import uuid
from datetime import datetime
from flask import Blueprint, render_template, redirect, url_for, flash, request, current_app, jsonify
from flask_login import login_required, current_user
from werkzeug.utils import secure_filename
from app import db
from app.models import Vehicle, FuelLog, Attachment, FuelStation, FuelPriceHistory, FUEL_GRADES, TRIP_METER_ROLLOVER
from app.security import validate_file_upload, secure_filename_with_uuid, validate_positive_number, safe_int, safe_float
from flask_babel import gettext as _
from app.services import ai, photo_reader
from app.services.tessie import TessieService

bp = Blueprint('fuel', __name__, url_prefix='/fuel')

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'pdf'}


def parse_trip_reading(value):
    """Validate a trip meter reading. Returns (reading, error)."""
    reading, err = validate_positive_number(value, 'Trip meter', max_value=TRIP_METER_ROLLOVER)
    if err:
        return None, err
    if reading is None or reading >= TRIP_METER_ROLLOVER:
        return None, _('Trip meter reading must be from 0 to under %(max)s', max=TRIP_METER_ROLLOVER)
    return reading, None


def allowed_file(filename):
    """Legacy function - use validate_file_upload for new code"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


@bp.route('/')
@login_required
def index():
    vehicles = current_user.get_all_vehicles()
    vehicle_ids = [v.id for v in vehicles]

    filter_vehicle_id = request.args.get('vehicle_id', type=int)
    if filter_vehicle_id and filter_vehicle_id not in vehicle_ids:
        filter_vehicle_id = None

    # Get fuel logs for user's vehicles, optionally narrowed to one vehicle
    query = FuelLog.query.filter(FuelLog.vehicle_id.in_(vehicle_ids))
    if filter_vehicle_id:
        query = query.filter(FuelLog.vehicle_id == filter_vehicle_id)
    logs = query.order_by(FuelLog.date.desc()).all()

    return render_template('fuel/index.html', logs=logs, vehicles=vehicles,
                           filter_vehicle_id=filter_vehicle_id)


@bp.route('/new', methods=['GET', 'POST'])
@login_required
def new():
    vehicles = current_user.get_all_vehicles()

    if not vehicles:
        flash(_('Please add a vehicle first'), 'info')
        return redirect(url_for('vehicles.new'))

    # Get all fuel stations for dropdown (stations are system-wide)
    stations = FuelStation.query.order_by(
        FuelStation.is_favorite.desc(),
        FuelStation.times_used.desc()
    ).all()

    if request.method == 'POST':
        def rerender():
            return render_template('fuel/form.html', log=None, vehicles=vehicles,
                                    stations=stations, fuel_grades=FUEL_GRADES,
                                    selected_vehicle_id=vehicle_id)

        vehicle_id = safe_int(request.form.get('vehicle_id'))
        vehicle = Vehicle.query.get_or_404(vehicle_id)

        # Check access
        if vehicle not in vehicles:
            flash(_('Access denied'), 'error')
            return redirect(url_for('fuel.index'))

        date_str = request.form.get('date')
        date = datetime.strptime(date_str, '%Y-%m-%d').date() if date_str else datetime.now().date()

        # Validate numeric inputs
        trip_reading = None
        if vehicle.uses_trip_meter():
            trip_reading, err = parse_trip_reading(request.form.get('trip_reading'))
            odometer = 0  # derived by rebuild_trip_odometers below
        else:
            odometer, err = validate_positive_number(request.form.get('odometer'), 'Odometer', max_value=9999999)
        if err:
            flash(err, 'error')
            return rerender()

        volume, err = validate_positive_number(request.form.get('volume'), 'Volume', max_value=10000)
        if err:
            flash(err, 'error')
            return rerender()

        price_per_unit, err = validate_positive_number(request.form.get('price_per_unit'), 'Price per unit', max_value=1000)
        if err:
            flash(err, 'error')
            return rerender()

        total_cost, err = validate_positive_number(request.form.get('total_cost'), 'Total cost', max_value=100000)
        if err:
            flash(err, 'error')
            return rerender()

        fuel_grade = request.form.get('fuel_grade')
        if fuel_grade not in dict(FUEL_GRADES):
            flash(_('Please select a fuel type'), 'error')
            return rerender()

        log = FuelLog(
            vehicle_id=vehicle_id,
            user_id=current_user.id,
            date=date,
            odometer=odometer,
            trip_reading=trip_reading,
            volume=volume,
            price_per_unit=price_per_unit,
            total_cost=total_cost,
            fuel_grade=fuel_grade,
            is_full_tank=request.form.get('is_full_tank') == 'on',
            is_missed=request.form.get('is_missed') == 'on',
            exclude_from_consumption=request.form.get('exclude_from_consumption') == 'on',
            station=request.form.get('station'),
            notes=request.form.get('notes')
        )

        # Calculate total cost if not provided
        if log.volume and log.price_per_unit and not log.total_cost:
            log.total_cost = round(log.volume * log.price_per_unit, 2)

        db.session.add(log)
        vehicle.rebuild_trip_odometers()
        db.session.commit()

        # Auto-save fuel price to history if station is selected
        station_id = request.form.get('station_id', type=int)
        if station_id and log.price_per_unit:
            station = FuelStation.query.get(station_id)
            if station:
                # Save price history
                price_history = FuelPriceHistory(
                    station_id=station_id,
                    user_id=current_user.id,
                    date=log.date,
                    fuel_type=vehicle.fuel_type or 'petrol',
                    price_per_unit=log.price_per_unit
                )
                db.session.add(price_history)
                station.increment_usage()
                db.session.commit()

        # Handle attachment upload
        if 'attachment' in request.files:
            file = request.files['attachment']
            if file and file.filename and allowed_file(file.filename):
                filename = f"{uuid.uuid4().hex}_{secure_filename(file.filename)}"
                file.save(os.path.join(current_app.config['UPLOAD_FOLDER'], filename))

                attachment = Attachment(
                    filename=filename,
                    original_filename=file.filename,
                    file_type=file.filename.rsplit('.', 1)[1].lower(),
                    fuel_log_id=log.id
                )
                db.session.add(attachment)
                db.session.commit()

        flash(_('Fuel log added successfully'), 'success')
        return redirect(url_for('vehicles.view', vehicle_id=vehicle_id))

    # Pre-select vehicle if provided
    selected_vehicle_id = request.args.get('vehicle_id', type=int)

    return render_template('fuel/form.html',
                           log=None,
                           vehicles=vehicles,
                           fuel_grades=FUEL_GRADES,
                           stations=stations,
                           selected_vehicle_id=selected_vehicle_id)


@bp.context_processor
def photo_reading():
    """Whether the forms can offer to read photos"""
    return {'ai_configured': ai.is_configured()}


@bp.route('/read-photos', methods=['POST'])
@login_required
def read_photos():
    """Fill-up details read from photos, for the form to show. Saves nothing."""
    def fail(message, status):
        return jsonify({'success': False, 'error': message}), status

    if not ai.is_configured():
        return fail(_('No AI model is set up'), 400)
    vehicle_id = safe_int(request.form.get('vehicle_id'))
    vehicle = next((v for v in current_user.get_all_vehicles() if v.id == vehicle_id), None)
    if not vehicle:
        return fail(_('Access denied'), 403)

    files = [f for f in request.files.getlist('photos') if f.filename]
    if not 1 <= len(files) <= photo_reader.MAX_PHOTOS:
        return fail(_('Choose up to 4 photos'), 400)
    photos = [photo_reader.prepare_photo(f.read()) for f in files]
    if not all(photos):
        return fail(_('Photos must be JPEG, PNG, WebP, or GIF images'), 400)
    if not photo_reader.within_daily_limit(current_user.id):
        return fail(_("You've reached today's limit for reading photos"), 429)

    success, result = photo_reader.read_fuel_photos(photos, vehicle, current_user)
    if not success:
        message = _('Could not read the photos. Try again or fill in the form yourself.')
        # The provider's error only means something to whoever set it up
        return fail(f'{message} ({result})' if current_user.is_admin else message, 502)
    return jsonify({'success': True, **result})


@bp.route('/<int:log_id>/edit', methods=['GET', 'POST'])
@login_required
def edit(log_id):
    log = FuelLog.query.get_or_404(log_id)
    vehicles = current_user.get_all_vehicles()

    # Check access
    if log.vehicle not in vehicles:
        flash(_('Access denied'), 'error')
        return redirect(url_for('fuel.index'))

    # Get all fuel stations for dropdown (stations are system-wide)
    stations = FuelStation.query.order_by(
        FuelStation.is_favorite.desc(),
        FuelStation.times_used.desc()
    ).all()

    if request.method == 'POST':
        fuel_grade = request.form.get('fuel_grade')
        if fuel_grade not in dict(FUEL_GRADES):
            flash(_('Please select a fuel type'), 'error')
            return render_template('fuel/form.html', log=log, vehicles=vehicles,
                                    stations=stations, fuel_grades=FUEL_GRADES,
                                    selected_vehicle_id=log.vehicle_id)

        date_str = request.form.get('date')
        log.date = datetime.strptime(date_str, '%Y-%m-%d').date() if date_str else log.date
        # Keep the log's own entry kind, whatever the vehicle's current mileage mode
        if log.trip_reading is not None:
            trip_reading, err = parse_trip_reading(request.form.get('trip_reading'))
            if err:
                flash(err, 'error')
                return render_template('fuel/form.html', log=log, vehicles=vehicles,
                                        stations=stations, fuel_grades=FUEL_GRADES,
                                        selected_vehicle_id=log.vehicle_id)
            log.trip_reading = trip_reading
        else:
            log.odometer = float(request.form.get('odometer'))
        log.volume = float(request.form.get('volume')) if request.form.get('volume') else None
        log.price_per_unit = float(request.form.get('price_per_unit')) if request.form.get('price_per_unit') else None
        log.total_cost = float(request.form.get('total_cost')) if request.form.get('total_cost') else None
        log.fuel_grade = fuel_grade
        log.is_full_tank = request.form.get('is_full_tank') == 'on'
        log.is_missed = request.form.get('is_missed') == 'on'
        log.exclude_from_consumption = request.form.get('exclude_from_consumption') == 'on'
        log.station = request.form.get('station')
        log.notes = request.form.get('notes')

        # Calculate total cost if not provided
        if log.volume and log.price_per_unit and not log.total_cost:
            log.total_cost = round(log.volume * log.price_per_unit, 2)

        # Handle attachment upload
        if 'attachment' in request.files:
            file = request.files['attachment']
            if file and file.filename and allowed_file(file.filename):
                filename = f"{uuid.uuid4().hex}_{secure_filename(file.filename)}"
                file.save(os.path.join(current_app.config['UPLOAD_FOLDER'], filename))

                attachment = Attachment(
                    filename=filename,
                    original_filename=file.filename,
                    file_type=file.filename.rsplit('.', 1)[1].lower(),
                    fuel_log_id=log.id
                )
                db.session.add(attachment)

        log.vehicle.rebuild_trip_odometers()
        db.session.commit()
        flash(_('Fuel log updated successfully'), 'success')
        return redirect(url_for('vehicles.view', vehicle_id=log.vehicle_id))

    return render_template('fuel/form.html',
                           log=log,
                           vehicles=vehicles,
                           fuel_grades=FUEL_GRADES,
                           stations=stations,
                           selected_vehicle_id=log.vehicle_id)


@bp.route('/<int:log_id>/delete', methods=['POST'])
@login_required
def delete(log_id):
    log = FuelLog.query.get_or_404(log_id)
    vehicles = current_user.get_all_vehicles()

    # Check access
    if log.vehicle not in vehicles:
        flash(_('Access denied'), 'error')
        return redirect(url_for('fuel.index'))

    vehicle_id = log.vehicle_id

    # Delete attachments
    for attachment in log.attachments.all():
        file_path = os.path.join(current_app.config['UPLOAD_FOLDER'], attachment.filename)
        if os.path.exists(file_path):
            os.remove(file_path)

    # Clean up matching fuel price history entries
    if log.price_per_unit and log.date:
        FuelPriceHistory.query.filter(
            FuelPriceHistory.user_id == current_user.id,
            FuelPriceHistory.date == log.date,
            FuelPriceHistory.price_per_unit == log.price_per_unit
        ).delete()

    vehicle = log.vehicle
    db.session.delete(log)
    db.session.flush()
    vehicle.rebuild_trip_odometers()
    db.session.commit()
    flash(_('Fuel log deleted successfully'), 'success')
    return redirect(url_for('vehicles.view', vehicle_id=vehicle_id))


@bp.route('/quick', methods=['GET', 'POST'])
@login_required
def quick():
    """Quick entry mode - simplified single-screen fuel entry for mobile"""
    from app.models import FuelStation

    vehicles = current_user.get_all_vehicles()

    if not vehicles:
        flash(_('Please add a vehicle first'), 'info')
        return redirect(url_for('vehicles.new'))

    # Get all fuel stations for dropdown (stations are system-wide)
    stations = FuelStation.query.order_by(
        FuelStation.is_favorite.desc(),
        FuelStation.times_used.desc()
    ).all()

    if request.method == 'POST':
        vehicle_id = safe_int(request.form.get('vehicle_id'))
        vehicle = Vehicle.query.get_or_404(vehicle_id)

        if vehicle not in vehicles:
            flash(_('Access denied'), 'error')
            return redirect(url_for('fuel.quick'))

        fuel_grade = request.form.get('fuel_grade')
        if fuel_grade not in dict(FUEL_GRADES):
            flash(_('Please select a fuel type'), 'error')
            return render_template('fuel/quick.html', vehicles=vehicles, stations=stations,
                                    fuel_grades=FUEL_GRADES, selected_vehicle_id=vehicle_id,
                                    last_odometer=vehicle.get_last_odometer())

        trip_reading = None
        if vehicle.uses_trip_meter():
            trip_reading, err = parse_trip_reading(request.form.get('trip_reading'))
            if err:
                flash(err, 'error')
                return redirect(url_for('fuel.quick', vehicle_id=vehicle_id))

        log = FuelLog(
            vehicle_id=vehicle_id,
            user_id=current_user.id,
            date=datetime.now().date(),
            odometer=0 if trip_reading is not None else safe_float(request.form.get('odometer')),
            trip_reading=trip_reading,
            volume=float(request.form.get('volume')) if request.form.get('volume') else None,
            total_cost=float(request.form.get('total_cost')) if request.form.get('total_cost') else None,
            fuel_grade=fuel_grade,
            is_full_tank=request.form.get('is_full_tank') == 'on',
            station=request.form.get('station'),
        )

        # Calculate price per unit
        if log.volume and log.total_cost:
            log.price_per_unit = round(log.total_cost / log.volume, 3)

        # Update station usage
        station_name = request.form.get('station')
        if station_name:
            station = FuelStation.query.filter_by(
                user_id=current_user.id,
                name=station_name
            ).first()
            if station:
                station.increment_usage()

        db.session.add(log)
        vehicle.rebuild_trip_odometers()
        db.session.commit()

        flash(_('Fuel log added!'), 'success')

        # Return to quick entry or vehicle page based on preference
        if request.form.get('add_another'):
            return redirect(url_for('fuel.quick', vehicle_id=vehicle_id))
        return redirect(url_for('vehicles.view', vehicle_id=vehicle_id))

    # Pre-select vehicle
    selected_vehicle_id = request.args.get('vehicle_id')
    if not selected_vehicle_id and len(vehicles) == 1:
        selected_vehicle_id = vehicles[0].id

    # Get last odometer for selected vehicle
    last_odometer = None
    if selected_vehicle_id:
        vehicle = Vehicle.query.get(selected_vehicle_id)
        if vehicle:
            last_odometer = vehicle.get_last_odometer()

    return render_template('fuel/quick.html',
                           vehicles=vehicles,
                           stations=stations,
                           fuel_grades=FUEL_GRADES,
                           selected_vehicle_id=selected_vehicle_id,
                           last_odometer=last_odometer)

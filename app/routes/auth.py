import json
import os
import secrets
import uuid
import requests
from datetime import datetime
from flask import Blueprint, render_template, redirect, url_for, flash, request, current_app, jsonify, session, abort, get_flashed_messages
from flask_login import login_user, logout_user, login_required, current_user
from flask_babel import gettext as _
from werkzeug.utils import secure_filename
from app import db
from app.models import User, AppSettings
from app.security import (
    get_safe_redirect_url, validate_password_strength,
    validate_webhook_url, admin_required, validate_hex_color, safe_int
)
from app.services import ai
from app.services.notifications import NotificationService
from app.services.voipms import normalize_phone
from app.services.oidc import get_oidc_client, is_oidc_enabled, password_login_enabled, resolve_user
from config import GITHUB_REPO

bp = Blueprint('auth', __name__, url_prefix='/auth')


def sso_login_page():
    """The login page without the SSO auto-redirect, so errors and logouts don't loop back to the provider."""
    return redirect(url_for('auth.login', local=1))


def password_login_off():
    flash(_('Password login is turned off. Please use single sign-on.'), 'info')
    return sso_login_page()


@bp.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(get_start_page_url(current_user))

    if (request.method == 'GET' and is_oidc_enabled() and current_app.config.get('OIDC_AUTO_REDIRECT')
            and not request.args.get('local')):
        # Drop flask-login's "Please log in" notice; it would otherwise show up after SSO
        get_flashed_messages()
        return redirect(url_for('auth.oidc_login', next=request.args.get('next')))

    if request.method == 'POST' and not password_login_enabled():
        return password_login_off()

    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        remember = request.form.get('remember', False)

        user = User.query.filter_by(username=username).first()

        if user and user.is_locked():
            minutes_left = max(1, (user.locked_until - datetime.utcnow()).seconds // 60)
            flash(_('Account locked due to too many failed login attempts. Try again in %(minutes)d minute(s).') % {'minutes': minutes_left}, 'error')
        elif user and user.check_password(password):
            user.register_successful_login()
            db.session.commit()
            login_user(user, remember=remember)
            next_page = request.args.get('next')
            # Validate redirect URL to prevent open redirect attacks
            safe_redirect = get_safe_redirect_url(next_page, default=None)
            return redirect(safe_redirect or get_start_page_url(user))
        else:
            if user:
                user.register_failed_login()
                db.session.commit()
            flash(_('Invalid username or password'), 'error')

    passwords_on = password_login_enabled()
    registration_enabled = passwords_on and AppSettings.get('registration_enabled', 'true') == 'true'
    smtp_configured = passwords_on and bool(
        AppSettings.get('smtp_enabled', 'true') == 'true' and
        AppSettings.get('smtp_host') and
        AppSettings.get('smtp_username')
    )
    return render_template(
        'auth/login.html',
        registration_enabled=registration_enabled,
        smtp_configured=smtp_configured,
        oidc_enabled=is_oidc_enabled(),
        oidc_button_text=(current_app.config.get('OIDC_BUTTON_TEXT')
                          or 'Sign in with %s' % (current_app.config.get('OIDC_PROVIDER_NAME') or 'SSO')),
    )


@bp.route('/oidc/login')
def oidc_login():
    client = get_oidc_client()
    if not client:
        abort(404)
    if current_user.is_authenticated:
        return redirect(get_start_page_url(current_user))

    session['oidc_next'] = get_safe_redirect_url(request.args.get('next'), default=None)
    redirect_uri = current_app.config.get('OIDC_REDIRECT_URI') or url_for('auth.oidc_callback', _external=True)
    try:
        return client.authorize_redirect(redirect_uri)
    except Exception as e:
        current_app.logger.warning('SSO login could not start: %s', e)
        flash(_('Single sign-on is unavailable right now. Please try again or sign in with your password.'), 'error')
        return sso_login_page()


@bp.route('/oidc/callback')
def oidc_callback():
    client = get_oidc_client()
    if not client:
        abort(404)

    try:
        # Validates state, PKCE and the ID token, then exchanges the code
        token = client.authorize_access_token()
        claims = dict(token.get('userinfo') or {})
        # Some providers (e.g. Authelia 4.39+) keep email/groups out of the ID token
        userinfo = client.userinfo(token=token)
        if claims.get('sub') and userinfo.get('sub') != claims['sub']:
            raise ValueError('userinfo subject does not match the ID token')
        claims.update(userinfo)
    except Exception as e:
        current_app.logger.warning('SSO login failed: %s', e)
        flash(_('Single sign-on failed. Please try again.'), 'error')
        return sso_login_page()

    user, error = resolve_user(claims)
    if not user:
        current_app.logger.warning('SSO login rejected for sub=%s: %s', claims.get('sub'), error)
        flash(error, 'error')
        return sso_login_page()

    login_user(user)
    next_page = session.pop('oidc_next', None)
    return redirect(get_safe_redirect_url(next_page, default=None) or get_start_page_url(user))


@bp.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if current_user.is_authenticated:
        return redirect(url_for('main.dashboard'))

    if not password_login_enabled():
        return password_login_off()

    smtp_configured = bool(
        AppSettings.get('smtp_enabled', 'true') == 'true' and
        AppSettings.get('smtp_host') and
        AppSettings.get('smtp_username')
    )

    if not smtp_configured:
        flash(_('Password reset by email is not available. Please contact an administrator.'), 'info')
        return redirect(url_for('auth.login'))

    if request.method == 'POST':
        email = request.form.get('email', '').strip()
        user = User.query.filter_by(email=email).first()

        if user:
            token = user.generate_reset_token()
            db.session.commit()

            reset_url = url_for('auth.reset_password', token=token, _external=True)
            branding = AppSettings.get_all_branding()
            app_name = branding.get('app_name', 'Pitstop')

            body = f"You requested a password reset for your {app_name} account.\n\nClick the link below to reset your password:\n{reset_url}\n\nThis link expires in 1 hour.\n\nIf you did not request this, you can safely ignore this email."
            html_body = f"""
            <html>
            <head>
                <style>
                    @import url('https://fonts.googleapis.com/css2?family=Atkinson+Hyperlegible:ital,wght@0,400;0,700;1,400;1,700&display=swap');
                </style>
            </head>
            <body style="font-family: 'Atkinson Hyperlegible', Arial, sans-serif; padding: 20px;">
                <h2 style="color: #0284c7;">Password Reset</h2>
                <p>You requested a password reset for your {app_name} account.</p>
                <p><a href="{reset_url}" style="display: inline-block; padding: 10px 20px; background-color: #0284c7; color: white; text-decoration: none; border-radius: 5px;">Reset Password</a></p>
                <p style="color: #6b7280; font-size: 12px;">This link expires in 1 hour. If you did not request this, you can safely ignore this email.</p>
            </body>
            </html>
            """
            NotificationService.send_email(user.email, f'{app_name} - Password Reset', body, html_body)

        # Always show the same message to prevent email enumeration
        flash(_('If an account with that email exists, a password reset link has been sent.'), 'success')
        return redirect(url_for('auth.login'))

    return render_template('auth/forgot_password.html')


@bp.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    if current_user.is_authenticated:
        return redirect(url_for('main.dashboard'))

    if not password_login_enabled():
        return password_login_off()

    user = User.get_by_reset_token(token)
    if not user:
        flash(_('Invalid or expired reset link. Please request a new one.'), 'error')
        return redirect(url_for('auth.login'))

    if request.method == 'POST':
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')

        if password != confirm_password:
            flash(_('Passwords do not match'), 'error')
            return render_template('auth/reset_password.html', token=token)

        is_valid, error_msg = validate_password_strength(password)
        if not is_valid:
            flash(error_msg, 'error')
            return render_template('auth/reset_password.html', token=token)

        user.set_password(password)
        user.clear_reset_token()
        user.register_successful_login()
        db.session.commit()

        flash(_('Your password has been reset. Please log in.'), 'success')
        return redirect(url_for('auth.login'))

    return render_template('auth/reset_password.html', token=token)


def get_start_page_url(user):
    """Get the URL for the user's configured start page."""
    start_page = user.start_page or 'dashboard'
    page_routes = {
        'dashboard': 'main.dashboard',
        'vehicles': 'vehicles.index',
        'fuel': 'fuel.index',
        'fuel_quick': 'fuel.quick',
        'expenses': 'expenses.index',
        'reminders': 'reminders.index',
        'maintenance': 'maintenance.index',
        'recurring': 'recurring.index',
        'documents': 'documents.index',
        'stations': 'stations.index',
        'trips': 'trips.index',
        'charging': 'charging.index',
        'notes': 'notes.index',
    }
    route = page_routes.get(start_page, 'main.dashboard')
    return url_for(route)


@bp.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('main.dashboard'))

    if not password_login_enabled():
        return password_login_off()

    # Check if registration is enabled
    if AppSettings.get('registration_enabled', 'true') != 'true':
        flash(_('New account registration is currently disabled.'), 'error')
        return redirect(url_for('auth.login'))

    if request.method == 'POST':
        username = request.form.get('username')
        email = request.form.get('email')
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')

        if password != confirm_password:
            flash(_('Passwords do not match'), 'error')
            return render_template('auth/register.html')

        # Validate password strength
        is_valid, error_msg = validate_password_strength(password)
        if not is_valid:
            flash(error_msg, 'error')
            return render_template('auth/register.html')

        if User.query.filter_by(username=username).first():
            flash(_('Username already exists'), 'error')
            return render_template('auth/register.html')

        if User.query.filter_by(email=email).first():
            flash(_('Email already registered'), 'error')
            return render_template('auth/register.html')

        user = User(username=username, email=email)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()

        flash(_('Registration successful! Please log in.'), 'success')
        return redirect(url_for('auth.login'))

    return render_template('auth/register.html')


@bp.route('/check-updates')
@login_required
def check_updates():
    """Check GitHub for a newer version than the one currently running."""
    from app.services.update_check import check_for_update
    try:
        result = check_for_update()
        return jsonify({
            'success': True,
            'current_version': result['current'],
            'latest_version': result['latest'],
            'update_available': result['update_available'],
            'release_url': result['url'],
        })
    except requests.RequestException as e:
        return jsonify({'success': False, 'error': str(e)})


@bp.route('/logout')
@login_required
def logout():
    logout_user()
    flash(_('You have been logged out.'), 'info')
    return sso_login_page()


@bp.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    if request.method == 'POST':
        current_user.language = request.form.get('language', 'en')
        unit_system = request.form.get('unit_system', 'imperial')
        current_user.unit_system = unit_system
        if unit_system == 'metric':
            current_user.distance_unit = 'km'
            current_user.volume_unit = 'L'
            current_user.consumption_unit = 'L/100km'
        elif unit_system == 'british':
            current_user.distance_unit = 'mi'
            current_user.volume_unit = 'gal'
            current_user.consumption_unit = 'mpg'
        else:
            current_user.distance_unit = 'mi'
            current_user.volume_unit = 'us_gal'
            current_user.consumption_unit = 'mpg_us'
        currency = (request.form.get('currency', 'USD') or 'USD').strip()
        if currency == 'custom':
            custom_currency = (request.form.get('custom_currency') or '').strip()
            currency = custom_currency or 'USD'
        current_user.currency = currency[:10]
        current_user.date_format = request.form.get('date_format', 'MM/DD/YYYY')

        # Update username if provided
        new_username = request.form.get('username', '').strip()
        if new_username and new_username != current_user.username:
            error = None
            if len(new_username) > 64:
                error = _('Username must be 64 characters or fewer')
            elif User.query.filter(User.username == new_username, User.id != current_user.id).first():
                error = _('Username already exists')
            if error:
                flash(error, 'error')
                branding = AppSettings.get_all_branding() if current_user.is_admin else {}
                return render_template('auth/settings.html', branding=branding)
            current_user.username = new_username

        # Update email if provided
        new_email = request.form.get('email', '').strip()
        if new_email and new_email != current_user.email:
            existing = User.query.filter(User.email == new_email, User.id != current_user.id).first()
            if existing:
                flash(_('Email already in use by another account'), 'error')
                branding = AppSettings.get_all_branding() if current_user.is_admin else {}
                return render_template('auth/settings.html', branding=branding)
            current_user.email = new_email

        # Update password if provided (not when SSO is the only way in)
        new_password = request.form.get('new_password') if password_login_enabled() else None
        if new_password:
            confirm_password = request.form.get('confirm_new_password')
            if new_password != confirm_password:
                flash(_('Passwords do not match'), 'error')
                branding = AppSettings.get_all_branding() if current_user.is_admin else {}
                return render_template('auth/settings.html', branding=branding)
            # Validate password strength
            is_valid, error_msg = validate_password_strength(new_password)
            if not is_valid:
                flash(error_msg, 'error')
                branding = AppSettings.get_all_branding() if current_user.is_admin else {}
                return render_template('auth/settings.html', branding=branding)
            current_user.set_password(new_password)

        db.session.commit()
        flash(_('Settings updated successfully'), 'success')
        return redirect(url_for('auth.settings'))

    branding = AppSettings.get_all_branding() if current_user.is_admin else {}

    # Get SMTP settings for admins
    smtp_settings = {}
    smtp_configured = False
    if current_user.is_admin:
        smtp_settings = {
            'enabled': AppSettings.get('smtp_enabled', 'true'),
            'host': AppSettings.get('smtp_host'),
            'port': AppSettings.get('smtp_port', '587'),
            'username': AppSettings.get('smtp_username'),
            'password': AppSettings.get('smtp_password'),
            'sender': AppSettings.get('smtp_sender'),
            'sender_name': AppSettings.get('smtp_sender_name'),
            'tls': AppSettings.get('smtp_tls', 'true'),
            'ssl': AppSettings.get('smtp_ssl', 'false'),
            'pushover_enabled': AppSettings.get('pushover_enabled', 'false'),
            'pushover_app_token': AppSettings.get('pushover_app_token'),
        }
    smtp_configured = bool(
        AppSettings.get('smtp_enabled', 'true') == 'true' and
        AppSettings.get('smtp_host') and
        AppSettings.get('smtp_username')
    )
    pushover_configured = bool(
        AppSettings.get('pushover_enabled') == 'true' and
        AppSettings.get('pushover_app_token')
    )

    # Get DVLA settings for admins
    dvla_settings = {}
    if current_user.is_admin:
        dvla_settings = {
            'api_key': AppSettings.get('dvla_api_key'),
        }

    # Get Tessie settings for admins
    tessie_settings = {}
    if current_user.is_admin:
        tessie_settings = {
            'api_token': AppSettings.get('tessie_api_token'),
        }

    # Get Actual Budget settings for admins (secrets only reported as set/unset)
    actual_settings = {}
    if current_user.is_admin:
        actual_settings = {
            'api_url': AppSettings.get('actual_api_url', ''),
            'sync_id': AppSettings.get('actual_budget_sync_id', ''),
            'sync_start': AppSettings.get('actual_sync_start', ''),
            'sync_enabled': AppSettings.get('actual_sync_enabled', 'false') == 'true',
            'last_sync': AppSettings.get('actual_last_sync', ''),
            'has_api_key': bool(AppSettings.get('actual_api_key')),
            'has_password': bool(AppSettings.get('actual_budget_password')),
            'mapped_count': len(json.loads(AppSettings.get('actual_category_map') or '{}')),
        }

    # Get SMS settings for admins (the API password is only reported as set/unset)
    sms_settings = {}
    if current_user.is_admin:
        from app.routes.sms import CALLBACK_QUERY
        secret = AppSettings.get('sms_webhook_secret')
        sms_settings = {
            'api_username': AppSettings.get('voipms_api_username', ''),
            'has_api_password': bool(AppSettings.get('voipms_api_password')),
            'reply_via': AppSettings.get('sms_reply_via', 'sms'),
            # https even if a TLS-terminating proxy makes this request look like http
            'callback_url': (f"https://{request.host}{url_for('sms.incoming', secret=secret, _external=False)}"
                             f"?{CALLBACK_QUERY}") if secret else None,
            'last_received': json.loads(AppSettings.get('sms_last_received') or 'null'),
        }

    # Get AI settings for admins (the API key is only reported as set/unset)
    ai_settings = {}
    if current_user.is_admin:
        ai_settings = {
            'base_url': AppSettings.get('ai_base_url', ''),
            'model': AppSettings.get('ai_model', ''),
            'has_api_key': bool(AppSettings.get('ai_api_key')),
        }

    # Get registration setting
    registration_enabled = AppSettings.get('registration_enabled', 'true') == 'true'

    # Get backup settings and stored backups for admins
    backup_settings = {}
    backup_list = []
    if current_user.is_admin:
        from app.services.backup_service import get_backup_dir, list_backups
        backup_settings = {
            'backup_enabled': AppSettings.get('backup_enabled', 'false') == 'true',
            'backup_frequency': AppSettings.get('backup_frequency', 'daily'),
            'backup_hour': int(AppSettings.get('backup_hour', '2')),
            'backup_retention': int(AppSettings.get('backup_retention', '7')),
        }
        backup_list = list_backups(get_backup_dir(current_app))

    return render_template('auth/settings.html',
                           branding=branding,
                           smtp_settings=smtp_settings,
                           smtp_configured=smtp_configured,
                           pushover_configured=pushover_configured,
                           dvla_settings=dvla_settings,
                           tessie_settings=tessie_settings,
                           actual_settings=actual_settings,
                           sms_settings=sms_settings,
                           ai_settings=ai_settings,
                           sms_enabled=AppSettings.get('sms_enabled') == 'true',
                           github_repo=GITHUB_REPO,
                           registration_enabled=registration_enabled,
                           backup_settings=backup_settings,
                           backup_list=backup_list)


ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg'}


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


@bp.route('/notifications', methods=['POST'])
@login_required
def notifications():
    """Update user notification preferences"""
    # Validate webhook/ntfy URLs to prevent SSRF (admins may target their own network)
    webhook_url = request.form.get('webhook_url') or None
    ntfy_topic = request.form.get('ntfy_topic') or None
    ntfy_url = ntfy_topic if ntfy_topic and ntfy_topic.startswith(('http://', 'https://')) else None
    for url in (webhook_url, ntfy_url):
        if url and not current_user.is_admin:
            is_valid, error_msg = validate_webhook_url(url)
            if not is_valid:
                flash(_('Invalid webhook URL: %(error)s') % {'error': error_msg}, 'error')
                return redirect(url_for('auth.settings') + '#notifications')

    # Only on the form while SMS is enabled
    if 'phone_number' in request.form:
        phone = request.form['phone_number'].strip()
        number = normalize_phone(phone)
        error = None
        if phone and not number:
            error = _('Enter a 10-digit US or Canadian mobile number')
        elif number and User.query.filter(User.phone_number == number, User.id != current_user.id).first():
            error = _('That mobile number is already used by another account')
        if error:
            flash(error, 'error')
            return redirect(url_for('auth.settings') + '#notifications')
        current_user.phone_number = number

    current_user.email_reminders = request.form.get('email_reminders') == 'true'
    current_user.reminder_days_before = safe_int(request.form.get('reminder_days_before'), default=7)
    current_user.notification_method = request.form.get('notification_method', 'email')
    current_user.webhook_url = webhook_url
    current_user.ntfy_topic = ntfy_topic
    current_user.pushover_user_key = request.form.get('pushover_user_key') or None
    db.session.commit()
    flash(_('Notification preferences updated'), 'success')
    return redirect(url_for('auth.settings') + '#notifications')


@bp.route('/menu-preferences', methods=['POST'])
@login_required
def menu_preferences():
    """Update user menu preferences"""
    current_user.start_page = request.form.get('start_page', 'dashboard')
    current_user.show_menu_vehicles = request.form.get('show_menu_vehicles') == 'on'
    current_user.show_menu_fuel = request.form.get('show_menu_fuel') == 'on'
    current_user.show_menu_expenses = request.form.get('show_menu_expenses') == 'on'
    current_user.show_menu_reminders = request.form.get('show_menu_reminders') == 'on'
    current_user.show_menu_maintenance = request.form.get('show_menu_maintenance') == 'on'
    current_user.show_menu_recurring = request.form.get('show_menu_recurring') == 'on'
    current_user.show_menu_documents = request.form.get('show_menu_documents') == 'on'
    current_user.show_menu_stations = request.form.get('show_menu_stations') == 'on'
    current_user.show_menu_trips = request.form.get('show_menu_trips') == 'on'
    current_user.show_menu_charging = request.form.get('show_menu_charging') == 'on'
    current_user.show_menu_supplies = request.form.get('show_menu_supplies') == 'on'
    current_user.show_menu_notes = request.form.get('show_menu_notes') == 'on'
    current_user.show_menu_shopping = request.form.get('show_menu_shopping') == 'on'
    current_user.show_quick_entry = request.form.get('show_quick_entry') == 'on'
    db.session.commit()
    flash(_('Menu preferences updated'), 'success')
    return redirect(url_for('auth.settings') + '#menu')


@bp.route('/smtp-settings', methods=['POST'])
@login_required
@admin_required
def smtp_settings():
    """Update notification service settings (admin only)"""

    # SMTP settings
    AppSettings.set('smtp_enabled', 'true' if request.form.get('smtp_enabled') else 'false')
    AppSettings.set('smtp_host', request.form.get('smtp_host', ''))
    AppSettings.set('smtp_port', request.form.get('smtp_port', '587'))
    AppSettings.set('smtp_username', request.form.get('smtp_username', ''))
    AppSettings.set('smtp_password', request.form.get('smtp_password', ''))
    AppSettings.set('smtp_sender', request.form.get('smtp_sender', ''))
    AppSettings.set('smtp_sender_name', request.form.get('smtp_sender_name', ''))
    AppSettings.set('smtp_tls', 'true' if request.form.get('smtp_tls') else 'false')
    AppSettings.set('smtp_ssl', 'true' if request.form.get('smtp_ssl') else 'false')

    # Pushover settings
    AppSettings.set('pushover_enabled', 'true' if request.form.get('pushover_enabled') else 'false')
    AppSettings.set('pushover_app_token', request.form.get('pushover_app_token', ''))

    flash(_('Notification settings updated'), 'success')
    return redirect(url_for('auth.settings') + '#notifications')


@bp.route('/branding', methods=['POST'])
@login_required
@admin_required
def branding():

    # Save branding settings
    AppSettings.set('app_name', request.form.get('app_name', 'Pitstop'))
    AppSettings.set('app_tagline', request.form.get('app_tagline', 'Maintenance Tracker'))
    color = validate_hex_color(request.form.get('primary_color'))
    AppSettings.set('primary_color', color or '#0284c7')

    # Handle logo upload
    if 'logo' in request.files:
        file = request.files['logo']
        if file and file.filename and allowed_file(file.filename):
            # Delete old logo
            old_logo = AppSettings.get('logo_filename')
            if old_logo:
                old_path = os.path.join(current_app.config['UPLOAD_FOLDER'], old_logo)
                if os.path.exists(old_path):
                    os.remove(old_path)

            filename = f"logo_{uuid.uuid4().hex}_{secure_filename(file.filename)}"
            file.save(os.path.join(current_app.config['UPLOAD_FOLDER'], filename))
            AppSettings.set('logo_filename', filename)

    flash(_('Branding settings updated successfully'), 'success')
    return redirect(url_for('auth.settings') + '#branding')


@bp.route('/branding/remove-logo', methods=['POST'])
@login_required
@admin_required
def remove_logo():
    """Remove the uploaded logo"""
    logo_filename = AppSettings.get('logo_filename')
    if logo_filename:
        logo_path = os.path.join(current_app.config['UPLOAD_FOLDER'], logo_filename)
        if os.path.exists(logo_path):
            os.remove(logo_path)
        AppSettings.set('logo_filename', '')

    flash(_('Logo removed successfully'), 'success')
    return redirect(url_for('auth.settings') + '#branding')


@bp.route('/dvla-settings', methods=['POST'])
@login_required
@admin_required
def dvla_settings():
    """Update DVLA API settings (admin only)"""

    api_key = request.form.get('dvla_api_key', '').strip()
    AppSettings.set('dvla_api_key', api_key)

    flash(_('DVLA settings updated'), 'success')
    return redirect(url_for('auth.settings') + '#services-dvla')


@bp.route('/tessie-settings', methods=['POST'])
@login_required
@admin_required
def tessie_settings():
    """Update Tessie API settings (admin only)"""

    api_token = request.form.get('tessie_api_token', '').strip()
    AppSettings.set('tessie_api_token', api_token)

    flash(_('Tessie settings updated'), 'success')
    return redirect(url_for('auth.settings') + '#services-tessie')


@bp.route('/actual-settings', methods=['POST'])
@login_required
@admin_required
def actual_settings():
    """Update Actual Budget settings (admin only)"""
    api_url = request.form.get('actual_api_url', '').strip().rstrip('/')
    if api_url and not api_url.startswith(('http://', 'https://')):
        flash(_('Actual Budget API URL must start with http:// or https://'), 'error')
        return redirect(url_for('auth.settings') + '#services-actual')

    sync_start = request.form.get('actual_sync_start', '').strip()
    if sync_start:
        try:
            datetime.strptime(sync_start, '%Y-%m-%d')
        except ValueError:
            flash(_('Invalid import start date'), 'error')
            return redirect(url_for('auth.settings') + '#services-actual')

    AppSettings.set('actual_api_url', api_url)
    AppSettings.set('actual_budget_sync_id', request.form.get('actual_budget_sync_id', '').strip())
    AppSettings.set('actual_sync_start', sync_start)
    AppSettings.set('actual_sync_enabled', 'true' if request.form.get('actual_sync_enabled') else 'false')

    # Secrets are never rendered back into the page; blank keeps the stored value
    for key in ('actual_api_key', 'actual_budget_password'):
        value = request.form.get(key, '').strip()
        if value:
            AppSettings.set(key, value)
    if request.form.get('actual_clear_password'):
        AppSettings.set('actual_budget_password', '')

    flash(_('Actual Budget settings updated'), 'success')
    return redirect(url_for('auth.settings') + '#services-actual')


@bp.route('/sms-settings', methods=['POST'])
@login_required
@admin_required
def sms_settings():
    """Update SMS (voip.ms) settings (admin only)"""
    AppSettings.set('sms_enabled', 'true' if request.form.get('sms_enabled') else 'false')
    AppSettings.set('sms_reply_via', 'notification' if request.form.get('sms_reply_via') == 'notification' else 'sms')
    AppSettings.set('voipms_api_username', request.form.get('voipms_api_username', '').strip())

    # Never rendered back into the page; blank keeps the stored value
    password = request.form.get('voipms_api_password', '').strip()
    if password:
        AppSettings.set('voipms_api_password', password)

    if request.form.get('sms_new_secret') or not AppSettings.get('sms_webhook_secret'):
        AppSettings.set('sms_webhook_secret', secrets.token_urlsafe(32))

    flash(_('SMS settings updated'), 'success')
    return redirect(url_for('auth.settings') + '#services-sms')


@bp.route('/ai-settings', methods=['POST'])
@login_required
@admin_required
def ai_settings():
    """Update AI model settings (admin only)"""
    base_url = request.form.get('ai_base_url', '').strip().rstrip('/')
    if base_url and not base_url.startswith(('http://', 'https://')):
        flash(_('AI base URL must start with http:// or https://'), 'error')
        return redirect(url_for('auth.settings') + '#services-ai')

    # Never rendered back into the page; blank keeps the stored key, unless it belongs to another server
    api_key = request.form.get('ai_api_key', '').strip()
    if api_key or not ai.same_server(base_url, AppSettings.get('ai_base_url') or ''):
        AppSettings.set('ai_api_key', api_key)
    AppSettings.set('ai_base_url', base_url)
    AppSettings.set('ai_model', request.form.get('ai_model', '').strip())

    flash(_('AI settings updated'), 'success')
    return redirect(url_for('auth.settings') + '#services-ai')


@bp.route('/actual-mapping', methods=['GET', 'POST'])
@login_required
@admin_required
def actual_mapping():
    """Map Actual Budget categories to a vehicle + expense category (admin only)"""
    from app.models import Vehicle, EXPENSE_CATEGORIES
    from app.services.actual_budget import ActualBudgetService

    if request.method == 'POST':
        valid_vehicle_ids = {v.id for v in Vehicle.query.all()}
        category_map = {}
        for category_id in request.form.getlist('category_ids'):
            vehicle_id = request.form.get(f'vehicle_{category_id}', type=int)
            if not vehicle_id or vehicle_id not in valid_vehicle_ids:
                continue
            expense_category = request.form.get(f'category_{category_id}')
            if expense_category not in dict(EXPENSE_CATEGORIES):
                expense_category = 'other'
            category_map[category_id] = {
                'name': request.form.get(f'name_{category_id}', '')[:100],
                'vehicle_id': vehicle_id,
                'category': expense_category,
            }
        AppSettings.set('actual_category_map', json.dumps(category_map))
        flash(_('Actual Budget category mapping saved'), 'success')
        return redirect(url_for('auth.settings') + '#services-actual')

    success, result = ActualBudgetService.get_categories()
    categories = []
    error = None
    if success:
        categories = sorted(
            (c for c in (result or []) if not c.get('hidden') and not c.get('is_income')),
            key=lambda c: (c.get('name') or '').lower(),
        )
    else:
        error = result

    return render_template('auth/actual_mapping.html',
                           categories=categories,
                           error=error,
                           category_map=ActualBudgetService.get_category_map(),
                           vehicles=Vehicle.query.order_by(Vehicle.name).all(),
                           expense_categories=EXPENSE_CATEGORIES)


@bp.route('/registration-settings', methods=['POST'])
@login_required
@admin_required
def registration_settings():
    """Update registration settings (admin only)"""

    enabled = 'true' if request.form.get('registration_enabled') else 'false'
    AppSettings.set('registration_enabled', enabled)

    flash(_('Registration settings updated'), 'success')
    return redirect(url_for('auth.settings') + '#account')


@bp.route('/users')
@login_required
@admin_required
def users():
    users = User.query.all()
    return render_template('auth/users.html', users=users)


@bp.route('/users/<int:user_id>/toggle-admin', methods=['POST'])
@login_required
@admin_required
def toggle_admin(user_id):
    user = User.query.get_or_404(user_id)
    if user.id != current_user.id:
        user.is_admin = not user.is_admin
        db.session.commit()
        flash(_('Admin status updated for %(username)s') % {'username': user.username}, 'success')

    return redirect(url_for('auth.users'))


@bp.route('/users/<int:user_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_user(user_id):
    user = User.query.get_or_404(user_id)
    if user.id != current_user.id:
        db.session.delete(user)
        db.session.commit()
        flash(_('User %(username)s deleted') % {'username': user.username}, 'success')

    return redirect(url_for('auth.users'))


@bp.route('/users/<int:user_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_user(user_id):
    """Edit a user's details (admin only)"""
    user = User.query.get_or_404(user_id)

    if request.method == 'POST':
        new_email = request.form.get('email', '').strip()
        if new_email and new_email != user.email:
            existing = User.query.filter(User.email == new_email, User.id != user.id).first()
            if existing:
                flash(_('Email already in use by another account'), 'error')
                return render_template('auth/edit_user.html', user=user)
            user.email = new_email

        new_password = request.form.get('new_password', '').strip()
        if new_password:
            confirm_password = request.form.get('confirm_new_password', '')
            if new_password != confirm_password:
                flash(_('Passwords do not match'), 'error')
                return render_template('auth/edit_user.html', user=user)
            is_valid, error_msg = validate_password_strength(new_password)
            if not is_valid:
                flash(error_msg, 'error')
                return render_template('auth/edit_user.html', user=user)
            user.set_password(new_password)
            user.register_successful_login()

        is_admin = request.form.get('is_admin') == 'on'
        if user.id != current_user.id:
            user.is_admin = is_admin

        db.session.commit()
        flash(_('User %(username)s updated successfully') % {'username': user.username}, 'success')
        return redirect(url_for('auth.users'))

    return render_template('auth/edit_user.html', user=user)


@bp.route('/users/create', methods=['GET', 'POST'])
@login_required
@admin_required
def create_user():
    """Create a new user (admin only)"""
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')
        is_admin = request.form.get('is_admin') == 'on'

        if not username or not email or not password:
            flash(_('Username, email, and password are required'), 'error')
            return render_template('auth/create_user.html')

        if password != confirm_password:
            flash(_('Passwords do not match'), 'error')
            return render_template('auth/create_user.html')

        is_valid, error_msg = validate_password_strength(password)
        if not is_valid:
            flash(error_msg, 'error')
            return render_template('auth/create_user.html')

        if User.query.filter_by(username=username).first():
            flash(_('Username already exists'), 'error')
            return render_template('auth/create_user.html')

        if User.query.filter_by(email=email).first():
            flash(_('Email already in use'), 'error')
            return render_template('auth/create_user.html')

        user = User(username=username, email=email, is_admin=is_admin)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()

        flash(_('User %(username)s created successfully') % {'username': username}, 'success')
        return redirect(url_for('auth.users'))

    return render_template('auth/create_user.html')



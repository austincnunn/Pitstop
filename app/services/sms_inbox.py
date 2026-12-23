"""Handles texts sent to Pitstop: who sent them, what to answer, and how the answer gets back."""
import json
import logging
import threading
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import AppSettings, SmsMessage, User
from app.services.notifications import NotificationService
from app.services.voipms import VoipMsService, normalize_phone

logger = logging.getLogger(__name__)

DAILY_LIMIT = 100  # messages handled per user per 24 hours
MAX_BODY_LENGTH = 2048
MAX_MEDIA = 10


def is_enabled():
    return AppSettings.get('sms_enabled', 'false') == 'true'


def receive(from_number, to_number, body, media_urls, provider_id):
    """Store an incoming text and handle it in the background.

    Unknown senders are dropped without a reply, so strangers can't fill the database
    or run up a bill. Redeliveries of a message we already have are ignored.
    """
    sender = normalize_phone(from_number)
    user = User.query.filter_by(phone_number=sender).first() if sender else None
    media_urls = media_urls[:MAX_MEDIA]

    # Shown to admins on the settings page: tells "never arrived" apart from "unknown number"
    AppSettings.set('sms_last_received', json.dumps({
        'at': datetime.utcnow().isoformat(timespec='seconds'),
        'from': (sender or '')[-4:],
        'known': bool(user),
        'photos': len(media_urls),
    }))
    if not user:
        logger.warning('Ignored a text from an unknown number ending in %s', (sender or '?')[-4:])
        return

    since = datetime.utcnow() - timedelta(days=1)
    if SmsMessage.query.filter(SmsMessage.user_id == user.id, SmsMessage.created_at >= since).count() >= DAILY_LIMIT:
        logger.warning('Ignored a text from %s: daily limit of %s reached', user.username, DAILY_LIMIT)
        return

    message = SmsMessage(
        user_id=user.id,
        provider_id=f'{provider_id[:40]}:{sender}' if provider_id else None,
        from_number=sender,
        to_number=normalize_phone(to_number),
        body=(body or '')[:MAX_BODY_LENGTH],
        media_urls=json.dumps(media_urls),
    )
    db.session.add(message)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return
    dispatch(message.id)


def dispatch(message_id):
    """Process a stored message on a thread, so voip.ms gets its answer straight away."""
    # ponytail: a restart mid-message leaves it at 'received'; add a sweep once messages create entries
    app = current_app._get_current_object()

    def run():
        with app.app_context():
            process(message_id)

    threading.Thread(target=run, daemon=True, name=f'sms-{message_id}').start()


def process(message_id):
    message = db.session.get(SmsMessage, message_id)
    try:
        success, error = send_reply(message, build_reply(message))
    except Exception as e:
        logger.exception('Error handling text #%s', message_id)
        db.session.rollback()
        success, error = False, type(e).__name__
    message.status = 'done' if success else 'failed'
    message.error = error
    message.processed_at = datetime.utcnow()
    db.session.commit()
    if not success:
        logger.warning('Could not reply to text #%s: %s', message_id, error)


def build_reply(message):
    """The answer to a text. Creating entries from texts comes next; for now this proves the round trip."""
    if message.body.strip().lower() == 'ping':
        return 'pong'
    photos = len(json.loads(message.media_urls))
    got = f"your text and {photos} photo{'s' if photos != 1 else ''}" if photos else 'your text'
    return f'Pitstop got {got}, but can\'t log entries by text yet. Send "ping" to test.'


def send_reply(message, text):
    """Reply by SMS, or through the user's notification method if that's the setting or SMS fails."""
    if AppSettings.get('sms_reply_via', 'sms') == 'sms':
        success, error = VoipMsService.send_sms(message.to_number, message.from_number, text)
        if success:
            return True, None
        sms_error = f'SMS: {error}; '
        logger.warning('SMS reply failed (%s); using the notification method instead', error)
    else:
        sms_error = ''

    success, error = NotificationService.send_notification(message.user, 'Pitstop', text)
    return success, None if success else f'{sms_error}notification: {error}'

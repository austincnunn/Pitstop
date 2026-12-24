"""Handles texts sent to Pitstop: who sent them, what to answer, and how the answer gets back."""
import json
import logging
import threading
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import AppSettings, SmsMessage, User
from app.services import sms_agent
from app.services.notifications import NotificationService
from app.services.voipms import VoipMsService, normalize_phone

logger = logging.getLogger(__name__)

DAILY_LIMIT = 100  # messages handled per user per 24 hours
MAX_BODY_LENGTH = 2048
MAX_MEDIA = 10
STUCK_AFTER = timedelta(minutes=10)
TOO_OLD = timedelta(hours=1)  # a text left over from before a restart; the user will have moved on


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
    dispatch(user.id)


def dispatch(user_id):
    """Handle a user's waiting texts on a thread, so voip.ms gets its answer straight away."""
    app = current_app._get_current_object()

    def run():
        with app.app_context():
            process_waiting(user_id)

    thread = threading.Thread(target=run, daemon=True, name=f'sms-user-{user_id}')
    thread.start()
    return thread


def process_waiting(user_id):
    """Handle a user's texts one at a time and in order: each can change the draft the next one is about."""
    while (message := _claim_next(user_id)) is not None:
        process(message)


def _claim_next(user_id):
    """Mark the oldest waiting text as ours, or return None if there is none or another thread is on it.

    That thread looks for more texts when it finishes, so nothing gets left behind.
    """
    now = datetime.utcnow()
    texts = SmsMessage.query.filter_by(user_id=user_id)
    # A restart can leave a text at 'processing' for good, hence the time limit
    if texts.filter(SmsMessage.status == 'processing', SmsMessage.started_at > now - STUCK_AFTER).first():
        return None
    message = texts.filter(
        SmsMessage.status == 'received', SmsMessage.created_at > now - TOO_OLD).order_by(SmsMessage.id).first()
    if not message:
        return None
    claimed = SmsMessage.query.filter_by(id=message.id, status='received').update(
        {'status': 'processing', 'started_at': now}, synchronize_session=False)
    db.session.commit()
    return message if claimed else None


def process(message):
    message_id = message.id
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
    photos = json.loads(message.media_urls)
    if photos and not message.body.strip():
        return "I can't read photos yet. Text me the details instead."
    reply = sms_agent.handle(message.user, message.body)
    return f"{reply} (I can't read photos yet.)" if photos else reply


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

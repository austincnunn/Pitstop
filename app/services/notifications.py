"""Notification service for sending reminders via various methods."""
import ipaddress
import smtplib
import socket
import json
from html import escape
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
from urllib.parse import urlsplit
from urllib.request import urlopen, Request, build_opener, HTTPRedirectHandler
from urllib.error import URLError, HTTPError
from app.models import AppSettings


class _NoRedirect(HTTPRedirectHandler):
    """Don't follow redirects, so a public URL can't bounce the request onto the internal network."""
    def redirect_request(self, *args, **kwargs):
        return None


_user_url_opener = build_opener(_NoRedirect)


def _user_url_error(url, allow_private):
    """Why a user-supplied notification URL can't be used, or None if it can.

    Non-admin users may only reach public addresses, so they can't use the server to probe
    the private network. Admins may target LAN services such as Home Assistant.
    """
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        return "URL must use http or https"
    if allow_private:
        return None
    # ponytail: checks the address at send time, then connects separately; DNS rebinding between
    # the two is possible. Pin the resolved IP on the connection if that ever matters here.
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, ValueError):
        return f"Could not resolve {parts.hostname}"
    if any(not ipaddress.ip_address(info[4][0].split('%')[0]).is_global for info in infos):
        return "Only admins can send notifications to private or local network addresses"
    return None


class NotificationService:
    """Service for sending notifications through various channels."""

    @staticmethod
    def get_smtp_config():
        """Get SMTP configuration from app settings."""
        return {
            'host': AppSettings.get('smtp_host'),
            'port': int(AppSettings.get('smtp_port', '587')),
            'username': AppSettings.get('smtp_username'),
            'password': AppSettings.get('smtp_password'),
            'sender': AppSettings.get('smtp_sender'),
            'sender_name': AppSettings.get('smtp_sender_name', 'Pitstop'),
            'use_tls': AppSettings.get('smtp_tls', 'true') == 'true',
            'use_ssl': AppSettings.get('smtp_ssl', 'false') == 'true',
        }

    @staticmethod
    def send_email(to_email, subject, body, html_body=None, attachments=None):
        """Send an email using configured SMTP settings.

        attachments: optional list of (filename, bytes) tuples.
        """
        config = NotificationService.get_smtp_config()

        if not config['host'] or not config['username']:
            return False, "SMTP not configured"

        try:
            body_part = MIMEMultipart('alternative')

            # Attach plain text
            body_part.attach(MIMEText(body, 'plain'))

            # Attach HTML if provided
            if html_body:
                body_part.attach(MIMEText(html_body, 'html'))

            if attachments:
                msg = MIMEMultipart('mixed')
                msg.attach(body_part)
                for filename, data in attachments:
                    part = MIMEApplication(data)
                    part.add_header('Content-Disposition', 'attachment', filename=filename)
                    msg.attach(part)
            else:
                msg = body_part

            msg['Subject'] = subject
            msg['From'] = f"{config['sender_name']} <{config['sender']}>"
            msg['To'] = to_email

            # Connect to SMTP server
            if config['use_ssl']:
                server = smtplib.SMTP_SSL(config['host'], config['port'])
            else:
                server = smtplib.SMTP(config['host'], config['port'])
                if config['use_tls']:
                    server.starttls()

            server.login(config['username'], config['password'])
            server.sendmail(config['sender'], to_email, msg.as_string())
            server.quit()

            return True, None
        except Exception as e:
            return False, str(e)

    @staticmethod
    def send_webhook(webhook_url, payload, allow_private=False):
        """Send a notification via webhook (HTTP POST with JSON)."""
        if not webhook_url:
            return False, "Webhook URL not configured"
        error = _user_url_error(webhook_url, allow_private)
        if error:
            return False, error

        try:
            data = json.dumps(payload).encode('utf-8')
            req = Request(webhook_url, data=data, headers={
                'Content-Type': 'application/json',
                'User-Agent': 'Pitstop-Vehicle-Manager/1.0'
            })
            with _user_url_opener.open(req, timeout=10) as response:
                return True, None
        except HTTPError as e:
            return False, f"HTTP {e.code}: {e.reason}"
        except URLError as e:
            return False, f"URL Error: {e.reason}"
        except Exception as e:
            return False, str(e)

    @staticmethod
    def send_ntfy(topic, title, message, priority='default', allow_private=False):
        """Send a notification via ntfy.sh or self-hosted ntfy server."""
        if not topic:
            return False, "ntfy topic not configured"

        # Determine URL - if it looks like a URL, use it directly
        if topic.startswith('http://') or topic.startswith('https://'):
            url = topic
            error = _user_url_error(url, allow_private)
            if error:
                return False, error
        else:
            url = f"https://ntfy.sh/{topic}"

        try:
            data = message.encode('utf-8')
            req = Request(url, data=data, headers={
                'Title': title,
                'Priority': priority,
                'Tags': 'car',
            })
            with _user_url_opener.open(req, timeout=10) as response:
                return True, None
        except HTTPError as e:
            return False, f"HTTP {e.code}: {e.reason}"
        except URLError as e:
            return False, f"URL Error: {e.reason}"
        except Exception as e:
            return False, str(e)

    @staticmethod
    def send_pushover(user_key, title, message, priority=0):
        """Send a notification via Pushover."""
        app_token = AppSettings.get('pushover_app_token')

        if not app_token:
            return False, "Pushover app token not configured by administrator"
        if not user_key:
            return False, "Pushover user key not configured"

        try:
            data = {
                'token': app_token,
                'user': user_key,
                'title': title,
                'message': message,
                'priority': priority,
            }
            encoded_data = json.dumps(data).encode('utf-8')
            req = Request(
                'https://api.pushover.net/1/messages.json',
                data=encoded_data,
                headers={'Content-Type': 'application/json'}
            )
            with urlopen(req, timeout=10) as response:
                return True, None
        except HTTPError as e:
            return False, f"HTTP {e.code}: {e.reason}"
        except URLError as e:
            return False, f"URL Error: {e.reason}"
        except Exception as e:
            return False, str(e)

    @staticmethod
    def send_notification(user, title, message, reminder=None):
        """
        Send a notification to a user using their preferred method.

        Args:
            user: User object with notification preferences
            title: Notification title
            message: Notification message body
            reminder: Optional Reminder object for additional context
        """
        method = user.notification_method or 'email'

        # Build payload for webhook
        payload = {
            'title': title,
            'message': message,
            'user_email': user.email,
            'timestamp': __import__('datetime').datetime.utcnow().isoformat(),
        }
        if reminder:
            payload.update({
                'reminder_id': reminder.id,
                'reminder_title': reminder.title,
                'vehicle_name': reminder.vehicle.name if reminder.vehicle else None,
                'due_date': reminder.due_date.isoformat() if reminder.due_date else None,
                'reminder_type': reminder.reminder_type,
            })

        if method == 'email':
            html_body = f"""
            <html>
            <head>
                <style>
                    @import url('https://fonts.googleapis.com/css2?family=Atkinson+Hyperlegible:ital,wght@0,400;0,700;1,400;1,700&display=swap');
                </style>
            </head>
            <body style="font-family: 'Atkinson Hyperlegible', Arial, sans-serif; padding: 20px;">
                <h2 style="color: #0284c7;">{escape(title)}</h2>
                <p>{escape(message)}</p>
                {"<p><strong>Vehicle:</strong> " + escape(reminder.vehicle.name) + "</p>" if reminder and reminder.vehicle else ""}
                {"<p><strong>Due Date:</strong> " + reminder.due_date.strftime('%B %d, %Y') + "</p>" if reminder and reminder.due_date else ""}
                <hr style="border: none; border-top: 1px solid #e5e7eb; margin: 20px 0;">
                <p style="color: #6b7280; font-size: 12px;">This notification was sent by Pitstop Maintenance Tracker.</p>
            </body>
            </html>
            """
            return NotificationService.send_email(user.email, title, message, html_body)

        elif method == 'webhook':
            return NotificationService.send_webhook(user.webhook_url, payload, allow_private=user.is_admin)

        elif method == 'ntfy':
            return NotificationService.send_ntfy(user.ntfy_topic, title, message, allow_private=user.is_admin)

        elif method == 'pushover':
            return NotificationService.send_pushover(user.pushover_user_key, title, message)

        else:
            return False, f"Unknown notification method: {method}"

    @staticmethod
    def send_test_notification(user):
        """Send a test notification to verify user's settings."""
        return NotificationService.send_notification(
            user,
            "Test Notification from Pitstop",
            "This is a test notification to verify your notification settings are working correctly.",
        )

    @staticmethod
    def test_smtp(config):
        """Test SMTP settings with the provided configuration."""
        try:
            if config.get('use_ssl') == 'true' or config.get('use_ssl') is True:
                server = smtplib.SMTP_SSL(config['host'], int(config['port']))
            else:
                server = smtplib.SMTP(config['host'], int(config['port']))
                if config.get('use_tls') == 'true' or config.get('use_tls') is True:
                    server.starttls()

            server.login(config['username'], config['password'])
            server.quit()
            return True, "SMTP connection successful"
        except Exception as e:
            return False, str(e)

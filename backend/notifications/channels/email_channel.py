"""
email_channel.py — notifications by email.

Two ways out, per channel:
  sendmail  hand the message to the machine's own mail system (postfix,
            msmtp, nullmailer, dma…), which decides where it goes — local
            mail to root, or relayed on. The command is
            notifications.sendmail_command, config-file-only like the
            notification script, since it runs as the backend's user.
  smtp      talk to a mail server directly (smtplib), with STARTTLS or TLS
            and an optional login. For machines without a mail system.
"""
import shlex
import smtplib
import socket
import ssl
import subprocess
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from notifications import format
from notifications.channel import Channel
from notifications.model import Notification
from settings import cfg

TIMEOUT_SECONDS = 30

cfg.register("notifications.sendmail_command",
    default="/usr/sbin/sendmail -t -oi", type="str", label="Sendmail command",
    section="Notifications", description="How email channels in sendmail mode hand over a message.",
    tooltip="Gets the whole message on stdin; -t takes the recipients from it. Any sendmail-compatible "
            "program works (postfix, msmtp, nullmailer, dma). Only settable in the config file.",
    file_only=True, restart_required=False,
)


class EmailChannel(Channel):
    def __init__(self, config: dict, **kw):
        super().__init__(**kw)
        self.config = config

    def message(self, notification: Notification) -> EmailMessage:
        c = self.config
        msg = EmailMessage()
        msg["Subject"] = format.subject(notification)
        msg["From"] = c["from"] or f"DriveCheck <drivecheck@{socket.getfqdn()}>"
        msg["To"] = ", ".join(c["to"])
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid("drivecheck")
        msg["X-DriveCheck-Severity"] = notification.severity.label
        msg.set_content(format.text(notification))
        return msg

    def send(self, notification: Notification) -> None:
        msg = self.message(notification)
        if self.config["mode"] == "sendmail":
            self._sendmail(msg)
        else:
            self._smtp(msg)

    def _sendmail(self, msg: EmailMessage) -> None:
        command = shlex.split(cfg.get("notifications.sendmail_command") or "")
        if not command:
            raise RuntimeError("no sendmail command set (notifications.sendmail_command)")
        try:
            result = subprocess.run(command, input=msg.as_bytes(), capture_output=True, timeout=TIMEOUT_SECONDS)
        except FileNotFoundError:
            raise RuntimeError(f"{command[0]} not found: install a mail system, or use SMTP") from None
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{command[0]} didn't finish within {TIMEOUT_SECONDS} s") from None
        if result.returncode != 0:
            tail = result.stderr.decode(errors="replace").strip()[-300:]
            raise RuntimeError(f"{command[0]} exited with {result.returncode}" + (f": {tail}" if tail else ""))

    def _smtp(self, msg: EmailMessage) -> None:
        c = self.config
        context = ssl.create_default_context()
        try:
            if c["smtp_security"] == "tls":
                server = smtplib.SMTP_SSL(c["smtp_host"], c["smtp_port"], timeout=TIMEOUT_SECONDS, context=context)
            else:
                server = smtplib.SMTP(c["smtp_host"], c["smtp_port"], timeout=TIMEOUT_SECONDS)
            with server:
                if c["smtp_security"] == "starttls":
                    server.starttls(context=context)
                if c["smtp_username"]:
                    server.login(c["smtp_username"], c["smtp_password"] or "")
                server.send_message(msg)
        except smtplib.SMTPAuthenticationError:
            raise RuntimeError("the mail server refused the username or password") from None
        except smtplib.SMTPNotSupportedError:
            raise RuntimeError("the mail server doesn't offer STARTTLS: try TLS or none") from None
        except (smtplib.SMTPException, OSError) as e:
            raise RuntimeError(f"{c['smtp_host']}:{c['smtp_port']}: {e}") from None

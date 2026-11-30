"""
log_channel.py — notifications into the system log (syslog / journald).

For people who already alert from their logs. Each message goes out at the
matching syslog priority, tagged "drivecheck", facility daemon: under
systemd it lands in the journal (`journalctl -t drivecheck -p warning`).
"""
import syslog

from notifications import format
from notifications.channel import Channel
from notifications.model import Notification, Severity

_PRIORITY = {
    Severity.INFO: syslog.LOG_INFO,
    Severity.NOTICE: syslog.LOG_NOTICE,
    Severity.WARNING: syslog.LOG_WARNING,
    Severity.CRITICAL: syslog.LOG_CRIT,
}


class LogChannel(Channel):
    def send(self, notification: Notification) -> None:
        syslog.openlog("drivecheck", syslog.LOG_PID, syslog.LOG_DAEMON)
        lines = [notification.title, *format.text(notification).splitlines()]
        syslog.syslog(_PRIORITY[notification.severity], " | ".join(line for line in lines if line))

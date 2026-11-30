"""
channel.py — where notifications go.

A Channel delivers a Notification somewhere (email, a webhook, a script, the
system log) and filters what it takes: a minimum severity and, optionally, a
set of event kinds. send() raises on failure; the dispatcher retries.
"""
from abc import ABC, abstractmethod

from notifications.model import Event, Notification, Severity


class Channel(ABC):
    def __init__(self, channel_id: str, name: str,
                 min_severity: Severity = Severity.WARNING, kinds: set[str] | None = None):
        self.id = channel_id
        self.name = name
        self.min_severity = min_severity
        self.kinds = kinds          # None: every kind

    def accepts(self, event: Event) -> bool:
        return event.severity >= self.min_severity and (self.kinds is None or event.kind in self.kinds)

    @abstractmethod
    def send(self, notification: Notification) -> None:
        """Deliver it, or raise with a message worth showing in the UI."""

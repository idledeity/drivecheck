"""
model.py — what a notification is.

An Event is what a source (the collector, the job registry) reports; once
stored it's a Notification, with the deliveries made for it. Severities are
ordered like syslog's: info < notice < warning < critical. A channel takes
everything at or above its minimum.
"""
from dataclasses import dataclass, field
from enum import IntEnum


class Severity(IntEnum):
    INFO = 10       # a condition cleared, a drive appeared
    NOTICE = 20     # worth telling someone, nothing wrong: a task or batch finished
    WARNING = 30    # something got worse
    CRITICAL = 40   # act now: failing drive, data at risk

    @property
    def label(self) -> str:
        return self.name.lower()

    @classmethod
    def parse(cls, value: str) -> "Severity":
        try:
            return cls[value.upper()]
        except KeyError:
            raise ValueError(f"unknown severity {value!r}: one of {', '.join(s.label for s in cls)}") from None

    def and_above(self) -> list[str]:
        return [s.label for s in Severity if s >= self]


@dataclass(frozen=True)
class Event:
    kind: str                       # what it's about, for channel filters (e.g. "health", "task")
    severity: Severity
    title: str                      # one line: an email subject, a push title
    body: str = ""
    drive_guid: str | None = None
    # The condition it's about (e.g. "health_band:<guid>"): a later event
    # with the same key closes this one. None for one-off events.
    key: str | None = None
    facts: dict = field(default_factory=dict)
    resolves: bool = False          # the key's condition cleared


@dataclass(frozen=True)
class Delivery:
    channel_id: str
    status: str                     # "pending" | "sent" | "failed"
    attempts: int
    error: str | None
    updated_at: str


@dataclass(frozen=True)
class Notification:
    id: int
    created_at: str
    kind: str
    severity: Severity
    title: str
    body: str
    drive_guid: str | None
    key: str | None
    facts: dict
    resolves: bool
    resolved_at: str | None
    acked_at: str | None
    deliveries: tuple[Delivery, ...] = ()

    @property
    def open(self) -> bool:
        """A condition still current: keyed, not cleared, not superseded."""
        return self.key is not None and not self.resolves and self.resolved_at is None

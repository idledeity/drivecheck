"""
state.py — noticing a watched condition change, once.

Sources call observe(key, value) with a condition's current value (a
drive's health band, its pending-sector count) every time they read it.
The last value is kept in notify_state, so a change is reported once — not
on every read, and not again after a restart. The first value a key ever
gets is a silent baseline: a drive seen for the first time, or the first
start with notifications, reports nothing about how things already are.
"""
import json
import threading
from dataclasses import dataclass

from database import db
from system_utils import clock

_lock = threading.Lock()


@dataclass(frozen=True)
class Observed:
    first: bool         # never seen before: the value is a baseline, not a change
    previous: object    # the last value seen (None when first)
    value: object

    @property
    def changed(self) -> bool:
        return not self.first and self.previous != self.value


def observe(key: str, value) -> Observed:
    """Record value as key's latest and say how it relates to the last one.
    Values must be JSON-serializable; only a change is written."""
    encoded = json.dumps(value)
    with _lock:   # read and write as one step: two readers of a key can't both see the change
        stored = db.get_notify_state(key)
        if stored != encoded:
            db.set_notify_state(key, encoded, clock.now_iso())
    if stored is None:
        return Observed(first=True, previous=None, value=value)
    return Observed(first=False, previous=json.loads(stored), value=value)


MISSING = object()  # get()'s default: the key was never seen


def get(key: str, default=MISSING):
    """A key's stored value, for sources that need more than observe()'s
    "did it change" (a change that must hold for two reads, a count that rose)."""
    stored = db.get_notify_state(key)
    return default if stored is None else json.loads(stored)


def put(key: str, value) -> None:
    """Store a key's value (JSON-serializable), if it differs from what's stored."""
    encoded = json.dumps(value)
    with _lock:
        if db.get_notify_state(key) != encoded:
            db.set_notify_state(key, encoded, clock.now_iso())


def with_prefix(prefix: str) -> dict[str, object]:
    """Every stored key starting with prefix, with its value."""
    return {k: json.loads(v) for k, v in db.get_notify_states_with_prefix(prefix)}

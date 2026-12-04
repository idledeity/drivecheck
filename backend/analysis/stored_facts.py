"""
analysis.stored_facts — Stored facts a score needs beyond a read's own
signals: the attribute facts of a stored full read, for scoring a past point
(a history point, a job's before/after summary) with the same inputs the live
score had, and the earlier signal values the scorer judges change over time by.

A raw snapshot never changes once written, so its facts are cached by id. The
key includes captured_at too: SQLite can hand a pruned row's id to a new row,
and a new row never shares its time.
"""

import json
import logging
import threading
from datetime import datetime

from analysis.health import active_scorer
from database import db
from system_utils import clock

logger = logging.getLogger(__name__)

_CACHE_SIZE = 4096
_cache: dict[tuple[int, str], dict] = {}
_lock = threading.Lock()


def snapshot_extras(snapshot_id: int | None, captured_at: str | None) -> dict | None:
    """{smart_attributes, self_test_log} of the raw snapshot, or None if
    there's no id or the snapshot is gone (pruned) or isn't the one meant."""
    if snapshot_id is None:
        return None
    return many_snapshot_extras([(snapshot_id, captured_at)]).get(snapshot_id)


def many_snapshot_extras(snapshots: list[tuple[int, str | None]]) -> dict[int, dict]:
    """snapshot_extras for many (id, captured_at) at once, by id, loading the
    ones not cached in one query. Missing ones are left out."""
    with _lock:
        found = {sid: _cache[(sid, at)] for sid, at in snapshots if (sid, at) in _cache}
    wanted = {sid: at for sid, at in snapshots if sid not in found}
    if not wanted:
        return found
    loaded = {}
    for sid, at, attributes, self_test_log in db.get_raw_snapshot_facts(list(wanted)):
        if wanted[sid] is not None and wanted[sid] != at:
            continue    # the id now names a different read
        loaded[(sid, at)] = {
            "smart_attributes": json.loads(attributes) if attributes else [],
            "self_test_log": json.loads(self_test_log) if self_test_log else [],
        }
    logger.debug("loaded the facts of %d of %d raw snapshot(s)", len(loaded), len(wanted))
    with _lock:
        if len(_cache) + len(loaded) > _CACHE_SIZE:
            _cache.clear()
        _cache.update(loaded)
    return {**found, **{sid: extras for (sid, _), extras in loaded.items()}}


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def signal_history(guids: list[str], until: datetime, since: datetime | None = None,
                   ) -> dict[str, dict[str, list[tuple[datetime, float]]]]:
    """HealthFacts.history for each drive, by guid: the changes of each signal
    the active scorer asks for, from as far before `since` (default: until)
    as it asks, up to `until`. Covers every read in [since, until]."""
    needs = active_scorer().history_needs
    out: dict[str, dict[str, list]] = {g: {} for g in guids}
    if not needs or not guids:
        return out
    start = (since or until) - max(needs.values())
    for row in db.get_signal_changes(guids, list(needs), clock.iso(start), clock.iso(until)):
        out[row["drive_guid"]].setdefault(row["signal"], []).append(
            (clock.parse(row["captured_at"]), row["value"]))
    return out


def many_signal_histories(reads: list[tuple[str, datetime]]) -> dict[str, dict]:
    """signal_history for many reads at once ((guid, read time) pairs): one
    lookup per drive covering all its reads, by guid. A test only reads the
    changes up to each read's own time, so the reads can share it."""
    spans: dict[str, tuple[datetime, datetime]] = {}
    for guid, at in reads:
        lo, hi = spans.get(guid, (at, at))
        spans[guid] = (min(lo, at), max(hi, at))
    return {guid: signal_history([guid], hi, since=lo)[guid] for guid, (lo, hi) in spans.items()}

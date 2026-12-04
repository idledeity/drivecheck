"""
analysis.drive_history — Drive history for charts: bucketed vitals, signal
values where they change, the health score over time, and the jobs that ran.

Everything comes from stored facts (drive_vitals_rollup, drive_signals,
drive_raw_snapshots, jobs); the health series is scored here, when served, by
the current scorer — the one whose thresholds are published alongside it, so a
chart's threshold lines and status bands match the score. Each point is scored
with the signals at that time plus the attribute facts and self-test log of
the latest full read at or before it, the same inputs the live score had
(less any attribute read since that full read), and the earlier signal values
the scorer judges change over time by, as they were at that point.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from dataclasses import fields

from analysis.health import active_scorer, health_thresholds, score_signals
from analysis.stored_facts import many_snapshot_extras, signal_history
from database import db
from system_utils import clock
from drives.drive_models import DCSignals

logger = logging.getLogger(__name__)

# Range key -> (span, bucket width), both seconds. Roughly 300 buckets each,
# except 1h and 8h, which are limited by the rollup's one-minute resolution
# (8h takes two-minute buckets).
RANGES: dict[str, tuple[int, int]] = {
    "1h":  (3600,       60),
    "8h":  (8 * 3600,   120),
    "24h": (86400,      300),
    "7d":  (7 * 86400,  1800),
    "30d": (30 * 86400, 7200),
    "90d": (90 * 86400, 21600),
}

# Signals scored for health from their highest value per bucket, and not sent
# as change series: temperature changes often and is charted from vitals, and
# power-on hours change every hour — reading every change of either costs
# far more than a bucket-accurate health line is worth.
_BUCKETED_SIGNALS = ["temp", "power_on_hours"]

# Every other signal: each change is read, scored and sent.
_EXACT_SIGNALS = [f.name for f in fields(DCSignals) if f.name not in _BUCKETED_SIGNALS]

_ALL_SIGNALS = [f.name for f in fields(DCSignals)]

# drive_signals stores every value as REAL; these are booleans in DCSignals.
_BOOL_SIGNALS = {"smart_passed"}

# A change row (in _signal_series) that sets the full read's facts from then
# on: its value is that read's extras (None if they can't be read).
_FULL_READ = "__full_read__"

# A change row that only asks for a score: an earlier change ages out of the
# window a test looks back over (e.g. reallocations stop counting as growing),
# so the score can move with no new reading.
_RESCORE = "__rescore__"


def build_history(
    guids: list[str],
    range_key: str,
    now: datetime | None = None,
    describe_job: Callable[[object], dict] | None = None,
) -> dict:
    """The history of each drive in guids over range_key (a RANGES key), ending
    now. Buckets are aligned to whole multiples of the bucket width, so the same
    range fetched again a little later lines up with the first fetch.

    Times are ISO strings in UTC with an offset, as the database stores them
    (system_utils.clock); buckets are whole multiples of their width in real
    time, so they stay evenly spaced across a DST change.
    describe_job(row) can add fields to each job (e.g. its name and outcome,
    which need the operation registry)."""
    span, bucket = RANGES[range_key]
    now = now or clock.now()
    start = _floor(now - timedelta(seconds=span), bucket)
    start_iso, end_iso = clock.iso(start), clock.iso(now)
    logger.debug("building %s history for %d drive(s) from %s", range_key, len(guids), start_iso)

    drives: dict[str, dict] = {
        g: {"vitals": _empty_vitals(), "signals": {}, "health": [], "first_readings": {}} for g in guids}

    # Columnar: one list per field, index-aligned with "t" (the bucket start).
    # Buckets with no rollup rows — the drive wasn't seen, or the collector
    # wasn't running — are left out rather than sent as nulls.
    for row in db.get_vitals_buckets(guids, start_iso, end_iso, bucket):
        v = drives[row["drive_guid"]]["vitals"]
        v["t"].append(clock.iso(start + timedelta(seconds=row["bucket"] * bucket)))
        v["temp_avg"].append(_round(row["temp_avg"], 2))
        v["temp_min"].append(row["temp_min"])
        v["temp_max"].append(row["temp_max"])
        v["read_bps"].append(_round(row["read_bps"]))
        v["write_bps"].append(_round(row["write_bps"]))
        v["busy_pct"].append(_round(row["busy_pct"], 1))

    changes: dict[str, list] = {g: [] for g in guids}
    for row in db.get_signal_changes(guids, _EXACT_SIGNALS, start_iso, end_iso):
        changes[row["drive_guid"]].append(row)
    for guid, bucket_rows in _by_drive_and_signal(
            db.get_signal_buckets(guids, _BUCKETED_SIGNALS, start_iso, end_iso, bucket)):
        changes[guid].extend(_bucket_events(bucket_rows, start, bucket, now))
    full_reads = db.get_raw_snapshots_between(guids, start_iso, end_iso)
    facts = many_snapshot_extras([(row["id"], row["captured_at"]) for row in full_reads])
    for row in full_reads:
        changes[row["drive_guid"]].append(
            {"captured_at": row["captured_at"], "signal": _FULL_READ, "value": facts.get(row["id"])})
    history = signal_history(guids, now, since=start)
    for guid, rows in changes.items():
        rows.extend(_rescore_events(history[guid], start, now))
        rows.sort(key=lambda r: r["captured_at"])    # stable, so same-time rows keep their order
        drives[guid]["signals"], drives[guid]["health"] = _signal_series(rows, start_iso, history[guid])

    # When each signal was first reported, in or before the range: a counter
    # whose first reading lands in the range was not seen before, so its
    # first value is a reading, not a change (e.g. a signal a newer probe added).
    for row in db.get_first_readings(guids, _ALL_SIGNALS, end_iso):
        drives[row["drive_guid"]]["first_readings"][row["signal"]] = row["captured_at"]

    jobs = [
        {**_job(row), **(describe_job(row) if describe_job else {})}
        for row in db.get_jobs_between(guids, start_iso, end_iso)
    ]

    return {
        "range": range_key,
        "start": start_iso,
        "end": end_iso,
        "bucket_seconds": bucket,
        "thresholds": health_thresholds(),
        "drives": drives,
        "jobs": jobs,
    }


def _rescore_events(history: dict[str, list], start: datetime, end: datetime) -> list[dict]:
    """A _RESCORE row wherever one of the drive's earlier changes leaves the
    window a test looks back over, within [start, end)."""
    needs = active_scorer().history_needs
    return [{"captured_at": clock.iso(t + needs[signal]), "signal": _RESCORE, "value": None}
            for signal, changes in history.items() if signal in needs
            for t, _ in changes if start <= t + needs[signal] < end]


def _signal_series(rows: list, start_iso: str, history: dict | None = None) -> tuple[dict[str, list], list]:
    """One drive's change rows (time-ordered; bucketed signals at their bucket
    starts) as per-signal step series and a health step series. A value carried in from before the range is placed at
    the range start. Rows sharing a captured_at come from the same poll, so the
    score is taken once all of them are applied. _FULL_READ rows aren't a
    series: they set the attribute facts scored with from then on; _RESCORE
    rows only take a score. Each point is scored with history (see
    stored_facts.signal_history) as it stood then. Each health point carries
    the factors that made it, for the change log."""
    signals: dict[str, list] = {}
    health: list[dict] = []
    current: dict = {}
    extras: dict | None = None
    i = 0
    while i < len(rows):
        at = rows[i]["captured_at"]
        t = max(at, start_iso)
        while i < len(rows) and rows[i]["captured_at"] == at:
            name, value = rows[i]["signal"], rows[i]["value"]
            if name == _FULL_READ:
                extras = value
                i += 1
                continue
            if name == _RESCORE:
                i += 1
                continue
            if name in _BOOL_SIGNALS and value is not None:
                value = bool(value)
            elif isinstance(value, float) and value.is_integer():
                value = int(value)    # stored as REAL; counts read (and print) as ints
            current[name] = value
            if name not in _BUCKETED_SIGNALS:
                series = signals.setdefault(name, [])
                if series and series[-1]["t"] == t:
                    series[-1]["value"] = value    # two carried-in values both land on start
                else:
                    series.append({"t": t, "value": value})
            i += 1
        if not current:
            continue    # a full read before any signals: nothing to score yet
        scored = score_signals(current, extras, clock.parse(t), history)
        point = {"t": t, "health_pct": scored.health_pct, "health_status": scored.health_status,
                 "factors": scored.factors, "floor": scored.floor}
        if health and health[-1]["t"] == t:
            health[-1] = point
        elif not health or (health[-1]["health_pct"], health[-1]["health_status"]) != (point["health_pct"], point["health_status"]):
            health.append(point)
    return signals, health


_VITALS_FIELDS = ("t", "temp_avg", "temp_min", "temp_max", "read_bps", "write_bps", "busy_pct")


def _empty_vitals() -> dict[str, list]:
    return {field: [] for field in _VITALS_FIELDS}


def _by_drive_and_signal(rows):
    """Group rows ordered by drive and signal into (drive_guid, rows) runs."""
    run: list = []
    for row in rows:
        if run and (run[-1]["drive_guid"], run[-1]["signal"]) != (row["drive_guid"], row["signal"]):
            yield run[0]["drive_guid"], run
            run = []
        run.append(row)
    if run:
        yield run[0]["drive_guid"], run


def _bucket_events(rows: list, start: datetime, width: int, end: datetime) -> list[dict]:
    """One drive's per-bucket rows of one signal (see db.get_signal_buckets) as
    change events for _signal_series: at each bucket's start, its worst value —
    the higher of the bucket's own maximum and the value carried into it — and,
    when the next bucket has no change, the bucket's last value at the next
    bucket's start, since that is what holds from then on."""
    events: list[dict] = []
    carried = None
    for i, row in enumerate(rows):
        if row["bucket"] is None:                    # carried in from before the range
            carried = row["last_value"]
            events.append({"captured_at": clock.iso(start), "signal": row["signal"], "value": carried})
            continue
        at = start + timedelta(seconds=row["bucket"] * width)
        worst = row["max_value"] if carried is None else max(row["max_value"], carried)
        events.append({"captured_at": clock.iso(at), "signal": row["signal"], "value": worst})
        carried = row["last_value"]
        after = at + timedelta(seconds=width)
        next_bucket = rows[i + 1]["bucket"] if i + 1 < len(rows) else None
        if after < end and next_bucket != row["bucket"] + 1 and carried != worst:
            events.append({"captured_at": clock.iso(after), "signal": row["signal"], "value": carried})
    return events


def _job(row) -> dict:
    return {
        "id": row["id"],
        "drive_guid": row["drive_guid"],
        "operation": row["operation"],
        "category": row["category"],
        "status": row["status"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }


def _floor(dt: datetime, seconds: int) -> datetime:
    """dt rounded down to a whole multiple of `seconds` since the epoch — the
    same arithmetic as SQLite's unixepoch() in db.get_vitals_buckets, so
    bucket indexes line up."""
    epoch = int(dt.timestamp())
    return clock.from_timestamp(epoch - epoch % seconds)


def _round(value: float | None, digits: int = 0) -> float | None:
    return None if value is None else round(value, digits)

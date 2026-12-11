"""
db.py — SQLite persistence layer for drivecheck.

Raw sqlite3, no ORM. WAL mode is enabled once at init so the collector's
writes don't block API request reads. Every call opens its own short-lived
connection — sqlite3 connections aren't safe to share across threads, and
the access patterns here are infrequent enough that connection overhead
doesn't matter.
"""

import json
import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from system_utils import clock, paths
from drives.drive_models import DriveIOActivity
from jobs.job_models import Batch, Job

logger = logging.getLogger(__name__)

# Its own constant: _migrate_self_test_hours rebuilds the table from it.
_SELF_TESTS_TABLE = """
-- Every finished self-test entry seen in a drive's own log (see
-- record_self_tests), kept after the drive's log rolls it out — ATA's
-- standard log holds 21 entries of every type, so short tests can push a
-- long (extended) one out within weeks. One row per entry: the same test in later
-- reads only moves last_seen_at. Facts only; never pruned (a few rows a drive).
-- power_on_hours is as the log has it (ATA: 16 bits, wraps at 65536), unless
-- hours_source says otherwise: a SCSI log stamps every entry past 65,535
-- hours as 65535, so for those "seen" is the drive's power-on hours at the
-- read that first listed it, and "unknown" (stored as 65535) an entry already
-- in the log when DriveCheck first read it. seq tells apart entries that are
-- otherwise the same: saturated tests dated by one read's hours, numbered
-- oldest first across types, so (power_on_hours, seq) keeps the log's order.
CREATE TABLE IF NOT EXISTS drive_self_tests (
    drive_guid        TEXT NOT NULL,
    protocol          TEXT NOT NULL,     -- "ata" | "scsi": how to read the codes
    type_code         INTEGER NOT NULL,
    type              TEXT NOT NULL,
    result_code       INTEGER NOT NULL,
    result            TEXT NOT NULL,
    drive_report      TEXT NOT NULL,     -- "ok" | "marginal" | "failed"
    power_on_hours    INTEGER NOT NULL,
    hours_source      TEXT NOT NULL DEFAULT 'log',  -- "log" | "seen" | "unknown"
    seq               INTEGER NOT NULL DEFAULT 0,
    lba_first_failure INTEGER,
    first_seen_at     TEXT NOT NULL,
    last_seen_at      TEXT NOT NULL,     -- the latest full read whose log listed it
    PRIMARY KEY (drive_guid, protocol, type_code, power_on_hours, result_code, seq)
) WITHOUT ROWID;
"""

_SCHEMA = """
-- Drives recently removed, as JSON (drives.removed_drives): a row goes when
-- its drive is back, dismissed or old.
CREATE TABLE IF NOT EXISTS removed_drives (
    drive_guid TEXT PRIMARY KEY,
    entry_json TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS drive_records (
    guid           TEXT PRIMARY KEY,
    serial         TEXT,
    model          TEXT,
    capacity_bytes INTEGER,
    drive_type     TEXT,
    first_seen     TEXT NOT NULL,
    conflict_flag  INTEGER NOT NULL DEFAULT 0,
    label          TEXT,
    locked         INTEGER NOT NULL DEFAULT 0,
    bay            TEXT
);

-- One row per signal value *change* (see record_signals): a value holds from its
-- captured_at until the drive's next row for that signal. Presence over time is
-- in drive_heartbeats.
CREATE TABLE IF NOT EXISTS drive_signals (
    id          INTEGER PRIMARY KEY,
    drive_guid  TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    signal      TEXT NOT NULL,
    value       REAL
);

-- Covers value too, so history reads never touch the table (see _migrate v2).
CREATE INDEX IF NOT EXISTS idx_drive_signals_values
    ON drive_signals (drive_guid, signal, captured_at, value);

CREATE TABLE IF NOT EXISTS drive_raw_snapshots (
    id          INTEGER PRIMARY KEY,
    drive_guid  TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    probe       TEXT NOT NULL,
    raw_json    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_drive_raw_snapshots_lookup
    ON drive_raw_snapshots (drive_guid, captured_at);

CREATE TABLE IF NOT EXISTS drive_heartbeats (
    id              INTEGER PRIMARY KEY,
    drive_guid      TEXT NOT NULL,
    captured_at     TEXT NOT NULL,
    temp_c          INTEGER,
    raw_snapshot_id INTEGER
);

CREATE INDEX IF NOT EXISTS idx_drive_heartbeats_lookup
    ON drive_heartbeats (drive_guid, captured_at);

CREATE TABLE IF NOT EXISTS drive_vitals (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    drive_guid          TEXT NOT NULL,
    captured_at         TEXT NOT NULL,
    temp_c              INTEGER,
    temp_source         TEXT,
    read_iops           REAL,
    write_iops          REAL,
    read_bytes_per_sec  REAL,
    write_bytes_per_sec REAL,
    busy_pct            REAL
);

CREATE INDEX IF NOT EXISTS idx_drive_vitals_guid_captured
    ON drive_vitals (drive_guid, captured_at);

-- Per-minute rollup of drive_vitals, the source for history charts. Rebuildable
-- from drive_vitals while the raw rows last (see rollup_vitals); kept for the
-- full history window, while raw rows have their own, shorter one.
-- captured_at is the minute's start. *_avg are means over the minute's
-- non-null samples; temp_n / io_n count them, so coarser buckets can be
-- weighted correctly.
CREATE TABLE IF NOT EXISTS drive_vitals_rollup (
    drive_guid          TEXT NOT NULL,
    captured_at         TEXT NOT NULL,
    temp_n              INTEGER NOT NULL,
    temp_min            INTEGER,
    temp_avg            REAL,
    temp_max            INTEGER,
    io_n                INTEGER NOT NULL,
    read_iops_avg       REAL,
    write_iops_avg      REAL,
    read_bps_avg        REAL,
    write_bps_avg       REAL,
    busy_pct_avg        REAL,
    PRIMARY KEY (drive_guid, captured_at)
) WITHOUT ROWID;

-- drive_vitals_rollup again in 30-minute buckets, for long chart ranges (see
-- rollup_vitals_30m). Same columns and meaning; captured_at is the bucket start.
CREATE TABLE IF NOT EXISTS drive_vitals_rollup_30m (
    drive_guid          TEXT NOT NULL,
    captured_at         TEXT NOT NULL,
    temp_n              INTEGER NOT NULL,
    temp_min            INTEGER,
    temp_avg            REAL,
    temp_max            INTEGER,
    io_n                INTEGER NOT NULL,
    read_iops_avg       REAL,
    write_iops_avg      REAL,
    read_bps_avg        REAL,
    write_bps_avg       REAL,
    busy_pct_avg        REAL,
    PRIMARY KEY (drive_guid, captured_at)
) WITHOUT ROWID;

-- Single-row table of collector bookkeeping that must survive restarts.
CREATE TABLE IF NOT EXISTS collector_state (
    last_pruned_at TEXT
);

-- One row per job (queued/running/terminal). Active jobs are written on
-- creation and at RUNNING-transition so they survive a restart; terminal
-- jobs are updated in place when the operation finishes.
CREATE TABLE IF NOT EXISTS jobs (
    id             TEXT PRIMARY KEY,
    drive_guid     TEXT NOT NULL,
    operation      TEXT NOT NULL,
    category       TEXT NOT NULL,
    params_json    TEXT NOT NULL,
    status         TEXT NOT NULL,
    result_json    TEXT,
    error          TEXT,
    created_at     TEXT NOT NULL,
    started_at     TEXT,
    finished_at    TEXT,
    reattach_json  TEXT,
    -- Condensed SMART summaries around the run (see Job.smart_before/smart_after);
    -- each one's snapshot_id references the full report in drive_raw_snapshots.
    smart_before_json TEXT,
    smart_after_json  TEXT,
    queue_position    INTEGER, -- Job.queue_position: run order while queued, else NULL
    summary_log       TEXT,    -- Job.summary_log: the run's important output lines, or NULL
    batch_id          TEXT,    -- Job.batch_id: the batches row of a recipe's step, else NULL
    batch_step        INTEGER, -- Job.batch_step: the step's index in its drive's plan
    step_check_json   TEXT,    -- Job.step_check: the step's Check as stored data, or NULL
    storage_ack_json  TEXT     -- Job.storage_ack: acknowledged storage finding keys, or NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_drive_guid ON jobs (drive_guid, created_at);

-- One row per drive's run of a recipe (jobs.job_models.Batch); its steps are
-- jobs rows carrying its id. Facts only: the outcome is derived from those jobs.
CREATE TABLE IF NOT EXISTS batches (
    id              TEXT PRIMARY KEY,
    drive_guid      TEXT NOT NULL,
    recipe          TEXT NOT NULL,
    params_json     TEXT NOT NULL,
    stop_on_failure INTEGER NOT NULL,
    created_at      TEXT NOT NULL
);

""" + _SELF_TESTS_TABLE + """
-- One row per notification event (notifications.model.Event): the record of
-- what was said, when, about which drive — whatever channels it went to.
-- key names the condition it's about (e.g. "health_band:<guid>"); a later
-- event with the same key closes this one (resolved_at), so a key's open
-- condition is its newest row. Keyless events (a task finished) are one-offs.
CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT NOT NULL,
    kind        TEXT NOT NULL,
    severity    TEXT NOT NULL,     -- "info" | "notice" | "warning" | "critical"
    drive_guid  TEXT,
    key         TEXT,
    title       TEXT NOT NULL,
    body        TEXT NOT NULL,
    facts_json  TEXT NOT NULL,     -- the values behind the message
    resolves    INTEGER NOT NULL,  -- 1: the event says its key's condition cleared
    resolved_at TEXT,              -- when a later event with the same key closed it
    acked_at    TEXT               -- when someone marked it read in the UI
);

CREATE INDEX IF NOT EXISTS idx_notifications_created ON notifications (created_at);
CREATE INDEX IF NOT EXISTS idx_notifications_key ON notifications (key) WHERE key IS NOT NULL;

-- One row per (notification, channel) it was sent to. "pending" rows are
-- (re)tried by the dispatcher, also after a restart.
CREATE TABLE IF NOT EXISTS notification_deliveries (
    notification_id INTEGER NOT NULL,
    channel_id      TEXT NOT NULL,
    status          TEXT NOT NULL,      -- "pending" | "sent" | "failed" | "skipped" (a repeat, held back)
    attempts        INTEGER NOT NULL,
    error           TEXT,               -- the last attempt's error, if it failed
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (notification_id, channel_id)
) WITHOUT ROWID;

-- The last value seen for each watched condition (notifications.state), so
-- a change is noticed once, also across restarts. No row = never seen: the
-- first value is a silent baseline. Never pruned (one row per condition).
CREATE TABLE IF NOT EXISTS notify_state (
    key        TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
) WITHOUT ROWID;
"""


def _db_path() -> Path:
    return paths.data_dir() / "drivecheck.db"


# An idle connection held open for the process's life. SQLite checkpoints the
# WAL into the database and deletes it whenever the last connection closes, and
# every _connection() closes: without this, each small write (a vitals row every
# 10 s per drive) would create, fsync, checkpoint and delete the WAL, about five
# fsyncs a row on what is often the OS's own SSD. Held open, the WAL stays and
# is checkpointed every 1000 pages instead.
_keeper: sqlite3.Connection | None = None


@contextmanager
def _connection(durable: bool = False):
    """A connection that commits on leaving the block.

    By default the commit isn't synced: with WAL, NORMAL syncs at checkpoints,
    not on every commit. That can't corrupt the database, but a power cut can
    lose the last few seconds of commits, which is fine for readings the
    drives will report again (vitals, signals, snapshots). durable=True syncs
    the commit before returning, for what can't be read back from a drive: task
    and batch state, what the user set, notifications. The WAL is append-only,
    so a durable commit also makes every earlier commit durable (a task's
    "before" snapshot is kept once the task that names it is).
    """
    conn = sqlite3.connect(_db_path())
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute(f"PRAGMA synchronous = {'FULL' if durable else 'NORMAL'}")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init() -> None:
    """Create the database file and schema if needed, and enable WAL mode."""
    logger.info("initializing database: %s", _db_path())
    _db_path().parent.mkdir(parents=True, exist_ok=True)
    with _connection() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(_SCHEMA)
        _migrate(conn)
    global _keeper
    if _keeper is not None:   # init() again (tests): let the previous database go
        _keeper.close()
    _keeper = sqlite3.connect(_db_path(), check_same_thread=False)
    # SQLite opens the files on first use: one read makes the connection count.
    _keeper.execute("PRAGMA user_version").fetchone()


def _migrate(conn: sqlite3.Connection) -> None:
    """Apply schema changes that CREATE TABLE IF NOT EXISTS can't express on existing DBs."""
    drive_record_cols = {row[1] for row in conn.execute("PRAGMA table_info(drive_records)")}
    if "label" not in drive_record_cols:
        conn.execute("ALTER TABLE drive_records ADD COLUMN label TEXT")
    if "locked" not in drive_record_cols:
        conn.execute("ALTER TABLE drive_records ADD COLUMN locked INTEGER NOT NULL DEFAULT 0")
    if "bay" not in drive_record_cols:
        conn.execute("ALTER TABLE drive_records ADD COLUMN bay TEXT")

    job_cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
    if "reattach_json" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN reattach_json TEXT")
    for col in ("smart_before_json", "smart_after_json"):
        if col not in job_cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} TEXT")
    if "queue_position" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN queue_position INTEGER")
    if "summary_log" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN summary_log TEXT")
    for col, col_type in (("batch_id", "TEXT"), ("batch_step", "INTEGER"), ("step_check_json", "TEXT"),
                          ("storage_ack_json", "TEXT")):
        if col not in job_cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {col_type}")
    # After the batch_id migration: on an older DB the CREATE INDEX in _SCHEMA
    # can't be there yet (that runs before the column exists).
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_batch_id ON jobs (batch_id) WHERE batch_id IS NOT NULL")

    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < 1:
        # drive_signals used to get every signal on every poll; it now gets
        # changes only. Drop the rows that repeat the value before them.
        deleted = conn.execute(f"DELETE FROM drive_signals WHERE id IN ({_REPEATED_SIGNAL_IDS})").rowcount
        logger.info("compacted drive_signals to value changes: removed %d repeated row(s)", deleted)
        conn.execute("PRAGMA user_version = 1")
    if version < 2:
        # Superseded by idx_drive_signals_values (created by _SCHEMA), which also covers value.
        conn.execute("DROP INDEX IF EXISTS idx_drive_signals_lookup")
        conn.execute("PRAGMA user_version = 2")
    if version < 3:
        _migrate_times_to_utc(conn)
        conn.execute("PRAGMA user_version = 3")
    if version < 4:
        _migrate_self_test_hours(conn)
        conn.execute("PRAGMA user_version = 4")


# Every stored time column. Times were written as naive local wall-clock
# strings; they're now UTC with an explicit offset (system_utils.clock).
_TIME_COLUMNS = {
    "drive_records": ["first_seen"],
    "drive_signals": ["captured_at"],
    "drive_raw_snapshots": ["captured_at"],
    "drive_heartbeats": ["captured_at"],
    "drive_vitals": ["captured_at"],
    "drive_vitals_rollup": ["captured_at"],
    "drive_vitals_rollup_30m": ["captured_at"],
    "collector_state": ["last_pruned_at"],
    "jobs": ["created_at", "started_at", "finished_at"],
    "batches": ["created_at"],
    "drive_self_tests": ["first_seen_at", "last_seen_at"],
    # notifications, notification_deliveries, notify_state: written UTC from the start.
}

# A naive local "YYYY-MM-DDTHH:MM:SS[.ffffff]" column value as UTC with an
# offset. SQLite's 'utc' modifier applies the system's time zone rules as of
# that date (DST included) — the same zone the values were written in, by
# this process. Fractional seconds are carried over as written. The hour a
# DST change repeats can't be told apart, so it's read as its first pass.
_TO_UTC = "strftime('%Y-%m-%dT%H:%M:%S', substr({c}, 1, 19), 'utc') || substr({c}, 20) || '+00:00'"


# What a SCSI self-test log entry reads at or past 65,535 power-on hours
# (probes.telemetry.smartctl_self_test_log.SCSI_HOURS_SATURATED).
_SCSI_HOURS_SATURATED = 0xFFFF

_SELF_TEST_V3_COLUMNS = ("drive_guid, protocol, type_code, type, result_code, result, drive_report, "
                         "power_on_hours, lba_first_failure, first_seen_at, last_seen_at")


def _migrate_self_test_hours(conn: sqlite3.Connection) -> None:
    """v4: drive_self_tests gains hours_source and seq (seq joins the key, so
    the table is rebuilt), and SCSI rows stored as 65535 are dated the way
    record_self_tests now dates them: by the drive's power-on hours when first
    seen, or unknown for one already in the log at DriveCheck's first read."""
    if "seq" not in {row[1] for row in conn.execute("PRAGMA table_info(drive_self_tests)")}:
        conn.execute("ALTER TABLE drive_self_tests RENAME TO drive_self_tests_v3")
        conn.execute(_SELF_TESTS_TABLE)
        conn.execute(f"INSERT INTO drive_self_tests ({_SELF_TEST_V3_COLUMNS}) "
                     f"SELECT {_SELF_TEST_V3_COLUMNS} FROM drive_self_tests_v3")
        conn.execute("DROP TABLE drive_self_tests_v3")
    rows = conn.execute(
        """SELECT drive_guid, type_code, result_code, first_seen_at FROM drive_self_tests
            WHERE protocol = 'scsi' AND power_on_hours = ? AND hours_source = 'log'""",
        (_SCSI_HOURS_SATURATED,),
    ).fetchall()
    for guid, type_code, result_code, first_seen_at in rows:
        # As _record_saturated: dated only if DriveCheck had read the drive before.
        read_before = conn.execute(
            """SELECT 1 FROM drive_signals WHERE drive_guid = ? AND signal = 'power_on_hours' AND captured_at < ?
                LIMIT 1""",
            (guid, first_seen_at),
        ).fetchone() is not None
        hours = _power_on_hours_at(conn, guid, first_seen_at) if read_before else None
        conn.execute(
            """UPDATE drive_self_tests SET hours_source = ?, power_on_hours = ?
                WHERE drive_guid = ? AND protocol = 'scsi' AND type_code = ? AND result_code = ?
                  AND power_on_hours = ? AND seq = 0""",
            ("unknown" if hours is None else "seen", hours or _SCSI_HOURS_SATURATED,
             guid, type_code, result_code, _SCSI_HOURS_SATURATED),
        )
    if not rows:
        return
    # Rows sharing an hour all got seq 0: number them oldest first, as
    # _record_saturated does, so the next read can line them up with the log.
    # Rows first seen together can't be ordered any better than by type.
    groups = conn.execute(
        """SELECT drive_guid, power_on_hours FROM drive_self_tests WHERE hours_source != 'log'
            GROUP BY drive_guid, power_on_hours HAVING COUNT(*) > 1""").fetchall()
    for guid, hours in groups:
        keys = conn.execute(
            """SELECT type_code, result_code FROM drive_self_tests
                WHERE drive_guid = ? AND power_on_hours = ? AND hours_source != 'log'
                ORDER BY first_seen_at, type_code""",
            (guid, hours),
        ).fetchall()
        for seq, (type_code, result_code) in enumerate(keys):
            conn.execute(
                """UPDATE drive_self_tests SET seq = ? WHERE drive_guid = ? AND protocol = 'scsi'
                      AND type_code = ? AND result_code = ? AND power_on_hours = ?""",
                (seq, guid, type_code, result_code, hours),
            )
    logger.info("dated %d SCSI self-test entr(ies) logged past 65,535 power-on hours", len(rows))


def _power_on_hours_at(conn: sqlite3.Connection, guid: str, at: str) -> int | None:
    """The drive's power-on hours as of `at`: drive_signals keeps changes only,
    so the latest value recorded at or before it."""
    row = conn.execute(
        """SELECT value FROM drive_signals WHERE drive_guid = ? AND signal = 'power_on_hours' AND captured_at <= ?
            ORDER BY captured_at DESC LIMIT 1""",
        (guid, at),
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _migrate_times_to_utc(conn: sqlite3.Connection) -> None:
    """Rewrite every stored time from naive local to UTC (see _TIME_COLUMNS).
    Values that already carry an offset are left alone, so a partial run can
    be repeated. Converted values gain a "+00:00" suffix, so they never equal
    a not-yet-converted one: rewriting a (drive_guid, captured_at) key can't
    collide mid-update. Times inside JSON blobs (job SMART summaries, raw
    reports) stay as written; clock.parse reads a naive one as local."""
    for table, columns in _TIME_COLUMNS.items():
        for c in columns:
            n = conn.execute(
                f"UPDATE {table} SET {c} = {_TO_UTC.format(c=c)}"
                f" WHERE {c} IS NOT NULL AND {c} != '' AND {c} NOT LIKE '%+__:__' AND {c} NOT LIKE '%Z'"
            ).rowcount
            logger.info("converted %d %s.%s time(s) to UTC", n, table, c)


# Rows of drive_signals whose value equals the drive's previous value of that signal.
_REPEATED_SIGNAL_IDS = """
    SELECT id FROM (
        SELECT id, value,
               LAG(value) OVER (PARTITION BY drive_guid, signal ORDER BY captured_at, id) AS prev,
               LAG(id) OVER (PARTITION BY drive_guid, signal ORDER BY captured_at, id) AS prev_id
          FROM drive_signals)
     WHERE prev_id IS NOT NULL AND prev IS value
"""


# ---------------------------------------------------------------------------
# Drive records
# ---------------------------------------------------------------------------

def get_drive_record(guid: str) -> sqlite3.Row | None:
    """Return the persisted drive record for a GUID, or None if not yet seen."""
    logger.debug("looking up drive record: %s", guid)
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT * FROM drive_records WHERE guid = ?", (guid,)
        ).fetchone()


def upsert_drive_record(
    guid: str,
    serial: str | None,
    model: str | None,
    capacity_bytes: int | None,
    drive_type: str | None,
    first_seen: str,
) -> None:
    """
    Insert a drive record on first sighting, or refresh its identity fields on
    subsequent sightings. first_seen is preserved across updates.
    """
    logger.debug("upserting drive record: guid=%s serial=%s model=%s", guid, serial, model)
    with _connection() as conn:
        conn.execute(
            """
            INSERT INTO drive_records (guid, serial, model, capacity_bytes, drive_type, first_seen)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(guid) DO UPDATE SET
                serial = excluded.serial,
                model = excluded.model,
                capacity_bytes = excluded.capacity_bytes,
                drive_type = excluded.drive_type
            """,
            (guid, serial, model, capacity_bytes, drive_type, first_seen),
        )


def set_drive_label(guid: str, label: str | None) -> None:
    """Persist a user-assigned label for a drive."""
    logger.info("setting label for drive %s: %r", guid, label)
    with _connection(durable=True) as conn:
        conn.execute("UPDATE drive_records SET label = ? WHERE guid = ?", (label, guid))


def set_drive_bay(guid: str, bay: str | None) -> None:
    """Persist the bay the user says a drive is in (their own label, e.g. "3"
    or "Top row, 4"). Kept by GUID, which follows the serial, so it stays with
    the drive, not the slot: a moved drive keeps its old bay until re-entered."""
    logger.info("setting bay for drive %s: %r", guid, bay)
    with _connection(durable=True) as conn:
        conn.execute("UPDATE drive_records SET bay = ? WHERE guid = ?", (bay, guid))


def set_drive_locked(guid: str, locked: bool) -> None:
    """Persist the locked state for a drive."""
    logger.info("setting locked for drive %s: %s", guid, locked)
    with _connection(durable=True) as conn:
        conn.execute("UPDATE drive_records SET locked = ? WHERE guid = ?", (int(locked), guid))


def get_removed_drives() -> dict[str, str]:
    """{drive guid: its removed-drive entry, as JSON}."""
    with _connection() as conn:
        return dict(conn.execute("SELECT drive_guid, entry_json FROM removed_drives").fetchall())


def set_removed_drive(guid: str, entry_json: str) -> None:
    with _connection(durable=True) as conn:
        conn.execute("INSERT OR REPLACE INTO removed_drives (drive_guid, entry_json) VALUES (?, ?)",
                     (guid, entry_json))


def delete_removed_drive(guid: str) -> None:
    with _connection(durable=True) as conn:
        conn.execute("DELETE FROM removed_drives WHERE drive_guid = ?", (guid,))


# ---------------------------------------------------------------------------
# Time-series writes
# ---------------------------------------------------------------------------

def record_signals(guid: str, captured_at: str, signals: dict) -> None:
    """Write a drive_signals row for each non-null signal whose value differs
    from the drive's latest stored value of it (or that has none yet). An
    unchanged value is not written again: it holds until the next row."""
    candidates = {name: value for name, value in signals.items() if value is not None}
    if not candidates:
        logger.debug("no non-null signals to record for drive %s", guid)
        return
    with _connection() as conn:
        latest = _latest_signal_values(conn, guid, list(candidates))
        rows = [
            (guid, captured_at, name, value)
            for name, value in candidates.items()
            if name not in latest or latest[name] != value
        ]
        logger.debug("recording %d changed signal(s) of %d for drive %s", len(rows), len(candidates), guid)
        conn.executemany(
            "INSERT INTO drive_signals (drive_guid, captured_at, signal, value) VALUES (?, ?, ?, ?)",
            rows,
        )


def _latest_signal_values(conn: sqlite3.Connection, guid: str, names: list[str]) -> dict:
    """The drive's latest stored value of each named signal that has one."""
    latest = {}
    for name in names:
        row = conn.execute(
            "SELECT value FROM drive_signals WHERE drive_guid = ? AND signal = ?"
            " ORDER BY captured_at DESC, id DESC LIMIT 1",
            (guid, name),
        ).fetchone()
        if row is not None:
            latest[name] = row[0]
    return latest


def record_heartbeat(
    guid: str,
    captured_at: str,
    temp_c: int | None,
    raw_snapshot_id: int | None = None,
) -> None:
    """Record a poll heartbeat — presence and temperature at this point in time."""
    logger.debug("recording heartbeat for drive %s: temp_c=%s", guid, temp_c)
    with _connection() as conn:
        conn.execute(
            "INSERT INTO drive_heartbeats (drive_guid, captured_at, temp_c, raw_snapshot_id) VALUES (?, ?, ?, ?)",
            (guid, captured_at, temp_c, raw_snapshot_id),
        )


def record_vitals(
    guid: str,
    captured_at: str,
    temp_c: int | None,
    temp_source: str | None,
    io: DriveIOActivity,
) -> None:
    """Record a vitals reading — cheap temp + IO activity at this point in time."""
    record_vitals_many([(guid, captured_at, temp_c, temp_source, io)])


def record_vitals_many(rows: list[tuple[str, str, int | None, str | None, DriveIOActivity]]) -> None:
    """Record vitals readings, (guid, captured_at, temp_c, temp_source, io)
    each, in one transaction: one commit for a batch rather than one per row."""
    if not rows:
        return
    logger.debug("recording %d vitals row(s)", len(rows))
    with _connection() as conn:
        conn.executemany(
            """
            INSERT INTO drive_vitals (
                drive_guid, captured_at, temp_c, temp_source,
                read_iops, write_iops, read_bytes_per_sec, write_bytes_per_sec, busy_pct
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (guid, captured_at, temp_c, temp_source,
                 io.read_iops, io.write_iops, io.read_bytes_per_sec, io.write_bytes_per_sec, io.busy_pct)
                for guid, captured_at, temp_c, temp_source, io in rows
            ],
        )


def record_raw_snapshot(guid: str, captured_at: str, probe: str, raw_json: str) -> int:
    """Persist a raw probe snapshot and return its row id."""
    logger.debug("recording raw snapshot for drive %s (probe=%s, %d bytes)", guid, probe, len(raw_json))
    with _connection() as conn:
        cursor = conn.execute(
            "INSERT INTO drive_raw_snapshots (drive_guid, captured_at, probe, raw_json) VALUES (?, ?, ?, ?)",
            (guid, captured_at, probe, raw_json),
        )
        return cursor.lastrowid


def get_raw_snapshot(snapshot_id: int) -> sqlite3.Row | None:
    """Return one raw snapshot row by id, or None if it doesn't exist (e.g. pruned)."""
    logger.debug("looking up raw snapshot %s", snapshot_id)
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT * FROM drive_raw_snapshots WHERE id = ?", (snapshot_id,)).fetchone()


def get_latest_raw_snapshot(guid: str) -> sqlite3.Row | None:
    """Return the most recent raw snapshot for a drive, or None if none recorded yet."""
    logger.debug("looking up latest raw snapshot for drive %s", guid)
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT * FROM drive_raw_snapshots WHERE drive_guid = ? ORDER BY captured_at DESC LIMIT 1",
            (guid,),
        ).fetchone()


def record_self_tests(guid: str, captured_at: str, entries: list[dict],
                      power_on_hours: int | None = None) -> list[dict]:
    """Add a full read's self-test log entries (as observed_self_tests gives
    them) to drive_self_tests; ones already there just get last_seen_at moved
    forward. Returns the entries that were new. Safe to replay with older reads (the
    backfill): first_seen_at only moves back, last_seen_at only forward.

    Saturated SCSI entries (all stamped 65535) can't be told apart by their
    hours, so they're matched by place instead (_record_saturated): new ones
    get power_on_hours, the drive's hours at this read."""
    if not entries:
        return []
    with _connection() as conn:
        saturated = [e for e in entries if e.get("hours_saturated")]
        # Read before this read's updates move last_seen_at.
        new = _record_saturated(conn, guid, captured_at, saturated, power_on_hours) if saturated else []
        for e in entries:
            if e.get("hours_saturated"):
                continue
            cur = conn.execute(
                """INSERT INTO drive_self_tests (drive_guid, protocol, type_code, type, result_code, result,
                                                 drive_report, power_on_hours, lba_first_failure,
                                                 first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT DO NOTHING""",
                (guid, e["protocol"], e["type_code"], e["type"], e["result_code"], e["result"],
                 e["drive_report"], e["power_on_hours"], e.get("lba_first_failure"), captured_at, captured_at),
            )
            if cur.rowcount:
                new.append(e)
                continue
            conn.execute(
                """UPDATE drive_self_tests
                      SET first_seen_at = MIN(first_seen_at, ?), last_seen_at = MAX(last_seen_at, ?)
                    WHERE drive_guid = ? AND protocol = ? AND type_code = ? AND power_on_hours = ?
                      AND result_code = ? AND seq = 0""",
                (captured_at, captured_at, guid, e["protocol"], e["type_code"], e["power_on_hours"],
                 e["result_code"]),
            )
        logger.debug("recorded %d self-test log entr(ies) for drive %s, %d new", len(entries), guid, len(new))
        return new


def _record_saturated(conn: sqlite3.Connection, guid: str, captured_at: str, entries: list[dict],
                      power_on_hours: int | None) -> list[dict]:
    """Record a read's saturated SCSI entries (newest first); returns the new ones.

    Once a drive passes 65,535 hours every new entry lands on top of the log
    stamped 65535, so they are the top of the log. Lined up against the
    previous read's (the rows it listed), the smallest shift that makes this
    read's list continue that one is how many tests are new; the rest are the
    rows they line up with. A log of nothing but the same test can't show a
    new one once full: the shift of 0 fits too. Not replayable: an older read
    than the last one recorded is left out.

    A new entry is dated by power_on_hours (hours_source "seen": it ran at
    or before then), or left undated ("unknown") at DriveCheck's first read
    of the drive (its log is older than that) or without the drive's hours."""
    last_read = conn.execute("SELECT MAX(last_seen_at) FROM drive_self_tests WHERE drive_guid = ?",
                             (guid,)).fetchone()[0]
    if last_read is not None and captured_at <= last_read:
        return []
    previous = conn.execute(
        """SELECT type_code, result_code, power_on_hours, seq FROM drive_self_tests
            WHERE drive_guid = ? AND protocol = 'scsi' AND hours_source != 'log' AND last_seen_at = ?
            ORDER BY hours_source = 'unknown', power_on_hours DESC, seq DESC""",
        (guid, last_read),
    ).fetchall()
    current = [(e["type_code"], e["result_code"]) for e in entries]
    before = [(r[0], r[1]) for r in previous]
    shift = next(k for k in range(len(current) + 1) if current[k:] == before[:len(current) - k])
    for type_code, result_code, hours, seq in previous[:len(current) - shift]:
        conn.execute(
            """UPDATE drive_self_tests SET last_seen_at = ?
                WHERE drive_guid = ? AND protocol = 'scsi' AND type_code = ? AND result_code = ?
                  AND power_on_hours = ? AND seq = ?""",
            (captured_at, guid, type_code, result_code, hours, seq),
        )
    # Read before: its log was listed before, or (an empty log) its hours were
    # recorded at an earlier read (drive_signals keeps each signal's newest row).
    read_before = last_read is not None or conn.execute(
        """SELECT 1 FROM drive_signals WHERE drive_guid = ? AND signal = 'power_on_hours' AND captured_at < ?
            LIMIT 1""",
        (guid, captured_at),
    ).fetchone() is not None
    dated = read_before and power_on_hours is not None
    hours = power_on_hours if dated else _SCSI_HOURS_SATURATED
    new = []
    for e in reversed(entries[:shift]):   # oldest first, so a newer one gets the higher seq
        # Counted across types, so (power_on_hours, seq) orders them as the log did.
        seq = conn.execute(
            """SELECT COALESCE(MAX(seq) + 1, 0) FROM drive_self_tests
                WHERE drive_guid = ? AND protocol = 'scsi' AND power_on_hours = ? AND hours_source != 'log'""",
            (guid, hours),
        ).fetchone()[0]
        conn.execute(
            """INSERT INTO drive_self_tests (drive_guid, protocol, type_code, type, result_code, result,
                                             drive_report, power_on_hours, hours_source, seq,
                                             lba_first_failure, first_seen_at, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (guid, e["protocol"], e["type_code"], e["type"], e["result_code"], e["result"], e["drive_report"],
             hours, "seen" if dated else "unknown", seq, e.get("lba_first_failure"), captured_at, captured_at),
        )
        new.append({**e, "power_on_hours": hours})
    new.reverse()
    return new


def get_self_tests(guids: list[str]) -> dict[str, list[dict]]:
    """Each drive's drive_self_tests rows, newest (by power-on hours) first."""
    out: dict[str, list[dict]] = {g: [] for g in guids}
    if not guids:
        return out
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM drive_self_tests WHERE drive_guid IN (SELECT value FROM json_each(?))
                ORDER BY drive_guid, power_on_hours DESC, seq DESC, first_seen_at DESC""",
            (json.dumps(guids),),
        ).fetchall()
    for row in rows:
        out[row["drive_guid"]].append({k: row[k] for k in row.keys() if k != "drive_guid"})
    return out


def iter_raw_snapshot_reports():
    """(drive_guid, captured_at, smartctl output JSON) of every kept raw
    snapshot, oldest first, one at a time (for backfills)."""
    with _connection() as conn:
        cursor = conn.execute(
            """SELECT drive_guid, captured_at, json_extract(raw_json, '$.smartctl')
                 FROM drive_raw_snapshots ORDER BY captured_at""")
        yield from cursor


def get_raw_snapshot_facts(snapshot_ids: list[int]) -> list[tuple[int, str, str | None, str | None]]:
    """(id, captured_at, smart_attributes JSON, self_test_log JSON) of each raw
    snapshot still kept, without loading the rest of the report."""
    if not snapshot_ids:
        return []
    with _connection() as conn:
        return conn.execute(
            """SELECT id, captured_at, json_extract(raw_json, '$.smart_attributes'),
                      json_extract(raw_json, '$.self_test_log')
                 FROM drive_raw_snapshots WHERE id IN (SELECT value FROM json_each(?))""",
            (json.dumps(snapshot_ids),),
        ).fetchall()


def get_raw_snapshots_between(guids: list[str], start_iso: str, end_iso: str) -> list[sqlite3.Row]:
    """(drive_guid, id, captured_at) of each drive's raw snapshots in
    [start_iso, end_iso), plus its last one before start_iso (if any), ordered
    by drive and time."""
    if not guids:
        return []
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            f"""
            SELECT g.drive_guid, s.id, s.captured_at
              FROM (SELECT value AS drive_guid FROM json_each(?)) g
              JOIN drive_raw_snapshots s ON s.id = (
                  SELECT id FROM drive_raw_snapshots
                   WHERE drive_guid = g.drive_guid AND captured_at < ?
                   ORDER BY captured_at DESC LIMIT 1)
            UNION ALL
            SELECT drive_guid, id, captured_at FROM drive_raw_snapshots
             WHERE drive_guid IN ({_in(guids)}) AND captured_at >= ? AND captured_at < ?
             ORDER BY 1, 3
            """,
            (json.dumps(guids), start_iso, *guids, start_iso, end_iso),
        ).fetchall()


# Minute bucket of a stored (UTC) captured_at, in the same form
# ("2026-11-13T07:52:26.437121+00:00" -> "2026-11-13T07:52:00+00:00").
_MINUTE_OF = "substr(captured_at, 1, 16) || ':00+00:00'"


def rollup_vitals(end_iso: str, start_iso: str | None = None) -> int:
    """Roll raw drive_vitals rows up into drive_vitals_rollup, one row per drive
    per minute, for minutes starting at or after start_iso (None: from the
    oldest raw row) and before end_iso. Both bounds should be minute starts, so
    no minute is rolled from part of its samples. Re-rolling a minute replaces
    its row. Returns the number of rollup rows written."""
    logger.debug("rolling up vitals from %s to %s", start_iso or "the start", end_iso)
    with _connection() as conn:
        cursor = conn.execute(
            f"""
            INSERT OR REPLACE INTO drive_vitals_rollup (
                drive_guid, captured_at, temp_n, temp_min, temp_avg, temp_max,
                io_n, read_iops_avg, write_iops_avg, read_bps_avg, write_bps_avg, busy_pct_avg
            )
            SELECT drive_guid, {_MINUTE_OF},
                   count(temp_c), min(temp_c), avg(temp_c), max(temp_c),
                   count(read_bytes_per_sec), avg(read_iops), avg(write_iops),
                   avg(read_bytes_per_sec), avg(write_bytes_per_sec), avg(busy_pct)
              FROM drive_vitals
             WHERE captured_at >= ? AND captured_at < ?
             GROUP BY drive_guid, {_MINUTE_OF}
            """,
            (start_iso or "", end_iso),
        )
        return cursor.rowcount


# 30-minute bucket of a stored (UTC) captured_at, in the same form
# ("2026-11-13T07:52:00+00:00" -> "2026-11-13T07:30:00+00:00").
_HALF_HOUR_OF = "strftime('%Y-%m-%dT%H:%M:%S', unixepoch(captured_at) / 1800 * 1800, 'unixepoch') || '+00:00'"


def _weighted(column: str, n: str) -> str:
    """Mean of per-row averages `column`, weighted by sample counts `n`, over
    rows where it isn't NULL."""
    return f"sum({column} * {n}) / nullif(sum(CASE WHEN {column} IS NULL THEN 0 ELSE {n} END), 0)"


def rollup_vitals_30m(end_iso: str, start_iso: str | None = None) -> int:
    """Roll drive_vitals_rollup minutes in [start_iso, end_iso) up into
    drive_vitals_rollup_30m (None start: from the oldest minute). start_iso
    should be a half-hour start, so each bucket rolled gets all of its minutes
    up to end_iso; a bucket that end_iso cuts short is rolled from the minutes
    it has so far and replaced by the next roll. Returns rows written."""
    logger.debug("rolling up 30-minute vitals from %s to %s", start_iso or "the start", end_iso)
    with _connection() as conn:
        cursor = conn.execute(
            f"""
            INSERT OR REPLACE INTO drive_vitals_rollup_30m (
                drive_guid, captured_at, temp_n, temp_min, temp_avg, temp_max,
                io_n, read_iops_avg, write_iops_avg, read_bps_avg, write_bps_avg, busy_pct_avg
            )
            SELECT drive_guid, {_HALF_HOUR_OF},
                   sum(temp_n), min(temp_min), {_weighted("temp_avg", "temp_n")}, max(temp_max),
                   sum(io_n), {_weighted("read_iops_avg", "io_n")}, {_weighted("write_iops_avg", "io_n")},
                   {_weighted("read_bps_avg", "io_n")}, {_weighted("write_bps_avg", "io_n")},
                   {_weighted("busy_pct_avg", "io_n")}
              FROM drive_vitals_rollup
             WHERE captured_at >= ? AND captured_at < ?
             GROUP BY drive_guid, {_HALF_HOUR_OF}
            """,
            (start_iso or "", end_iso),
        )
        return cursor.rowcount


def get_last_vitals_rollup_at() -> str | None:
    """The start of the newest rolled-up minute across all drives, or None if
    nothing has been rolled up yet."""
    with _connection() as conn:
        return conn.execute("SELECT max(captured_at) FROM drive_vitals_rollup").fetchone()[0]


# ---------------------------------------------------------------------------
# History reads (charts)
# ---------------------------------------------------------------------------

def _in(values: list[str]) -> str:
    return ",".join("?" * len(values))


def get_vitals_buckets(
    guids: list[str], start_iso: str, end_iso: str, bucket_seconds: int,
) -> list[sqlite3.Row]:
    """Rolled-up vitals averaged into fixed-width buckets counted from
    start_iso. One row per drive per bucket that has any rollup row, ordered by
    drive then bucket; `bucket` is the bucket's index. Buckets of 30 minutes or
    more (whole multiples of it, aligned to start_iso) are read from
    drive_vitals_rollup_30m, shorter ones from the per-minute table. Averages
    are weighted by sample counts; min/max are over the whole bucket."""
    if not guids:
        return []
    table = "drive_vitals_rollup_30m" if bucket_seconds >= 1800 else "drive_vitals_rollup"
    logger.debug("looking up vitals buckets for %d drive(s) from %s, %s to %s, %ds",
                 len(guids), table, start_iso, end_iso, bucket_seconds)
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            f"""
            SELECT drive_guid,
                   CAST((unixepoch(captured_at) - unixepoch(?)) / ? AS INTEGER) AS bucket,
                   sum(temp_n) AS temp_n,
                   min(temp_min) AS temp_min,
                   {_weighted("temp_avg", "temp_n")} AS temp_avg,
                   max(temp_max) AS temp_max,
                   sum(io_n) AS io_n,
                   {_weighted("read_bps_avg", "io_n")} AS read_bps,
                   {_weighted("write_bps_avg", "io_n")} AS write_bps,
                   {_weighted("busy_pct_avg", "io_n")} AS busy_pct
              FROM {table}
             WHERE drive_guid IN ({_in(guids)}) AND captured_at >= ? AND captured_at < ?
             GROUP BY drive_guid, bucket
             ORDER BY drive_guid, bucket
            """,
            (start_iso, bucket_seconds, *guids, start_iso, end_iso),
        ).fetchall()


def get_signal_changes(
    guids: list[str], signals: list[str], start_iso: str, end_iso: str,
) -> list[sqlite3.Row]:
    """Each drive's values of the named signals where they change, ordered by
    drive, time and signal: the last value recorded before start_iso (if any),
    then each row in [start_iso, end_iso) whose value differs from the row
    before it. Naming the signals lets every lookup seek the
    (drive_guid, signal, captured_at) index instead of scanning a drive's
    whole history."""
    if not guids or not signals:
        return []
    logger.debug("looking up signal changes for %d drive(s), %s to %s", len(guids), start_iso, end_iso)
    pairs = [(g, name) for g in guids for name in signals]
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            f"""
            WITH pairs(drive_guid, signal) AS (VALUES {",".join(["(?, ?)"] * len(pairs))}),
            before AS (
                SELECT p.drive_guid, p.signal, s.captured_at, s.value
                  FROM pairs p
                  JOIN drive_signals s ON s.id = (
                      SELECT id FROM drive_signals
                       WHERE drive_guid = p.drive_guid AND signal = p.signal AND captured_at < ?
                       ORDER BY captured_at DESC LIMIT 1)
            ),
            seq AS (
                SELECT drive_guid, signal, captured_at, value,
                       LAG(value) OVER w AS prev, LAG(captured_at) OVER w AS prev_at
                  FROM (SELECT drive_guid, signal, captured_at, value FROM before
                        UNION ALL
                        SELECT drive_guid, signal, captured_at, value FROM drive_signals
                         WHERE drive_guid IN ({_in(guids)}) AND signal IN ({_in(signals)})
                           AND captured_at >= ? AND captured_at < ?)
                WINDOW w AS (PARTITION BY drive_guid, signal ORDER BY captured_at)
            )
            SELECT drive_guid, signal, captured_at, value FROM seq
             WHERE prev_at IS NULL OR prev IS NOT value
             ORDER BY drive_guid, captured_at, signal
            """,
            (*(v for pair in pairs for v in pair), start_iso, *guids, *signals, start_iso, end_iso),
        ).fetchall()


def get_first_readings(guids: list[str], signals: list[str], end_iso: str) -> list[sqlite3.Row]:
    """When each drive first reported each named signal (its earliest non-null
    row before end_iso), one row per (drive_guid, signal) that has one. Pruning
    keeps each signal's value current at the cutoff, so a first row is a true
    first reading, not the edge of retention."""
    if not guids or not signals:
        return []
    logger.debug("looking up first readings for %d drive(s)", len(guids))
    pairs = [(g, name) for g in guids for name in signals]
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            f"""
            WITH pairs(drive_guid, signal) AS (VALUES {",".join(["(?, ?)"] * len(pairs))})
            SELECT * FROM (
                SELECT p.drive_guid, p.signal, (
                    SELECT captured_at FROM drive_signals
                     WHERE drive_guid = p.drive_guid AND signal = p.signal
                       AND value IS NOT NULL AND captured_at < ?
                     ORDER BY captured_at LIMIT 1) AS captured_at
                  FROM pairs p)
             WHERE captured_at IS NOT NULL
            """,
            (*(v for pair in pairs for v in pair), end_iso),
        ).fetchall()


def get_signal_buckets(
    guids: list[str], signals: list[str], start_iso: str, end_iso: str, bucket_seconds: int,
) -> list[sqlite3.Row]:
    """The named signals per drive per fixed-width bucket (counted from
    start_iso) that has any change: the highest value (`max_value`) and the
    last one (`last_value`, which holds after the bucket). For signals too
    frequent to read every change of. Each drive's last value from before
    start_iso (if any) comes first, with `bucket` NULL and both values equal.
    Ordered by drive, signal, bucket."""
    if not guids or not signals:
        return []
    pairs = [(g, name) for g in guids for name in signals]
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            f"""
            WITH pairs(drive_guid, signal) AS (VALUES {",".join(["(?, ?)"] * len(pairs))}),
            buckets AS (
                SELECT drive_guid, signal,
                       CAST((unixepoch(captured_at) - unixepoch(?)) / ? AS INTEGER) AS bucket,
                       max(value) AS max_value, max(captured_at) AS last_at
                  FROM drive_signals
                 WHERE drive_guid IN ({_in(guids)}) AND signal IN ({_in(signals)})
                   AND captured_at >= ? AND captured_at < ?
                 GROUP BY drive_guid, signal, bucket
            )
            SELECT p.drive_guid, p.signal, NULL AS bucket, s.value AS max_value, s.value AS last_value
              FROM pairs p
              JOIN drive_signals s ON s.id = (
                  SELECT id FROM drive_signals
                   WHERE drive_guid = p.drive_guid AND signal = p.signal AND captured_at < ?
                   ORDER BY captured_at DESC LIMIT 1)
            UNION ALL
            SELECT b.drive_guid, b.signal, b.bucket, b.max_value,
                   (SELECT value FROM drive_signals
                     WHERE drive_guid = b.drive_guid AND signal = b.signal AND captured_at = b.last_at
                     LIMIT 1) AS last_value
              FROM buckets b
             ORDER BY 1, 2, 3 NULLS FIRST
            """,
            (*(v for pair in pairs for v in pair), start_iso, bucket_seconds,
             *guids, *signals, start_iso, end_iso, start_iso),
        ).fetchall()


def get_latest_tasks() -> list[sqlite3.Row]:
    """Each drive's most recently finished task: its last finished job, or,
    when that job is a batch step, every step of its batch. Rows in no
    particular order; a drive with no finished job has none."""
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            """
            WITH latest AS (
                SELECT id, batch_id FROM (
                    SELECT id, batch_id, ROW_NUMBER() OVER (
                        PARTITION BY drive_guid ORDER BY finished_at DESC, created_at DESC) AS n
                      FROM jobs WHERE finished_at IS NOT NULL)
                 WHERE n = 1)
            SELECT * FROM jobs
             WHERE id IN (SELECT id FROM latest)
                OR batch_id IN (SELECT batch_id FROM latest WHERE batch_id IS NOT NULL)
            """
        ).fetchall()


def get_jobs_between(guids: list[str], start_iso: str, end_iso: str) -> list[sqlite3.Row]:
    """Jobs on these drives that ran at any point in [start_iso, end_iso):
    started before end_iso and finished at or after start_iso, or not finished.
    Never-started (queued) jobs are left out. Ordered by start time."""
    if not guids:
        return []
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            f"""
            SELECT * FROM jobs
             WHERE drive_guid IN ({_in(guids)}) AND started_at IS NOT NULL AND started_at < ?
               AND (finished_at IS NULL OR finished_at >= ?)
             ORDER BY started_at
            """,
            (*guids, end_iso, start_iso),
        ).fetchall()


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------

_HISTORY_TABLES = (
    "drive_signals", "drive_heartbeats", "drive_vitals_rollup", "drive_vitals_rollup_30m", "drive_raw_snapshots",
)

# Each drive's newest drive_signals row per signal from before a cutoff: it holds
# the value still current at the cutoff (drive_signals stores changes only), so
# pruning keeps it.
_SIGNAL_VALUES_AT_CUTOFF = """
    SELECT id FROM (
        SELECT id, ROW_NUMBER() OVER (
                   PARTITION BY drive_guid, signal ORDER BY captured_at DESC, id DESC) AS rn
          FROM drive_signals WHERE captured_at < ?)
     WHERE rn = 1
"""


# Raw snapshots a job's SMART summary points at (see Job.smart_before/smart_after).
_JOB_SNAPSHOT_IDS = """
    SELECT json_extract(smart_before_json, '$.snapshot_id') FROM jobs
     WHERE json_extract(smart_before_json, '$.snapshot_id') IS NOT NULL
    UNION
    SELECT json_extract(smart_after_json, '$.snapshot_id') FROM jobs
     WHERE json_extract(smart_after_json, '$.snapshot_id') IS NOT NULL
"""


def prune_history(
    cutoff_iso: str,
    keep_job_snapshots: bool = True,
    raw_vitals_cutoff_iso: str | None = None,
) -> None:
    """Delete time-series rows captured before cutoff_iso (ISO 8601 string).

    Raw drive_vitals rows have their own cutoff, raw_vitals_cutoff_iso (the
    later of the two wins; None means cutoff_iso) — charts read the per-minute
    drive_vitals_rollup, which follows cutoff_iso.

    With keep_job_snapshots, raw snapshots referenced by a job are kept past
    the cutoff, so a job's full before/after SMART reports don't expire.
    drive_signals keeps each drive's newest row per signal from before the
    cutoff, since it holds the value still current then.
    """
    raw_cutoff = max(cutoff_iso, raw_vitals_cutoff_iso or cutoff_iso)
    logger.info(
        "pruning history older than %s from %s, and raw vitals older than %s%s",
        cutoff_iso, ", ".join(_HISTORY_TABLES), raw_cutoff,
        " (keeping snapshots referenced by jobs)" if keep_job_snapshots else "",
    )
    with _connection() as conn:
        for table, cutoff in [*((t, cutoff_iso) for t in _HISTORY_TABLES), ("drive_vitals", raw_cutoff)]:
            sql, args = f"DELETE FROM {table} WHERE captured_at < ?", [cutoff]
            if table == "drive_raw_snapshots" and keep_job_snapshots:
                sql += f" AND id NOT IN ({_JOB_SNAPSHOT_IDS})"
            if table == "drive_signals":
                sql += f" AND id NOT IN ({_SIGNAL_VALUES_AT_CUTOFF})"
                args.append(cutoff)
            deleted = conn.execute(sql, args).rowcount
            logger.debug("pruned %d row(s) from %s", deleted, table)
        # Notifications follow the history window too, except a key's newest
        # row while it's still open: that condition is still current.
        deleted = conn.execute(
            "DELETE FROM notifications WHERE created_at < ?"
            " AND NOT (key IS NOT NULL AND resolved_at IS NULL AND resolves = 0)",
            (cutoff_iso,),
        ).rowcount
        conn.execute("DELETE FROM notification_deliveries"
                     " WHERE notification_id NOT IN (SELECT id FROM notifications)")
        logger.debug("pruned %d row(s) from notifications", deleted)


def get_last_pruned_at() -> str | None:
    """Return the ISO timestamp of the last history prune, or None if never pruned."""
    logger.debug("looking up last history prune timestamp")
    with _connection() as conn:
        row = conn.execute("SELECT last_pruned_at FROM collector_state").fetchone()
        return row[0] if row else None


def set_last_pruned_at(captured_at_iso: str) -> None:
    """Persist the timestamp of the most recent history prune."""
    logger.debug("setting last history prune timestamp: %s", captured_at_iso)
    with _connection() as conn:
        conn.execute("DELETE FROM collector_state")
        conn.execute("INSERT INTO collector_state (last_pruned_at) VALUES (?)", (captured_at_iso,))


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

def record_job(job: Job, reattach_data: dict | None = None) -> None:
    """Persist a job row (any status) for History tab use and restart recovery.

    Called at creation (QUEUED), at RUNNING-transition, again once reattach data
    becomes available (after the external resource is acquired), and finally when
    the job reaches a terminal state.
    """
    logger.debug("recording job %s: %s (%s)", job.id[:8], job.operation, job.status.value)
    with _connection(durable=True) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO jobs (
                id, drive_guid, operation, category, params_json, status,
                result_json, error, created_at, started_at, finished_at,
                reattach_json, smart_before_json, smart_after_json, queue_position,
                summary_log, batch_id, batch_step, step_check_json, storage_ack_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.id, job.drive_guid, job.operation, job.category,
                json.dumps(job.params), job.status.value,
                json.dumps(job.result) if job.result is not None else None,
                job.error,
                clock.iso(job.created_at),
                clock.iso(job.started_at) if job.started_at else None,
                clock.iso(job.finished_at) if job.finished_at else None,
                json.dumps(reattach_data) if reattach_data is not None else None,
                json.dumps(job.smart_before) if job.smart_before is not None else None,
                json.dumps(job.smart_after) if job.smart_after is not None else None,
                job.queue_position,
                job.summary_log,
                job.batch_id,
                job.batch_step,
                json.dumps(job.step_check) if job.step_check is not None else None,
                json.dumps(job.storage_ack) if job.storage_ack is not None else None,
            ),
        )


def record_batch(batch: Batch) -> None:
    """Persist a batch row. Written once, when the recipe is started."""
    logger.debug("recording batch %s: %s", batch.id[:8], batch.recipe)
    with _connection(durable=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO batches (id, drive_guid, recipe, params_json, stop_on_failure, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (batch.id, batch.drive_guid, batch.recipe, json.dumps(batch.params), int(batch.stop_on_failure),
             clock.iso(batch.created_at)),
        )


def get_batches(batch_ids: list[str]) -> dict[str, Batch]:
    """The batches with these ids, by id; unknown ids are left out."""
    if not batch_ids:
        return {}
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(f"SELECT * FROM batches WHERE id IN ({_in(batch_ids)})", batch_ids).fetchall()
    return {
        row["id"]: Batch(
            id=row["id"],
            drive_guid=row["drive_guid"],
            recipe=row["recipe"],
            params=json.loads(row["params_json"]),
            stop_on_failure=bool(row["stop_on_failure"]),
            created_at=clock.parse(row["created_at"]),
        )
        for row in rows
    }


def get_batch_jobs(batch_id: str) -> list[sqlite3.Row]:
    """Every step of a batch (jobs rows), in step order."""
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT * FROM jobs WHERE batch_id = ? ORDER BY batch_step", (batch_id,)
        ).fetchall()


def get_batch_step_snapshots(batch_ids: list[str]) -> dict[str, list[tuple[int, dict | None, dict | None]]]:
    """Each batch's steps as (step, smart_before, smart_after) in step order,
    by batch id; a step without a snapshot (not run yet, skipped, capture
    failed) has None there. Unknown ids are left out."""
    if not batch_ids:
        return {}
    with _connection() as conn:
        rows = conn.execute(
            f"SELECT batch_id, batch_step, smart_before_json, smart_after_json FROM jobs "
            f"WHERE batch_id IN ({_in(batch_ids)}) ORDER BY batch_id, batch_step",
            batch_ids,
        ).fetchall()
    steps: dict[str, list] = {}
    for batch_id, step, before, after in rows:
        steps.setdefault(batch_id, []).append(
            (step, json.loads(before) if before else None, json.loads(after) if after else None))
    return steps


def set_queue_positions(positions: dict[str, int | None]) -> None:
    """Update queued jobs' run order without rewriting the rest of their rows."""
    if not positions:
        return
    with _connection(durable=True) as conn:
        conn.executemany(
            "UPDATE jobs SET queue_position = ? WHERE id = ?",
            [(pos, job_id) for job_id, pos in positions.items()],
        )


def get_active_jobs() -> list[sqlite3.Row]:
    """Return all jobs with non-terminal status (queued or running) from the previous run,
    queued ones in their saved run order (rows from before queue_position existed
    fall back to creation order)."""
    from jobs.job_models import JobStatus  # local import to avoid circular dependency at module load
    logger.debug("loading active jobs for restart recovery")
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT * FROM jobs WHERE status IN (?, ?)"
            " ORDER BY queue_position IS NULL, queue_position, created_at",
            (JobStatus.QUEUED.value, JobStatus.RUNNING.value),
        ).fetchall()


def get_job_history(
    guids: str | list[str] | None = None,
    limit: int = 50,
    *,
    since: str | None = None,
    statuses: list[str] | None = None,
    operations: list[str] | None = None,
    exclude_categories: list[str] | None = None,
) -> list[sqlite3.Row]:
    """Return jobs, most recently finished (or, if unfinished, created) first.

    guids: one drive, several, or None for every drive. since: an ISO timestamp;
    only jobs that finished at or after it. The rest filter on the column they
    name; None means no filter.
    """
    if isinstance(guids, str):
        guids = [guids]
    where, args = [], []
    def any_of(column: str, values: list[str] | None) -> None:
        if values is not None:
            where.append(f"{column} IN ({','.join('?' * len(values))})" if values else "0")
            args.extend(values)
    any_of("drive_guid", guids)
    any_of("status", statuses)
    any_of("operation", operations)
    if exclude_categories:
        where.append(f"category NOT IN ({','.join('?' * len(exclude_categories))})")
        args.extend(exclude_categories)
    if since is not None:
        where.append("finished_at >= ?")
        args.append(since)
    sql = "SELECT * FROM jobs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY COALESCE(finished_at, created_at) DESC LIMIT ?"
    logger.debug("looking up job history: %s %r (limit=%d)", sql, args, limit)
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, (*args, limit)).fetchall()


def get_jobs_without_summary_log() -> list[sqlite3.Row]:
    """Finished jobs (any terminal status) with no stored summary log."""
    from jobs.job_models import JobStatus  # local import to avoid circular dependency at module load
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT id, drive_guid, operation, params_json FROM jobs"
            " WHERE summary_log IS NULL AND status NOT IN (?, ?) ORDER BY created_at",
            (JobStatus.QUEUED.value, JobStatus.RUNNING.value),
        ).fetchall()


def set_job_summary_log_if_missing(job_id: str, summary_log: str) -> bool:
    """Store a summary for a job that has none; False if it already had one."""
    with _connection(durable=True) as conn:
        return conn.execute(
            "UPDATE jobs SET summary_log = ? WHERE id = ? AND summary_log IS NULL", (summary_log, job_id)
        ).rowcount == 1


def get_job_summary_log(job_id: str) -> str | None:
    """A job's stored summary log, or None if it has none (or no such job)."""
    with _connection() as conn:
        row = conn.execute("SELECT summary_log FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return row[0] if row else None


def get_job_smart(job_id: str) -> tuple[dict | None, dict | None, str] | None:
    """Return a job's (smart_before, smart_after) summaries and its drive's
    guid, or None if no such job. Each summary's snapshot_id points at the
    full report in drive_raw_snapshots."""
    logger.debug("looking up SMART snapshots for job %s", job_id[:8])
    with _connection() as conn:
        row = conn.execute(
            "SELECT smart_before_json, smart_after_json, drive_guid FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
    if row is None:
        return None
    before, after, guid = row
    return (json.loads(before) if before else None, json.loads(after) if after else None, guid)


# ---------------------------------------------------------------------------
# Notifications (see notifications/)
# ---------------------------------------------------------------------------

def record_notification(event, created_at: str, channel_ids: list[str],
                        skipped: dict[str, str] | None = None) -> int:
    """Store an event as a notification row, with a pending delivery for each
    channel in channel_ids and a "skipped" one (with why) for each in skipped,
    and close the earlier rows of its key. Returns its id."""
    with _connection(durable=True) as conn:
        notification_id = conn.execute(
            "INSERT INTO notifications (created_at, kind, severity, drive_guid, key, title, body,"
            " facts_json, resolves) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (created_at, event.kind, event.severity.label, event.drive_guid, event.key,
             event.title, event.body, json.dumps(event.facts), int(event.resolves)),
        ).lastrowid
        if event.key is not None:
            conn.execute(
                "UPDATE notifications SET resolved_at = ?"
                " WHERE key = ? AND id < ? AND resolved_at IS NULL",
                (created_at, event.key, notification_id),
            )
        conn.executemany(
            "INSERT INTO notification_deliveries (notification_id, channel_id, status, attempts, updated_at)"
            " VALUES (?, ?, 'pending', 0, ?)",
            [(notification_id, c, created_at) for c in channel_ids],
        )
        conn.executemany(
            "INSERT INTO notification_deliveries (notification_id, channel_id, status, attempts, error, updated_at)"
            " VALUES (?, ?, 'skipped', 0, ?, ?)",
            [(notification_id, c, why, created_at) for c, why in (skipped or {}).items()],
        )
    return notification_id


def get_notifications(
    limit: int = 50,
    before_id: int | None = None,
    drive_guid: str | None = None,
    severities: list[str] | None = None,
    ids: list[int] | None = None,
) -> list[sqlite3.Row]:
    """Notification rows, newest first."""
    where, args = [], []
    if before_id is not None:
        where.append("id < ?")
        args.append(before_id)
    if drive_guid is not None:
        where.append("drive_guid = ?")
        args.append(drive_guid)
    if severities is not None:
        where.append(f"severity IN ({_in(severities)})")
        args.extend(severities)
    if ids is not None:
        where.append(f"id IN ({_in(ids)})")
        args.extend(ids)
    sql = "SELECT * FROM notifications"
    if where:
        sql += " WHERE " + " AND ".join(where)
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql + " ORDER BY id DESC LIMIT ?", [*args, limit]).fetchall()


def get_notification_deliveries(notification_ids: list[int]) -> dict[int, list[sqlite3.Row]]:
    """Each notification's delivery rows, by notification id."""
    out: dict[int, list[sqlite3.Row]] = {i: [] for i in notification_ids}
    if not notification_ids:
        return out
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute(
            f"SELECT * FROM notification_deliveries WHERE notification_id IN ({_in(notification_ids)})"
            " ORDER BY channel_id",
            notification_ids,
        ):
            out[row["notification_id"]].append(row)
    return out


def get_pending_deliveries() -> list[tuple[int, str, int]]:
    """(notification_id, channel_id, attempts) of every delivery still to be made."""
    with _connection() as conn:
        return conn.execute(
            "SELECT notification_id, channel_id, attempts FROM notification_deliveries"
            " WHERE status = 'pending' ORDER BY notification_id"
        ).fetchall()


def update_delivery(notification_id: int, channel_id: str, status: str, attempts: int,
                    error: str | None, updated_at: str) -> None:
    """Record a delivery attempt's outcome."""
    with _connection(durable=True) as conn:
        conn.execute(
            "UPDATE notification_deliveries SET status = ?, attempts = ?, error = ?, updated_at = ?"
            " WHERE notification_id = ? AND channel_id = ?",
            (status, attempts, error, updated_at, notification_id, channel_id),
        )


def count_unacked_notifications() -> dict[str, int]:
    """Unread notifications per severity."""
    with _connection() as conn:
        return dict(conn.execute(
            "SELECT severity, COUNT(*) FROM notifications WHERE acked_at IS NULL GROUP BY severity"
        ).fetchall())


def ack_notifications(acked_at: str, ids: list[int] | None = None) -> int:
    """Mark notifications read: those in ids, or every unread one. Returns how many changed."""
    sql, args = "UPDATE notifications SET acked_at = ? WHERE acked_at IS NULL", [acked_at]
    if ids is not None:
        if not ids:
            return 0
        sql += f" AND id IN ({_in(ids)})"
        args.extend(ids)
    with _connection(durable=True) as conn:
        return conn.execute(sql, args).rowcount


def get_notify_state(key: str) -> str | None:
    """A watched condition's last value as stored JSON, or None if never seen."""
    with _connection() as conn:
        row = conn.execute("SELECT value_json FROM notify_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_notify_state(key: str, value_json: str, updated_at: str) -> None:
    """Store a watched condition's latest value."""
    with _connection(durable=True) as conn:
        conn.execute(
            "INSERT INTO notify_state (key, value_json, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
            (key, value_json, updated_at),
        )


def get_notify_states_with_prefix(prefix: str) -> list[tuple[str, str]]:
    """(key, value_json) of every watched condition whose key starts with prefix."""
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    with _connection() as conn:
        return conn.execute(
            "SELECT key, value_json FROM notify_state WHERE key LIKE ? ESCAPE '\\' ORDER BY key",
            (escaped + "%",),
        ).fetchall()


def get_last_deliveries() -> dict[str, sqlite3.Row]:
    """Each channel's most recently updated delivery row, by channel id.
    Skipped repeats don't count: they say nothing about the channel working."""
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT d.* FROM notification_deliveries d"
            " JOIN (SELECT channel_id, MAX(updated_at) AS latest FROM notification_deliveries"
            "       WHERE status != 'skipped' GROUP BY channel_id) m"
            "   ON d.channel_id = m.channel_id AND d.updated_at = m.latest"
            " WHERE d.status != 'skipped'"
        ).fetchall()
    return {r["channel_id"]: r for r in rows}


def get_drive_alert_ids() -> list[int]:
    """Ids of the warnings and criticals a drive card should show: conditions
    still open (read or not), and unread one-offs (a task failed). A keyed
    one whose condition has since cleared isn't shown. Newest first."""
    with _connection() as conn:
        return [r[0] for r in conn.execute(
            "SELECT id FROM notifications"
            " WHERE drive_guid IS NOT NULL AND severity IN ('warning', 'critical')"
            "   AND ((key IS NULL AND acked_at IS NULL)"
            "        OR (key IS NOT NULL AND resolved_at IS NULL AND resolves = 0))"
            " ORDER BY id DESC LIMIT 500"
        )]


def get_sent_for_key(channel_id: str, key: str, since_iso: str) -> list[tuple[str, str]]:
    """(severity, sent at) of notifications with this key sent to the channel
    since since_iso, newest first (the repeat limit)."""
    with _connection() as conn:
        return conn.execute(
            "SELECT n.severity, d.updated_at FROM notification_deliveries d"
            " JOIN notifications n ON n.id = d.notification_id"
            " WHERE d.channel_id = ? AND n.key = ? AND d.status = 'sent' AND d.updated_at >= ?"
            " ORDER BY d.updated_at DESC",
            (channel_id, key, since_iso),
        ).fetchall()


def get_open_criticals() -> list[int]:
    """Ids of critical notifications whose condition is still open."""
    with _connection() as conn:
        return [r[0] for r in conn.execute(
            "SELECT id FROM notifications WHERE severity = 'critical' AND key IS NOT NULL"
            " AND resolved_at IS NULL AND resolves = 0 ORDER BY id"
        )]

"""db._connection: readings commit unsynced, important state synced, and the
WAL stays put between writes (the keeper connection)."""

from database import db


def _synchronous(durable):
    with db._connection(durable=durable) as conn:
        return conn.execute("PRAGMA synchronous").fetchone()[0]


def test_readings_commit_unsynced_and_important_writes_synced():
    db.init()
    assert _synchronous(False) == 1   # NORMAL
    assert _synchronous(True) == 2    # FULL


def test_the_wal_is_kept_between_writes(isolated_data_dir):
    db.init()
    db.set_notify_state("k", '"v"', "2026-12-09T00:00:00Z")
    # Without a connection held open, closing the last one deletes the WAL.
    assert (isolated_data_dir / "drivecheck.db-wal").exists()

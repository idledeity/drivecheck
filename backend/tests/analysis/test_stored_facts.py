import json
from datetime import UTC, datetime

import pytest

from analysis.health import score_health
from analysis.stored_facts import many_signal_histories, signal_history, snapshot_extras
from drives.drive_models import DCSignals
from database import db


@pytest.fixture(autouse=True)
def _init_db(isolated_data_dir):
    db.init()


def _record(at, **report):
    return db.record_raw_snapshot("g1", at, "smartctl_telemetry", json.dumps({"smartctl": {"big": 1}, **report}))


def test_a_snapshots_attribute_facts_and_self_test_log():
    rows = [{"key": "ata_5", "value": "0"}]
    sid = _record("2026-01-01T00:00:00", smart_attributes=rows, self_test_log=[{"key": "t0"}])
    assert snapshot_extras(sid, "2026-01-01T00:00:00") == {"smart_attributes": rows, "self_test_log": [{"key": "t0"}]}


def test_a_snapshot_stored_without_them_has_empty_lists():
    sid = _record("2026-01-01T00:00:00")
    assert snapshot_extras(sid, "2026-01-01T00:00:00") == {"smart_attributes": [], "self_test_log": []}


def test_a_missing_or_different_snapshot_is_none():
    sid = _record("2026-01-01T00:00:00")
    assert snapshot_extras(None, None) is None
    assert snapshot_extras(sid + 1, "2026-01-01T00:00:00") is None
    assert snapshot_extras(sid, "2026-01-02T00:00:00") is None    # the id now names a newer read


def _at(day):
    return datetime(2026, 1, day, tzinfo=UTC)


def _reallocated(day, value):
    db.record_signals("g1", _at(day).isoformat(), {"reallocated": value})


def test_signal_history_starts_with_the_value_current_a_window_before():
    _reallocated(1, 3)
    _reallocated(20, 5)
    _reallocated(25, 6)

    [first, *rest] = signal_history(["g1", "g2"], _at(26))["g1"]["reallocated"]

    assert first == (_at(1), 3) and rest == [(_at(20), 5), (_at(25), 6)]
    assert signal_history(["g1", "g2"], _at(26))["g2"] == {}


def test_reads_sharing_one_drives_history_are_each_scored_as_of_their_own_time():
    _reallocated(1, 3)
    _reallocated(20, 5)
    history = many_signal_histories([("g1", _at(10)), ("g1", _at(21))])["g1"]

    def growing(day, value):
        health = score_health(DCSignals(smart_passed=True, reallocated=value), at=_at(day), history=history)
        return [f["value"] for f in health.factors if f["key"] == "reallocations_growing"]

    assert growing(10, 3) == []    # a first reading is not growth
    assert growing(21, 5) == ["+2 in 30 days (3 → 5)"]

import pytest

from database import db
from notifications import Event, Severity
from notifications import history


@pytest.fixture(autouse=True)
def _init_db(isolated_data_dir):
    db.init()


def _store(created_at="2026-11-29T10:00:00+00:00", channels=(), **kw):
    event = Event(**{"kind": "health", "severity": Severity.WARNING, "title": "t", **kw})
    return db.record_notification(event, created_at, list(channels))


def test_list_is_newest_first_and_pages_by_id():
    ids = [_store() for _ in range(5)]
    assert [n.id for n in history.list_notifications(limit=2)] == ids[:-3:-1]
    assert [n.id for n in history.list_notifications(limit=10, before_id=ids[2])] == ids[1::-1]


def test_list_filters_by_drive_and_min_severity():
    a = _store(drive_guid="g1", severity=Severity.CRITICAL)
    _store(drive_guid="g1", severity=Severity.NOTICE)
    _store(drive_guid="g2", severity=Severity.CRITICAL)
    assert [n.id for n in history.list_notifications(drive_guid="g1", min_severity=Severity.WARNING)] == [a]


def test_ack_and_unacked_counts():
    a = _store(severity=Severity.CRITICAL)
    _store(severity=Severity.CRITICAL)
    _store(severity=Severity.INFO)
    assert db.count_unacked_notifications() == {"critical": 2, "info": 1}
    assert db.ack_notifications("2026-11-29T11:00:00+00:00", [a]) == 1
    assert db.ack_notifications("2026-11-29T11:00:00+00:00", [a]) == 0
    assert db.count_unacked_notifications() == {"critical": 1, "info": 1}
    assert db.ack_notifications("2026-11-29T11:00:00+00:00") == 2
    assert db.count_unacked_notifications() == {}
    assert db.ack_notifications("2026-11-29T11:00:00+00:00", []) == 0


def test_to_dict_shape():
    nid = _store(drive_guid="g1", key="pending:g1", facts={"pending": 8}, channels=["phone"])
    d = history.to_dict(history.get(nid))
    assert d["severity"] == "warning" and d["open"] is True and d["facts"] == {"pending": 8}
    assert d["deliveries"][0]["channel_id"] == "phone" and d["deliveries"][0]["status"] == "pending"


def test_prune_keeps_open_conditions_and_drops_old_deliveries():
    old, new = "2026-08-01T00:00:00+00:00", "2026-11-29T00:00:00+00:00"
    still_open = _store(created_at=old, key="health_band:g1", channels=["phone"])
    closed = _store(created_at=old, key="health_band:g2", channels=["phone"])
    _store(created_at=old, key="health_band:g2", resolves=True)  # closes `closed`
    one_off = _store(created_at=old, kind="task", channels=["phone"])
    recent = _store(created_at=new)
    db.prune_history("2026-09-01T00:00:00+00:00")
    left = {n.id for n in history.list_notifications(limit=100)}
    assert still_open in left and recent in left
    assert closed not in left and one_off not in left
    assert all(not v for v in db.get_notification_deliveries([closed, one_off]).values())
    assert db.get_pending_deliveries() == [(still_open, "phone", 0)]


def test_drive_alerts_are_unread_or_open_warnings_and_criticals():
    unread_task = _store(kind="task", drive_guid="g1")
    read_task = _store(kind="task", drive_guid="g1")
    open_read = _store(drive_guid="g1", key="health_band:g1", severity=Severity.CRITICAL)
    _store(drive_guid="g2", key="pending:g2")
    _store(drive_guid="g2", key="pending:g2", severity=Severity.INFO, resolves=True)   # cleared
    _store(drive_guid="g2", severity=Severity.NOTICE)                                   # too quiet
    _store(severity=Severity.CRITICAL)                                                  # no drive
    db.ack_notifications("2026-11-29T11:00:00+00:00", [read_task, open_read])
    alerts = history.drive_alerts()
    assert {g: [n.id for n in ns] for g, ns in alerts.items()} == {"g1": [open_read, unread_task]}

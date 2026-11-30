"""
history.py — reading stored notifications back, for the API and the dispatcher.
"""
import json

from database import db
from notifications.model import Delivery, Notification, Severity


def _notification(row, deliveries) -> Notification:
    return Notification(
        id=row["id"],
        created_at=row["created_at"],
        kind=row["kind"],
        severity=Severity.parse(row["severity"]),
        title=row["title"],
        body=row["body"],
        drive_guid=row["drive_guid"],
        key=row["key"],
        facts=json.loads(row["facts_json"]),
        resolves=bool(row["resolves"]),
        resolved_at=row["resolved_at"],
        acked_at=row["acked_at"],
        deliveries=tuple(
            Delivery(d["channel_id"], d["status"], d["attempts"], d["error"], d["updated_at"])
            for d in deliveries
        ),
    )


def list_notifications(limit: int = 50, before_id: int | None = None, drive_guid: str | None = None,
                       min_severity: Severity | None = None) -> list[Notification]:
    """Newest first, with their deliveries."""
    rows = db.get_notifications(
        limit=limit, before_id=before_id, drive_guid=drive_guid,
        severities=min_severity.and_above() if min_severity is not None else None,
    )
    deliveries = db.get_notification_deliveries([r["id"] for r in rows])
    return [_notification(r, deliveries[r["id"]]) for r in rows]


def drive_alerts() -> dict[str, list[Notification]]:
    """Per drive, newest first: its open warning / critical conditions and
    unread warning / critical one-offs (see db.get_drive_alert_ids)."""
    ids = db.get_drive_alert_ids()
    if not ids:
        return {}
    rows = db.get_notifications(limit=len(ids), ids=ids)
    deliveries = db.get_notification_deliveries(ids)
    out: dict[str, list[Notification]] = {}
    for r in rows:
        out.setdefault(r["drive_guid"], []).append(_notification(r, deliveries[r["id"]]))
    return out


def get(notification_id: int) -> Notification | None:
    rows = db.get_notifications(limit=1, ids=[notification_id])
    if not rows:
        return None
    return _notification(rows[0], db.get_notification_deliveries([notification_id])[notification_id])


def to_dict(n: Notification) -> dict:
    return {
        "id": n.id,
        "created_at": n.created_at,
        "kind": n.kind,
        "severity": n.severity.label,
        "title": n.title,
        "body": n.body,
        "drive_guid": n.drive_guid,
        "key": n.key,
        "facts": n.facts,
        "resolves": n.resolves,
        "resolved_at": n.resolved_at,
        "open": n.open,
        "acked_at": n.acked_at,
        "deliveries": [
            {"channel_id": d.channel_id, "status": d.status, "attempts": d.attempts,
             "error": d.error, "updated_at": d.updated_at}
            for d in n.deliveries
        ],
    }

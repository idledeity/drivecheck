"""
format.py — a notification as text, the same way on every channel.
"""
from notifications.model import Notification, Severity
from settings import cfg
from system_utils import clock

cfg.register("notifications.public_url",
    default="", type="str", label="DriveCheck address",
    section="Notifications", description="The address you open DriveCheck at, for a link in each message.",
    tooltip="For example https://nas.local:4343. Leave empty for no link.",
    restart_required=False,
)


def subject(n: Notification) -> str:
    """One line, e.g. for an email subject: severity first, so it sorts and filters."""
    return f"[DriveCheck] {n.severity.label.upper()}: {n.title}"


def link() -> str | None:
    url = (cfg.get("notifications.public_url") or "").strip()
    return url or None


def text(n: Notification) -> str:
    """The body as plain text: what happened, when, and where to look."""
    when = clock.parse(n.created_at).strftime("%Y-%m-%d %H:%M UTC")
    parts = [n.body.strip(), f"When: {when}"] if n.body.strip() else [f"When: {when}"]
    if (url := link()) is not None:
        parts.append(f"Open DriveCheck: {url}")
    return "\n".join(parts)


def sample() -> Notification:
    """What "Send test" sends: never stored, ignores channel filters."""
    return Notification(
        id=0, created_at=clock.now_iso(), kind="system", severity=Severity.INFO,
        title="Test notification",
        body="If you can read this, this channel works. Real notifications look like this one.",
        drive_guid=None, key=None, facts={"test": True}, resolves=False, resolved_at=None, acked_at=None,
    )

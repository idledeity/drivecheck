"""
format.py — a notification as text, the same way on every channel.
"""
from notifications import history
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


_PLURAL = {Severity.INFO: "info", Severity.NOTICE: "notices", Severity.WARNING: "warnings", Severity.CRITICAL: "critical"}


def group(items: list[Notification]) -> Notification:
    """Several notifications as one message: worst severity first in the
    title, then one line each (worst first, then oldest first) with the
    first line of its body. Its facts carry every one, for scripts and JSON."""
    ordered = sorted(items, key=lambda n: (-n.severity, n.id))
    worst = ordered[0].severity
    counts = {}
    for n in ordered:
        counts[n.severity] = counts.get(n.severity, 0) + 1
    tally = ", ".join(f"{c} {_PLURAL[s] if c > 1 else s.label}" for s, c in sorted(counts.items(), reverse=True))
    lines = []
    for n in ordered:
        lines.append(f"[{n.severity.label.upper()}] {n.title}")
        first = n.body.strip().splitlines()[0] if n.body.strip() else ""
        if first and not first.startswith("Drive:"):
            lines.append(f"    {first}")
    return Notification(
        id=ordered[0].id, created_at=max(n.created_at for n in items), kind="group", severity=worst,
        title=f"{len(items)} notifications ({tally})", body="\n".join(lines),
        drive_guid=None, key=None,
        facts={"notifications": [history.to_dict(n) for n in ordered]},
        resolves=False, resolved_at=None, acked_at=None,
    )


def sample() -> Notification:
    """What "Send test" sends: never stored, ignores channel filters."""
    return Notification(
        id=0, created_at=clock.now_iso(), kind="system", severity=Severity.INFO,
        title="Test notification",
        body="If you can read this, this channel works. Real notifications look like this one.",
        drive_guid=None, key=None, facts={"test": True}, resolves=False, resolved_at=None, acked_at=None,
    )

"""
dispatcher.py — storing events and delivering them, off the caller's thread.

emit() stores the event (the notification log is the record, whatever the
channels do) with a delivery row for each channel that takes it, and returns
at once. One worker thread makes the deliveries, so a slow mail server never
holds up the collector or a job.

Quieter delivery, per channel:
  repeats   a keyed event the channel was already sent, for the same key at
            the same or a higher severity within repeat_hours, is logged but
            not sent: its delivery is "skipped", with why. A rise in severity
            and a condition clearing always go out.
  grouping  deliveries wait `gather` seconds, so events that arrive together
            (a restart, a batch ending on twelve drives) go out as one
            message; after a send, more arriving within group_seconds wait
            for the window to end and go out together (format.group).
A failed send is retried after each of RETRY_DELAYS, then marked failed with
its last error. Pending deliveries are stored, so ones a restart cut off are
made after it.
"""
import heapq
import itertools
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta

from database import db
from notifications import format, history
from notifications.channel import Channel
from notifications.model import Event, Severity
from settings import cfg
from system_utils import clock

logger = logging.getLogger(__name__)

cfg.register("notifications.group_seconds",
    default=60, type="int", label="Group notifications within",
    section="Notifications", description="Seconds. More notifications within this of a send go out together. 0 = never group.",
    tooltip="A channel's first notification still goes out within a few seconds; ones arriving together "
            "(a restart, a batch ending on several drives) become one message.",
    min=0, max=3600, restart_required=False,
)
cfg.register("notifications.repeat_hours",
    default=6, type="int", label="Hold back repeats for",
    section="Notifications", description="Hours. The same condition isn't re-sent to a channel within this, unless it got worse. 0 = always send.",
    tooltip="For a sector count that keeps rising, or a temperature hovering at its limit. Held-back ones are "
            "still in the log, marked as skipped for that channel.",
    min=0, max=168, restart_required=False,
)

RETRY_DELAYS = (30.0, 120.0, 600.0)   # seconds before the 2nd, 3rd and 4th attempt
GATHER_SECONDS = 5.0                  # how long a first delivery waits for company


@dataclass
class _Group:
    """One channel's deliveries waiting to go out together."""
    flush_at: float
    members: list[tuple[int, int]] = field(default_factory=list)   # (notification id, attempts so far)


class Dispatcher:
    def __init__(self, channels: Callable[[], list[Channel]],
                 retry_delays: tuple[float, ...] = RETRY_DELAYS,
                 monotonic: Callable[[], float] = time.monotonic,
                 group_seconds: Callable[[], float] = lambda: 0.0,
                 gather_seconds: float = 0.0,
                 repeat_hours: Callable[[], float] = lambda: 0.0,
                 periodic: Callable[[], None] | None = None,
                 period_seconds: float = 600.0):
        """group_seconds / repeat_hours are read on every use (0 = off), so
        settings apply without a restart. periodic runs on the worker thread
        every period_seconds (the critical reminders)."""
        self._channels = channels
        self._retry_delays = retry_delays
        self._monotonic = monotonic
        self._group_seconds = group_seconds
        self._gather = gather_seconds
        self._repeat_hours = repeat_hours
        self._periodic = periodic
        self._period = period_seconds
        self._cond = threading.Condition()
        self._groups: dict[str, _Group] = {}
        self._due: list[tuple[float, int, str]] = []   # (flush_at, seq, channel id); stale entries skipped
        self._last_flush: dict[str, float] = {}
        self._seq = itertools.count()
        self._busy = 0
        self._stopping = False
        self._next_periodic = 0.0
        self._thread: threading.Thread | None = None

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Queue the deliveries a previous run left pending, then start delivering."""
        pending = db.get_pending_deliveries()
        if pending:
            logger.info("resuming %d pending notification deliver%s", len(pending), "y" if len(pending) == 1 else "ies")
        for notification_id, channel_id, attempts in pending:
            self._schedule(notification_id, channel_id, attempts, delay=0.0)
        self._next_periodic = self._monotonic() + self._period
        self._thread = threading.Thread(target=self._run, name="notify-dispatch", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop delivering. What's still queued stays pending in the database."""
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """For tests: block until nothing is due now. Later flushes don't count."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._busy or any(g.flush_at <= self._monotonic() for g in self._groups.values()):
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.05))
        return True

    def poke(self) -> None:
        """Wake the worker to look at the clock again (tests with a fake clock)."""
        with self._cond:
            self._cond.notify_all()

    # -- emitting ------------------------------------------------------------

    def emit(self, event: Event) -> int:
        """Store event and queue its deliveries. Returns the notification id.
        Never raises because of a channel: only a failing database would."""
        try:
            targets = [c.id for c in self._channels() if c.accepts(event)]
        except Exception:
            logger.exception("notification channels unavailable: storing %r without deliveries", event.title)
            targets = []
        now = clock.now()
        skipped = {c: why for c in targets if (why := self._repeat(event, c, now)) is not None}
        send = [c for c in targets if c not in skipped]
        notification_id = db.record_notification(event, clock.iso(now), send, skipped)
        logger.info("notification %d [%s] %s%s%s", notification_id, event.severity.label, event.title,
                    f" → {', '.join(send)}" if send else "",
                    f" (repeat, not sent to {', '.join(skipped)})" if skipped else "")
        for channel_id in send:
            self._schedule(notification_id, channel_id, attempts=0, delay=None)
        return notification_id

    def _repeat(self, event: Event, channel_id: str, now) -> str | None:
        """Why this event isn't sent to the channel, if it repeats one already sent."""
        hours = self._repeat_hours() or 0
        if hours <= 0 or event.key is None or event.resolves:
            return None
        since = clock.iso(now - timedelta(hours=hours))
        for severity, sent_at in db.get_sent_for_key(channel_id, event.key, since):
            if Severity.parse(severity) >= event.severity:
                local = clock.parse(sent_at).strftime("%Y-%m-%d %H:%M UTC")
                return f"already sent at {local}; repeats are held back for {hours:g} h"
        return None

    # -- delivering ----------------------------------------------------------

    def _schedule(self, notification_id: int, channel_id: str, attempts: int, delay: float | None) -> None:
        """Add a delivery to its channel's waiting group. delay None: a new
        one (gathered and windowed); a number: a retry or resume, due then."""
        with self._cond:
            now = self._monotonic()
            group = self._groups.get(channel_id)
            if group is None:
                if delay is None:
                    window = self._group_seconds() or 0
                    at = now + self._gather if window > 0 else now
                    if window > 0 and channel_id in self._last_flush:
                        at = max(at, self._last_flush[channel_id] + window)
                else:
                    at = now + delay
                group = self._groups[channel_id] = _Group(flush_at=at)
                heapq.heappush(self._due, (at, next(self._seq), channel_id))
            group.members.append((notification_id, attempts))
            self._cond.notify_all()

    def _next_wait(self) -> float | None:
        """Seconds until something is due (caller holds the lock)."""
        waits = []
        if self._due:
            waits.append(self._due[0][0] - self._monotonic())
        if self._periodic is not None:
            waits.append(self._next_periodic - self._monotonic())
        return max(0.0, min(waits)) if waits else None

    def _run(self) -> None:
        while True:
            with self._cond:
                while True:
                    if self._stopping:
                        return
                    now = self._monotonic()
                    while self._due and (self._due[0][2] not in self._groups
                                         or self._groups[self._due[0][2]].flush_at != self._due[0][0]):
                        heapq.heappop(self._due)   # its group already went out
                    if self._due and self._due[0][0] <= now:
                        _, _, channel_id = heapq.heappop(self._due)
                        group = self._groups.pop(channel_id)
                        self._last_flush[channel_id] = now
                        job = ("deliver", channel_id, group.members)
                        break
                    if self._periodic is not None and self._next_periodic <= now:
                        self._next_periodic = now + self._period
                        job = ("periodic", None, None)
                        break
                    self._cond.wait(self._next_wait())
                self._busy += 1
            try:
                if job[0] == "deliver":
                    self._deliver(job[1], job[2])
                else:
                    self._periodic()
            except Exception:
                logger.exception("notification dispatcher: %s failed", job[0])
            finally:
                with self._cond:
                    self._busy -= 1
                    self._cond.notify_all()

    def _deliver(self, channel_id: str, members: list[tuple[int, int]]) -> None:
        found = [(history.get(nid), attempts) for nid, attempts in members]
        found = [(n, a) for n, a in found if n is not None]   # pruned while they waited
        if not found:
            return
        channel = next((c for c in self._channels() if c.id == channel_id), None)
        if channel is None:
            for n, attempts in found:
                db.update_delivery(n.id, channel_id, "failed", attempts, "channel no longer configured", clock.now_iso())
            return
        notifications = [n for n, _ in found]
        message = notifications[0] if len(notifications) == 1 else format.group(notifications)
        try:
            channel.send(message)
        except Exception as e:
            error = str(e) or type(e).__name__
            for n, attempts in found:
                attempts += 1
                if attempts <= len(self._retry_delays):
                    delay = self._retry_delays[attempts - 1]
                    db.update_delivery(n.id, channel_id, "pending", attempts, error, clock.now_iso())
                    self._schedule(n.id, channel_id, attempts, delay)
                else:
                    db.update_delivery(n.id, channel_id, "failed", attempts, error, clock.now_iso())
            logger.warning("notification%s %s: %s failed: %s", "s" if len(found) > 1 else "",
                           ", ".join(str(n.id) for n in notifications), channel_id, error)
            return
        for n, attempts in found:
            db.update_delivery(n.id, channel_id, "sent", attempts + 1, None, clock.now_iso())
        logger.debug("notification%s %s: sent to %s", "s" if len(found) > 1 else "",
                     ", ".join(str(n.id) for n in notifications), channel_id)

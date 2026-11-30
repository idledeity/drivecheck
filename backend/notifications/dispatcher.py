"""
dispatcher.py — storing events and delivering them, off the caller's thread.

emit() stores the event (the notification log is the record, whatever the
channels do) with a pending delivery for each channel that takes it, and
returns at once. One worker thread makes the deliveries, so a slow mail
server never holds up the collector or a job. A failed delivery is retried
after each of RETRY_DELAYS, then marked failed with its last error. Pending
deliveries are stored, so ones a restart cut off are made after it.
"""
import heapq
import itertools
import logging
import threading
import time
from collections.abc import Callable

from database import db
from notifications import history
from notifications.channel import Channel
from notifications.model import Event
from system_utils import clock

logger = logging.getLogger(__name__)

RETRY_DELAYS = (30.0, 120.0, 600.0)   # seconds before the 2nd, 3rd and 4th attempt


class Dispatcher:
    def __init__(self, channels: Callable[[], list[Channel]],
                 retry_delays: tuple[float, ...] = RETRY_DELAYS,
                 monotonic: Callable[[], float] = time.monotonic):
        self._channels = channels
        self._retry_delays = retry_delays
        self._monotonic = monotonic
        self._cond = threading.Condition()
        self._queue: list[tuple[float, int, int, str, int]] = []  # (due, seq, notification, channel, attempts)
        self._seq = itertools.count()
        self._busy = 0
        self._stopping = False
        self._thread: threading.Thread | None = None

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Queue the deliveries a previous run left pending, then start delivering."""
        pending = db.get_pending_deliveries()
        if pending:
            logger.info("resuming %d pending notification deliver%s", len(pending), "y" if len(pending) == 1 else "ies")
        for notification_id, channel_id, attempts in pending:
            self._schedule(notification_id, channel_id, attempts, delay=0.0)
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
        """For tests: block until nothing is due now. Retries scheduled later don't count."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._busy or (self._queue and self._queue[0][0] <= self._monotonic()):
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.05))
        return True

    # -- emitting ------------------------------------------------------------

    def emit(self, event: Event) -> int:
        """Store event and queue its deliveries. Returns the notification id.
        Never raises because of a channel: only a failing database would."""
        try:
            targets = [c.id for c in self._channels() if c.accepts(event)]
        except Exception:
            logger.exception("notification channels unavailable: storing %r without deliveries", event.title)
            targets = []
        notification_id = db.record_notification(event, clock.now_iso(), targets)
        logger.info("notification %d [%s] %s%s", notification_id, event.severity.label, event.title,
                    f" → {', '.join(targets)}" if targets else "")
        for channel_id in targets:
            self._schedule(notification_id, channel_id, attempts=0, delay=0.0)
        return notification_id

    # -- delivering ----------------------------------------------------------

    def _schedule(self, notification_id: int, channel_id: str, attempts: int, delay: float) -> None:
        with self._cond:
            heapq.heappush(self._queue, (self._monotonic() + delay, next(self._seq), notification_id, channel_id, attempts))
            self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stopping and (not self._queue or self._queue[0][0] > self._monotonic()):
                    wait = self._queue[0][0] - self._monotonic() if self._queue else None
                    self._cond.wait(wait)
                if self._stopping:
                    return
                _, _, notification_id, channel_id, attempts = heapq.heappop(self._queue)
                self._busy += 1
            try:
                self._deliver(notification_id, channel_id, attempts)
            except Exception:
                logger.exception("notification %d: delivery to %s crashed", notification_id, channel_id)
            finally:
                with self._cond:
                    self._busy -= 1
                    self._cond.notify_all()

    def _deliver(self, notification_id: int, channel_id: str, attempts: int) -> None:
        notification = history.get(notification_id)
        if notification is None:
            return  # pruned while it waited
        channel = next((c for c in self._channels() if c.id == channel_id), None)
        if channel is None:
            db.update_delivery(notification_id, channel_id, "failed", attempts,
                               "channel no longer configured", clock.now_iso())
            return
        attempts += 1
        try:
            channel.send(notification)
        except Exception as e:
            error = str(e) or type(e).__name__
            if attempts <= len(self._retry_delays):
                delay = self._retry_delays[attempts - 1]
                logger.warning("notification %d: %s failed (attempt %d), retrying in %ds: %s",
                               notification_id, channel_id, attempts, delay, error)
                db.update_delivery(notification_id, channel_id, "pending", attempts, error, clock.now_iso())
                self._schedule(notification_id, channel_id, attempts, delay)
            else:
                logger.warning("notification %d: %s failed after %d attempts: %s",
                               notification_id, channel_id, attempts, error)
                db.update_delivery(notification_id, channel_id, "failed", attempts, error, clock.now_iso())
            return
        db.update_delivery(notification_id, channel_id, "sent", attempts, None, clock.now_iso())
        logger.debug("notification %d: sent to %s", notification_id, channel_id)

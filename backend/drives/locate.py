"""
drives.locate — find a drive in its bay by blinking its activity light.

No root and no enclosure needed: every caddy, backplane and enclosure shows
drive activity, so reading the drive in bursts blinks its light. The
bursts spell a pattern of short and long pulses with a pause before each
repeat (S S S L L), which stands out from ordinary activity. Every drive blinks
the same pattern, in step (like a bay's hardware locate LED, which doesn't
tell drives apart either): two or three drives blinking together make the
pattern easier to pick out.
The drivecheck user can already read the block device (dd/badblocks need
that too). Read-only; a bay's dedicated locate LED (SES or a RAID
controller) needs root and isn't used.

The light shows a command in flight, not throughput, so a burst is small
reads (CHUNK_BYTES) at random offsets, back to back but at most one per
PACE_S: a hard drive seeks for each (~10 ms), so it never idles mid-pulse
(a solid light on SATA; a SAS drive blinks its own LED while busy whatever
the reads) at ~400 KB/s; an SSD is held to the pace, gaps too short to
see. Reads are O_DIRECT so they reach the drive, not
the page cache, and random offsets keep the drive's own cache out of it.

A run lasts DURATION_S unless stopped, and stops itself when `busy` reports
a task that does host I/O on the drive (its light is then lit by that task,
and a secure erase must not be read under). One run per drive; starting
again restarts it.

status() is facts for the UI: when the run started and ends, the pattern and
its pulse schedule, so the drive card's light can blink in step (cycle k
starts at started_at + k * cycle_s).

Drives located together stay in step: runs share one cycle grid, set by
the first run to start while none is blinking; a later run joins at the
next cycle boundary (or the one just past, within JOIN_SLACK_S, so drives
started together from the menu start together).
"""

import errno
import logging
import math
import mmap
import os
import random
import threading
import time
from datetime import datetime, timedelta
from typing import Callable

from system_utils import clock

logger = logging.getLogger(__name__)

# Long enough to read through a SAS drive's own activity blinking: SAS drives
# drive their LED and blink it at a fixed rate while busy, so a pulse there
# is a cluster of blinks, not a solid light (SATA behind a controller is solid).
SHORT_S = 0.5            # an S pulse
LONG_S = 1.5             # an L pulse
GAP_S = 0.6              # idle between pulses: clearly longer than a blink's off time
PAUSE_S = 2.0            # idle before the pattern repeats
PATTERN = "SSSLL"
JOIN_SLACK_S = 0.25
DURATION_S = 60
CHUNK_BYTES = 4096        # one 4Kn block; O_DIRECT-aligned on any drive
PACE_S = 0.002            # at most one read per 2 ms
# How long a run that ended early (error, or a task started) stays in
# status(), so the UI can say why.
ENDED_KEPT_S = 120


class LocateError(Exception):
    """A run couldn't start; the message is for the user."""


class Locator:
    def __init__(self, short_s: float = SHORT_S, long_s: float = LONG_S, gap_s: float = GAP_S,
                 pause_s: float = PAUSE_S, pattern: str = PATTERN,
                 duration_s: float = DURATION_S, chunk_bytes: int = CHUNK_BYTES, pace_s: float = PACE_S):
        self.short_s, self.long_s, self.gap_s, self.pause_s = short_s, long_s, gap_s, pause_s
        self.pattern = pattern
        self.pulses, self.cycle_s = pulse_schedule(pattern, short_s, long_s, gap_s, pause_s)
        self._grid: tuple[float, datetime] | None = None   # (monotonic, wall) of a cycle start
        self.duration_s = duration_s
        self.chunk_bytes, self.pace_s = chunk_bytes, pace_s
        self._lock = threading.Lock()
        self._runs: dict[str, _Run] = {}
        self._ended: dict[str, dict] = {}

    def start(self, guid: str, device_path: str | None, busy: Callable[[], str | None] = lambda: None) -> dict:
        """Start (or restart) blinking a drive; its status. Raises LocateError
        when the drive has no block device, is busy, or can't be opened; the
        reason then shows in status() for a while, like a run that ended early."""
        try:
            return self._start(guid, device_path, busy)
        except LocateError as e:
            self.stop(guid)
            with self._lock:
                self._ended[guid] = _ended_entry(str(e))
            raise

    def _start(self, guid: str, device_path: str | None, busy: Callable[[], str | None]) -> dict:
        if not device_path:
            raise LocateError("No block device for this drive, so it can't be read to blink its light.")
        task = busy()
        if task:
            raise LocateError(f"{task} is running on this drive, so its activity light is already lit.")
        fd = _open_unbuffered(device_path)
        self.stop(guid)
        with self._lock:
            t0, started_at = self._next_cycle()
            run = _Run(self, guid, device_path, fd, busy, t0, started_at)
            self._runs[guid] = run
            self._ended.pop(guid, None)
        run.thread.start()
        logger.info("locate started: %s (%s) for %ss", guid, device_path, self.duration_s)
        return self.status(guid)

    def _next_cycle(self) -> tuple[float, datetime]:
        """Where a new run's first cycle starts, (monotonic, wall), on the
        shared grid (lock held). No run blinking: now, and the grid restarts."""
        now = time.monotonic()
        if not self._runs or self._grid is None:
            self._grid = (now, clock.now())
        g_mono, g_wall = self._grid
        k = math.ceil((now - g_mono - JOIN_SLACK_S) / self.cycle_s)
        t0 = g_mono + max(0, k) * self.cycle_s
        return t0, g_wall + timedelta(seconds=t0 - g_mono)

    def stop(self, guid: str) -> None:
        """Stop blinking a drive (no-op if it isn't); waits for its reads to end."""
        with self._lock:
            run = self._runs.pop(guid, None)
            self._ended.pop(guid, None)
        if run:
            run.stop.set()
            run.thread.join(timeout=5)

    def stop_all(self) -> None:
        with self._lock:
            guids = list(self._runs)
        for guid in guids:
            self.stop(guid)

    def status(self, guid: str) -> dict | None:
        """{"active": True, "started_at", "ends_at", "pattern", "pulses",
        "cycle_s"} while blinking (pulses: [start, length] seconds into each
        cycle); {"active": False, "ended_at", "error"} for a while after a
        run ended early or couldn't start; None otherwise."""
        with self._lock:
            run = self._runs.get(guid)
            if run:
                return {
                    "active": True,
                    "started_at": clock.iso(run.started_at),
                    "ends_at": clock.iso(run.started_at + timedelta(seconds=self.duration_s)),
                    "pattern": self.pattern,
                    "pulses": [[at, length] for at, length in self.pulses],
                    "cycle_s": self.cycle_s,
                }
            ended = self._ended.get(guid)
            if ended and time.monotonic() - ended["_mono"] > ENDED_KEPT_S:
                del self._ended[guid]
                ended = None
            return {k: v for k, v in ended.items() if not k.startswith("_")} if ended else None

    def _finished(self, run: "_Run", error: str | None) -> None:
        with self._lock:
            if self._runs.get(run.guid) is run:
                del self._runs[run.guid]
                if error:
                    self._ended[run.guid] = _ended_entry(error)


def pulse_schedule(pattern: str, short_s: float, long_s: float, gap_s: float,
                   pause_s: float) -> tuple[list[tuple[float, float]], float]:
    """[(start, length)] of each pulse within a cycle, and the cycle's length:
    "SSL" -> S, gap, S, gap, L, pause."""
    pulses, t = [], 0.0
    for i, c in enumerate(pattern):
        if i:
            t += gap_s
        length = short_s if c == "S" else long_s
        pulses.append((round(t, 3), length))
        t += length
    return pulses, round(t + pause_s, 3)


def _ended_entry(error: str) -> dict:
    return {"active": False, "ended_at": clock.now_iso(), "error": error, "_mono": time.monotonic()}


class _Run:
    def __init__(self, locator: Locator, guid: str, device_path: str, fd: int, busy: Callable[[], str | None],
                 t0: float, started_at: datetime):
        self.locator, self.guid, self.device_path, self.fd, self.busy = locator, guid, device_path, fd, busy
        self.stop = threading.Event()
        # The first cycle's start on the shared grid: up to a cycle ahead, or
        # up to JOIN_SLACK_S past (that pulse is then a little short).
        self.started_at, self._t0 = started_at, t0
        self.thread = threading.Thread(target=self._run, name=f"locate-{device_path}", daemon=True)

    def _run(self) -> None:
        error = None
        try:
            error = self._blink()
        except Exception as e:   # never let a thread die silently
            logger.exception("locate failed on %s", self.device_path)
            error = f"Stopped: {e}"
        finally:
            os.close(self.fd)
            self.locator._finished(self, error)
            logger.info("locate ended: %s (%s)%s", self.guid, self.device_path, f": {error}" if error else "")

    def _blink(self) -> str | None:
        loc = self.locator
        end = self._t0 + loc.duration_s
        size = os.lseek(self.fd, 0, os.SEEK_END)
        chunk = loc.chunk_bytes
        chunks = max(1, size // chunk)
        rng = random.Random()
        # O_DIRECT needs an aligned buffer: an anonymous mmap is page-aligned.
        buf = mmap.mmap(-1, chunk)
        try:
            k = 0
            while True:
                cycle = self._t0 + k * loc.cycle_s
                for at, length in loc.pulses:
                    on_start = cycle + at
                    if on_start >= end:
                        return None
                    if self.stop.wait(max(0.0, on_start - time.monotonic())):
                        return None
                    task = self.busy()
                    if task:
                        return f"Stopped: {task} started on this drive."
                    error = self._read_until(min(on_start + length, end), buf, rng, chunks)
                    if error:
                        return error
                    if self.stop.is_set():
                        return None
                k += 1
        finally:
            buf.close()

    def _read_until(self, until: float, buf: mmap.mmap, rng: random.Random, chunks: int) -> str | None:
        """One pulse: small random reads back to back (a hard drive's seeks pace
        them), never more than one per pace_s (an SSD's)."""
        chunk, pace = self.locator.chunk_bytes, self.locator.pace_s
        next_read = time.monotonic()
        while next_read < until and not self.stop.is_set():
            offset = rng.randrange(chunks) * chunk
            try:
                os.preadv(self.fd, [buf], offset)
            except OSError as e:
                return f"Stopped: reading {self.device_path} failed at byte {offset:,} ({e.strerror})."
            next_read = max(next_read + pace, time.monotonic())
            delay = min(next_read, until) - time.monotonic()
            if delay > 0:
                self.stop.wait(delay)
        return None


def _open_unbuffered(path: str) -> int:
    """Open read-only, O_DIRECT where the device allows it (some, and tmpfs
    files, don't: then plain reads, which still reach the drive since each
    one is at a new offset)."""
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECT)
    except OSError as e:
        if e.errno != errno.EINVAL:
            raise LocateError(_open_failure(path, e)) from e
    try:
        return os.open(path, os.O_RDONLY)
    except OSError as e:
        raise LocateError(_open_failure(path, e)) from e


def _open_failure(path: str, e: OSError) -> str:
    if e.errno in (errno.EACCES, errno.EPERM):
        return f"Can't read {path}: permission denied (the DriveCheck user needs read access, e.g. the disk group)."
    return f"Can't open {path}: {e.strerror}."

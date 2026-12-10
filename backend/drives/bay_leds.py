"""
drives.bay_leds — a bay's own locate and fault LEDs, through the kernel's SES
driver.

When a drive sits in an SES enclosure (a backplane with an expander, on a
plain HBA), the kernel links it to its slot's element
(drives.connection.enclosure_element), which has `locate` and `fault` files:
reading one asks the enclosure whether that LED is requested on, writing 1 or
0 requests it on or off.

The files are root's. scripts/install-bay-leds.sh installs a udev rule that
gives them to the drivecheck group whenever an enclosure appears, so
drivecheck writes them as itself: no sudo, nothing but these two LEDs.

The LEDs belong to the slot, not the drive: one left on stays on for the next
drive put in that bay, and an empty bay can be lit too. So besides each
drive's LEDs (leds_for), the monitor serves every slot of every enclosure
(enclosures) and sets a slot's LED by its enclosure and element
(set_slot_led), whatever is in it. Behind a RAID controller (MegaRAID, a
Smart Array in RAID mode) there is no element, so no bay LEDs.

  locate  "find me": the bay's identify light (often blue, or a blink).
  fault   "replace me": the bay's fault light (often solid amber). Only ever
          set by the user.

Every read or write of those two files is a live SES command to the
enclosure. It takes a few ms while the enclosure answers; once its SES
processor stops answering, each one blocks in the kernel for 30 s or more
(timeout, abort, retry) and nothing in Python can cancel it. On bitbunker
(2026-12-10) the EMC shelf's SES stopped answering during a hot swap, and the
old code, reading the files on every /api/drives poll, piled 86 request
threads up behind it. So no request touches these files. BayLedMonitor owns
them:

- One worker thread per enclosure does all its reads and writes, in order:
  a hung enclosure holds that one thread, never one per request, and a burst
  of changes reaches the enclosure one at a time.
- The monitor's thread has each enclosure's slots read into a cache every
  REFRESH_INTERVAL; the API serves the cache.
- An operation still running after STUCK_AFTER, or failing, marks the
  enclosure unresponsive: its LEDs read as unknown, changes are refused at
  once, and nothing is sent to it for the next BACKOFF step (growing; a good
  read resets it). The stuck worker is left to return by itself.
- Nothing is sent for HOTPLUG_QUIET after a disk or an enclosure appears or
  leaves: an enclosure re-reading its layout may not answer, and reading a
  slot's file while its enclosure is being removed oopses the 5.15 kernel's
  ses driver (NULL dereference in ses_get_locate, bitbunker 2026-12-10 —
  which also means never delete an enclosure's SCSI device while anything,
  drivecheck or sg_ses, is using it).

Everything else read here (the element's slot, type and device link, the
enclosure's vendor and model) is the kernel's cached copy: no SES command.
"""

import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from drives.connection import SYSFS, enclosure_element
from settings import cfg

logger = logging.getLogger(__name__)

cfg.register("bay_leds.enabled",
    default=True, type="bool", label="Bay LEDs",
    section="Bay LEDs",
    description="Read and set the locate and fault LEDs of drive bays in SES enclosures.",
    tooltip="Each read or change is a command to the enclosure. Turn this off if an "
            "enclosure misbehaves: drivecheck then sends it nothing.",
    restart_required=True,
)

LEDS = ("locate", "fault")

SETUP_HINT = "Run scripts/install-bay-leds.sh once to let DriveCheck set bay LEDs."

REFRESH_INTERVAL = 30.0      # seconds between reads of an enclosure's slots
STUCK_AFTER = 5.0            # an SES command normally takes milliseconds
WRITE_WAIT = 5.0             # how long a request waits for its LED change
BACKOFF = (60.0, 300.0, 900.0)   # rest after each failure in a row, then the last again
HOTPLUG_QUIET = 10.0         # send nothing this long after disks or enclosures change
_TICK = 1.0

# Element types that are drive bays (enclosure class `type` attribute).
_BAY_TYPES = {"device", "array device"}

# Status of an enclosure's cached LEDs, as served.
OK, READING, UNRESPONSIVE = "ok", "reading", "unresponsive"


class BayLedError(Exception):
    """An LED couldn't be set; the message is for the user."""


@dataclass
class _Op:
    """One job for an enclosure's worker: read all its slots, or set one LED
    (then read that slot back)."""
    kind: str                       # "refresh" | "write"
    element: Path | None = None
    led: str | None = None
    on: bool | None = None
    done: threading.Event = field(default_factory=threading.Event)
    error: str | None = None


@dataclass
class _Slot:
    element: Path
    slot: str | None
    occupant: str | None            # block device in the bay, e.g. "sdq"
    present: tuple[str, ...]        # which of LEDS the slot has
    state: dict[str, bool] = field(default_factory=dict)   # last read, per LED


class _Enclosure:
    """An enclosure's slots, cached LEDs, worker and health."""

    def __init__(self, name: str, path: Path, label: str):
        self.name = name                 # e.g. "0:0:19:0"
        self.path = path                 # resolved sysfs directory
        self.label = label               # e.g. "EMC ESES Enclosure"
        self.present = True
        self.slots: dict[Path, _Slot] = {}
        self.read_at: float | None = None
        self.queue: deque[_Op] = deque()
        self.op_started: float | None = None   # when the running op began
        self.failures = 0                      # in a row
        self.retry_at = 0.0                    # nothing is sent before this
        self.unresponsive = False
        self.error: str | None = None
        self.thread: threading.Thread | None = None


def _read_file(path: Path) -> str:
    return path.read_text()


def _write_file(path: Path, text: str) -> None:
    path.write_text(text)


def _cached(path: Path) -> str | None:
    """A sysfs attribute the kernel keeps (no SES command), or None."""
    try:
        return path.read_text().strip()
    except OSError:
        return None


class BayLedMonitor:
    """Owns every SES LED read and write; see the module docstring.

    `read_file` / `write_file` stand in for the LED file I/O in tests (to
    block or fail it); `clock` is monotonic seconds."""

    def __init__(self, sysfs: Path = SYSFS, *, enabled: bool = True,
                 read_file: Callable[[Path], str] = _read_file,
                 write_file: Callable[[Path, str], None] = _write_file,
                 clock: Callable[[], float] = time.monotonic):
        self._sysfs = sysfs
        self.enabled = enabled
        self._read_file = read_file
        self._write_file = write_file
        self._clock = clock
        self._lock = threading.Condition()
        self._enclosures: dict[str, _Enclosure] = {}
        self._layout: tuple[frozenset, frozenset] | None = None
        self._quiet_until = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @classmethod
    def from_config(cls) -> "BayLedMonitor":
        return cls(enabled=cfg.get("bay_leds.enabled"))

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if not self.enabled or self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name="bay-leds", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._lock.notify_all()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:
                logger.error("bay LED tick failed: %s", e, exc_info=True)
            self._stop.wait(_TICK)

    def tick(self) -> None:
        """Find enclosures, notice hot-plug, flag stuck workers, and queue
        each enclosure's refresh when it's due."""
        now = self._clock()
        found = self._discover()
        layout = (frozenset(found), self._disks())
        with self._lock:
            if self._layout is not None and layout != self._layout:
                logger.info("disks or enclosures changed: bay LEDs quiet for %gs", HOTPLUG_QUIET)
                self._quiet_until = now + HOTPLUG_QUIET
            self._layout = layout
            quiet = now < self._quiet_until

            for name, enc in self._enclosures.items():
                if name not in found and enc.present:
                    logger.info("enclosure %s gone", name)
                    enc.present = False
                    enc.slots = {}
                    self._fail_queued(enc, "The enclosure is gone.")
            for name, (path, label) in found.items():
                enc = self._enclosures.get(name)
                if enc is None:
                    enc = self._enclosures[name] = _Enclosure(name, path, label)
                    enc.thread = threading.Thread(target=self._work, args=(enc,),
                                                  name=f"bay-leds-{name}", daemon=True)
                    enc.thread.start()
                elif not enc.present:
                    enc.present, enc.path, enc.label, enc.read_at = True, path, label, None
                if not quiet:
                    # The slot layout comes from cached attributes, so it can
                    # follow swaps without a command; LED state stays per element.
                    enc.slots = self._slots(enc)

            for enc in self._enclosures.values():
                if not enc.present:
                    continue
                if enc.op_started is not None and now - enc.op_started > STUCK_AFTER and not enc.unresponsive:
                    self._failed(enc, now, f"no answer after {STUCK_AFTER:g}s")
                if quiet or now < enc.retry_at or enc.op_started is not None or enc.queue:
                    continue
                if enc.read_at is None or now - enc.read_at >= REFRESH_INTERVAL or enc.unresponsive:
                    enc.queue.append(_Op("refresh"))
                    self._lock.notify_all()

    # -- serving ------------------------------------------------------------

    def leds_for(self, block_device: str | None) -> dict | None:
        """The bay LEDs of the slot `block_device` sits in, from the cache:
        {"locate", "fault": bool | None, "writable": bool, "status"}, None
        when it isn't in an enclosure slot with any (or bay LEDs are off).
        An LED is None when the slot has no such control, or its state isn't
        known (status "reading" before the first read, "unresponsive" while
        the enclosure doesn't answer)."""
        if not self.enabled:
            return None
        element = enclosure_element(block_device, self._sysfs)
        if element is None:
            return None
        with self._lock:
            enc = self._enclosure_of(element)
            slot = enc.slots.get(element) if enc else None
            if slot is None:
                present = tuple(led for led in LEDS if (element / led).exists())
                if not present:
                    return None
                return self._view(enc, _Slot(element, None, block_device, present))
            return self._view(enc, slot)

    def enclosures(self) -> list[dict]:
        """Every enclosure with bay LEDs and its slots, from the cache."""
        if not self.enabled:
            return []
        with self._lock:
            out = []
            for enc in sorted(self._enclosures.values(), key=lambda e: e.name):
                if not enc.present:
                    continue
                slots = [{"element": s.element.name, "slot": s.slot, "device": s.occupant, **self._view(enc, s)}
                         for s in sorted(enc.slots.values(), key=_slot_order)]
                if not slots:
                    continue
                out.append({"name": enc.name, "label": enc.label, "status": self._status(enc),
                            "error": enc.error if enc.unresponsive else None, "slots": slots})
            return out

    def set_led(self, block_device: str | None, led: str, on: bool) -> dict:
        """Request the LED of `block_device`'s bay on or off; the bay's LEDs
        after. BayLedError when it can't (the message says why)."""
        if led not in LEDS:
            raise ValueError(f"unknown LED {led!r}")
        element = enclosure_element(block_device, self._sysfs) if self.enabled else None
        if element is None or not (element / led).exists():
            raise BayLedError("This drive's bay has no LED DriveCheck can reach (it isn't in an SES enclosure slot).")
        self._set(element, led, on, f"{block_device}")
        return self.leds_for(block_device) or {}

    def set_slot_led(self, enclosure: str, element_name: str, led: str, on: bool) -> dict:
        """Request a slot's LED on or off by enclosure and element name,
        whatever is in the bay; the slot after, as in enclosures()."""
        if led not in LEDS:
            raise ValueError(f"unknown LED {led!r}")
        with self._lock:
            enc = self._enclosures.get(enclosure) if self.enabled else None
            slot = next((s for s in enc.slots.values() if s.element.name == element_name), None) \
                if enc and enc.present else None
        if slot is None or led not in slot.present:
            raise BayLedError("That bay has no such LED, or its enclosure is gone.")
        self._set(slot.element, led, on, f"{enclosure} {element_name}")
        with self._lock:
            return {"element": slot.element.name, "slot": slot.slot, "device": slot.occupant,
                    **self._view(enc, enc.slots.get(slot.element, slot))}

    # -- internals ----------------------------------------------------------

    def _set(self, element: Path, led: str, on: bool, what: str) -> None:
        if not os.access(element / led, os.W_OK):
            raise BayLedError(f"DriveCheck isn't allowed to set this bay's LEDs. {SETUP_HINT}")
        with self._lock:
            enc = self._enclosure_of(element)
            if enc is None:
                raise BayLedError("This bay's enclosure isn't known yet; try again in a moment.")
            now = self._clock()
            if now < self._quiet_until:
                raise BayLedError("Drives were just added or removed; try again in a few seconds.")
            if enc.unresponsive:
                raise BayLedError(f"The enclosure isn't answering ({enc.error}); "
                                  "DriveCheck will try it again later.")
            op = _Op("write", element=element, led=led, on=on)
            enc.queue.append(op)
            self._lock.notify_all()
        if not op.done.wait(WRITE_WAIT):
            raise BayLedError("The enclosure didn't answer in time.")
        if op.error:
            raise BayLedError(f"The enclosure refused: {op.error}.")
        logger.info("bay %s LED %s: %s (%s)", led, "on" if on else "off", what, element.name)

    def _work(self, enc: _Enclosure) -> None:
        """The enclosure's worker: one op at a time."""
        while not self._stop.is_set():
            with self._lock:
                while not enc.queue and not self._stop.is_set():
                    self._lock.wait()
                if self._stop.is_set():
                    return
                op = enc.queue.popleft()
                enc.op_started = self._clock()
                slots = list(enc.slots.values())
            try:
                results = self._run(op, slots)
                error = None
            except OSError as e:
                results, error = {}, e.strerror or str(e)
            with self._lock:
                enc.op_started = None
                now = self._clock()
                for element, state in results.items():
                    if element in enc.slots:
                        enc.slots[element].state = state
                if error is None:
                    if op.kind == "refresh":
                        enc.read_at = now
                    if enc.unresponsive or enc.failures:
                        logger.info("enclosure %s answering again", enc.name)
                    enc.failures, enc.unresponsive, enc.error, enc.retry_at = 0, False, None, 0.0
                else:
                    op.error = error
                    # A late answer from an op already counted as stuck
                    # doesn't add a failure; a retry's failure does.
                    if not enc.unresponsive or now >= enc.retry_at:
                        self._failed(enc, now, error)
                op.done.set()

    def _run(self, op: _Op, slots: list[_Slot]) -> dict[Path, dict[str, bool]]:
        """Do one op's file I/O (no lock held): the LED states it read."""
        if op.kind == "write":
            self._write_file(op.element / op.led, "1" if op.on else "0")
            slot = next((s for s in slots if s.element == op.element), None)
            return {op.element: self._read_slot(slot)} if slot else {}
        return {s.element: self._read_slot(s) for s in slots}

    def _read_slot(self, slot: _Slot) -> dict[str, bool]:
        state = {}
        for led in slot.present:
            try:
                state[led] = self._read_file(slot.element / led).strip() not in ("", "0")
            except FileNotFoundError:
                pass        # the element went away; the next layout read drops it
        return state

    def _failed(self, enc: _Enclosure, now: float, error: str) -> None:
        """Mark the enclosure unresponsive and rest it (lock held)."""
        rest = BACKOFF[min(enc.failures, len(BACKOFF) - 1)]
        enc.failures += 1
        enc.unresponsive, enc.error, enc.retry_at = True, error, now + rest
        logger.warning("enclosure %s (%s) not answering: %s; bay LEDs unknown, next try in %gs",
                       enc.name, enc.label, error, rest)
        self._fail_queued(enc, f"the enclosure isn't answering ({error})")

    @staticmethod
    def _fail_queued(enc: _Enclosure, error: str) -> None:
        while enc.queue:
            op = enc.queue.popleft()
            op.error = error
            op.done.set()

    def _status(self, enc: _Enclosure | None) -> str:
        if enc is None or enc.read_at is None and not enc.unresponsive:
            return READING
        return UNRESPONSIVE if enc.unresponsive else OK

    def _view(self, enc: _Enclosure | None, slot: _Slot) -> dict:
        status = self._status(enc)
        known = status == OK
        view: dict = {led: (slot.state.get(led) if known else None) if led in slot.present else None
                      for led in LEDS}
        view["writable"] = all(os.access(slot.element / led, os.W_OK) for led in slot.present)
        view["status"] = status
        return view

    def _enclosure_of(self, element: Path) -> _Enclosure | None:
        for enc in self._enclosures.values():
            if enc.present and element.parent == enc.path:
                return enc
        return None

    def _discover(self) -> dict[str, tuple[Path, str]]:
        """Enclosures in /sys/class/enclosure: name -> (resolved dir, label)."""
        found = {}
        try:
            entries = sorted((self._sysfs / "class" / "enclosure").iterdir())
        except OSError:
            return found
        for entry in entries:
            try:
                path = entry.resolve(strict=True)
            except OSError:
                continue
            label = " ".join(v for v in (_cached(path / "device" / "vendor"),
                                         _cached(path / "device" / "model")) if v)
            found[entry.name] = (path, label or entry.name)
        return found

    def _disks(self) -> frozenset:
        try:
            return frozenset(p.name for p in (self._sysfs / "block").iterdir())
        except OSError:
            return frozenset()

    def _slots(self, enc: _Enclosure) -> dict[Path, _Slot]:
        """The enclosure's bays from cached attributes, keeping known LED
        state (lock held; directory listing only, no SES command)."""
        slots: dict[Path, _Slot] = {}
        try:
            entries = list(enc.path.iterdir())
        except OSError:
            return enc.slots
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if _cached(entry / "type") not in _BAY_TYPES:
                continue
            present = tuple(led for led in LEDS if (entry / led).exists())
            if not present:
                continue
            old = enc.slots.get(entry)
            slots[entry] = _Slot(entry, _cached(entry / "slot"), _occupant(entry), present,
                                 dict(old.state) if old else {})
        return slots


def _occupant(element: Path) -> str | None:
    """The block device of the disk in the bay, from the element's device link."""
    try:
        return next(iter(sorted(p.name for p in (element / "device" / "block").iterdir())), None)
    except OSError:
        return None


def _slot_order(slot: _Slot) -> tuple:
    try:
        return (0, int(slot.slot or ""), slot.element.name)
    except ValueError:
        return (1, 0, slot.element.name)

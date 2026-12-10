"""
drives.spindown — stop a drive and detach it from the system so it can be
pulled from its bay.

Detached, not only stopped: while the kernel still has the disk, any access
(DriveCheck's own polls, udev, another program) can spin it up again or fail
on it. A root-owned helper does both as one step, through sudo
(scripts/drivecheck-spindown, installed by scripts/install-spindown.sh). It
opens the disk exclusively first, so a disk in use is refused even if the
checks here missed it.

The hot-plug watch then drops the drive from the registry. SpinDown remembers
it, in memory, so the UI can say which bay is safe to pull and bring the drive
back (a SCSI rescan of its address). An entry is dropped as soon as the kernel
has the disk again: never call an attached drive safe to pull.
"""

import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

from drives.collector.probes.vitals.block_device import run as resolve_block_device
from drives.connection import bay_facts
from drives.drive_models import DriveContext, DriveState
from system_utils import clock

logger = logging.getLogger(__name__)

HELPER = "/usr/local/sbin/drivecheck-spindown"
SYSFS = Path("/sys")
_EXIT_IN_USE = 3

# Flushing a large write cache, then stopping the platters, is seconds; the
# kernel's own retries on a sick drive can take a couple of minutes.
STOP_TIMEOUT_S = 180
RESTORE_TIMEOUT_S = 150
# After a rescan, how long to wait for the disk to appear.
APPEAR_S = 30

_DISK = re.compile(r"sd[a-z]{1,3}")
_ADDRESS = re.compile(r"\d+:\d+:\d+:\d+")
SETUP_HINT = "DriveCheck isn't allowed to spin drives down yet: run scripts/install-spindown.sh once"


class SpinDownError(Exception):
    """It couldn't be done; the message is for the user."""


class SpinDown:
    def __init__(self, reserve: Callable[[str], bool], release: Callable[[str], None],
                 in_use: Callable[[DriveContext], str | None],
                 sysfs: Path = SYSFS, appear_s: float = APPEAR_S):
        self._reserve, self._release = reserve, release   # JobRegistry's
        self._in_use = in_use                             # what on this host uses the drive, or None
        self._sysfs = sysfs
        self._appear_s = appear_s
        self._lock = threading.Lock()
        self._removed: dict[str, dict] = {}

    def stop(self, state: DriveState) -> dict:
        """Spin down and detach a drive; its entry in removed()."""
        context = state.context
        if not self._reserve(context.guid):
            raise SpinDownError("The drive has running or queued tasks. Cancel them, or wait for them to finish.")
        try:
            return self._stop(state)
        finally:
            self._release(context.guid)

    def _stop(self, state: DriveState) -> dict:
        context, traits = state.context, state.traits
        disk = context.block_device
        if disk is None or not _DISK.fullmatch(disk):
            raise SpinDownError("Only SATA and SAS drives the system sees as /dev/sd* can be spun down.")
        # Names move when drives come and go; the last scan may be minutes old.
        if resolve_block_device(traits.serial) != disk:
            raise SpinDownError(f"{disk} may no longer be this drive. Scan for drives and try again.")
        if (reason := self._in_use(context)) is not None:
            raise SpinDownError(f"The drive {reason}")
        wwid = self._wwid(disk)
        if wwid and (others := [d for d in self._disks_with(wwid) if d != disk]):
            raise SpinDownError(f"The drive is also attached as {', '.join(others)} (a second path); "
                                "spinning it down would leave that path in place.")
        entry = {
            "guid": context.guid,
            "name": state.label or traits.model or disk,
            "model": traits.model,
            "serial": traits.serial,
            "device": disk,
            "location": self._location(state),
            # Not served: how to find it again.
            "_wwid": wwid,
            "_address": self._address(disk),
        }
        logger.info("spinning down %s (%s) for removal", disk, traits.serial)
        result = _run_helper("stop", disk, STOP_TIMEOUT_S)
        try:
            outcome = json.loads(result)
            entry.update(stopped=bool(outcome["stopped"]), problems=list(outcome["problems"]))
        except (ValueError, KeyError, TypeError):
            entry.update(stopped=False, problems=[])
        entry["at"] = clock.now_iso()
        if not entry["stopped"] or entry["problems"]:
            logger.warning("%s detached, stop confirmed: %s; %s", disk, entry["stopped"], entry["problems"])
        with self._lock:
            self._removed[context.guid] = entry
        return _served(entry)

    def removed(self) -> list[dict]:
        """The drives detached and not back, oldest first."""
        with self._lock:
            for guid in [g for g, e in self._removed.items() if self._attached(e)]:
                del self._removed[guid]
            return [_served(e) for e in self._removed.values()]

    def dismiss(self, guid: str) -> None:
        with self._lock:
            self._removed.pop(guid, None)

    def restore(self, guid: str) -> None:
        """Rescan a detached drive's address until the kernel has it back."""
        with self._lock:
            entry = self._removed.get(guid)
        if entry is None:
            raise SpinDownError("That drive isn't waiting to be removed.")
        if entry["_address"] is None:
            raise SpinDownError("Its SCSI address isn't known: pull it and plug it back in.")
        logger.info("bringing back %s at %s", entry["device"], entry["_address"])
        _run_helper("restore", entry["_address"], RESTORE_TIMEOUT_S)
        deadline = time.monotonic() + self._appear_s
        while not self._attached(entry):
            if time.monotonic() >= deadline:
                raise SpinDownError("It hasn't come back yet. It may still be spinning up; if it doesn't "
                                    "appear within a minute or two, pull it and plug it back in.")
            time.sleep(0.25)
        self.dismiss(guid)

    # --- sysfs ---------------------------------------------------------------

    def _wwid(self, disk: str) -> str | None:
        try:
            return (self._sysfs / "block" / disk / "device" / "wwid").read_text().strip() or None
        except OSError:
            return None

    def _address(self, disk: str) -> str | None:
        try:
            name = (self._sysfs / "block" / disk / "device").resolve(strict=True).name
        except OSError:
            return None
        return name if _ADDRESS.fullmatch(name) else None

    def _disks_with(self, wwid: str) -> list[str]:
        try:
            disks = sorted(p.name for p in (self._sysfs / "block").iterdir())
        except OSError:
            return []
        return [d for d in disks if _DISK.fullmatch(d) and self._wwid(d) == wwid]

    def _attached(self, entry: dict) -> bool:
        if entry["_wwid"]:
            return bool(self._disks_with(entry["_wwid"]))
        return self._address(entry["device"]) is not None

    def _location(self, state: DriveState) -> str | None:
        """The bay to pull: the user's own name for it, and the enclosure slot."""
        facts = bay_facts(state.context.block_device, self._sysfs)
        slot = facts.get("enclosure_slot") or facts.get("enclosure_slot_name")
        enclosure = " ".join(v for k in ("enclosure_vendor", "enclosure_model") if (v := facts.get(k)))
        parts = [f"bay {state.bay}" if state.bay else None,
                 f"{enclosure} slot {slot}".strip() if slot else None]
        return ", ".join(p for p in parts if p) or None


def _served(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if not k.startswith("_")}


def _run_helper(action: str, target: str, timeout: float) -> str:
    """The helper's output. Raises SpinDownError when it can't run or fails."""
    if not Path(HELPER).exists():
        raise SpinDownError(SETUP_HINT)
    try:
        result = subprocess.run(["sudo", "-n", HELPER, action, target],
                                capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SpinDownError("The system didn't finish in time, so the drive's state is unknown: "
                            "don't pull it until the kernel log shows it stopped.") from None
    if result.returncode == 0:
        return result.stdout
    message = result.stderr.strip()
    logger.warning("%s %s %s failed (%d): %s", HELPER, action, target, result.returncode, message)
    if message.startswith("sudo:"):
        raise SpinDownError(SETUP_HINT)
    if result.returncode == _EXIT_IN_USE:
        raise SpinDownError("The drive is in use: something on this host holds it open "
                            "(a mount, an array, a pool). Nothing was changed.")
    raise SpinDownError(message or f"The helper failed (exit {result.returncode})")

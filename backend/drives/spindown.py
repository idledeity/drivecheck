"""
drives.spindown — stop a drive and detach it from the system so it can be
pulled from its bay.

Detached, not only stopped: while the kernel still has the disk, any access
(DriveCheck's own polls, udev, another program) can spin it up again or fail
on it. A root-owned helper does both as one step, through sudo
(scripts/drivecheck-spindown, installed by scripts/install-spindown.sh). It
opens the disk exclusively first, so a disk in use is refused even if the
checks here missed it.

The hot-plug watch then drops the drive from the registry. RemovedDrives keeps
an entry for it, so its phantom card can say it's safe to pull and bring it
back (a SCSI rescan of its address).
"""

import json
import logging
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from drives.collector.probes.vitals.block_device import run as resolve_block_device
from drives.drive_models import DriveContext, DriveState
from drives.removed_drives import RemovedDrives

logger = logging.getLogger(__name__)

HELPER = "/usr/local/sbin/drivecheck-spindown"
_EXIT_IN_USE = 3

# Flushing a large write cache, then stopping the platters, is seconds; the
# kernel's own retries on a sick drive can take a couple of minutes.
STOP_TIMEOUT_S = 180
RESTORE_TIMEOUT_S = 150
# After a rescan, how long to wait for the disk to appear.
APPEAR_S = 30

_DISK = re.compile(r"sd[a-z]{1,3}")
SETUP_HINT = "DriveCheck isn't allowed to spin drives down yet: run scripts/install-spindown.sh once"


class SpinDownError(Exception):
    """It couldn't be done; the message is for the user."""


class SpinDown:
    def __init__(self, reserve: Callable[[str], bool], release: Callable[[str], None],
                 in_use: Callable[[DriveContext], str | None],
                 removed: RemovedDrives, appear_s: float = APPEAR_S):
        self._reserve, self._release = reserve, release   # JobRegistry's
        self._in_use = in_use                             # what on this host uses the drive, or None
        self._removed = removed
        self._appear_s = appear_s

    def stop(self, state: DriveState) -> None:
        """Spin down and detach a drive, leaving an entry in RemovedDrives."""
        context = state.context
        if not self._reserve(context.guid):
            raise SpinDownError("The drive has running or queued tasks. Cancel them, or wait for them to finish.")
        try:
            self._stop(state)
        finally:
            self._release(context.guid)

    def _stop(self, state: DriveState) -> None:
        context, traits = state.context, state.traits
        disk = context.block_device
        if disk is None or not _DISK.fullmatch(disk):
            raise SpinDownError("Only SATA and SAS drives the system sees as /dev/sd* can be spun down.")
        # Names move when drives come and go; the last scan may be minutes old.
        if resolve_block_device(traits.serial) != disk:
            raise SpinDownError(f"{disk} may no longer be this drive. Scan for drives and try again.")
        if (reason := self._in_use(context)) is not None:
            raise SpinDownError(f"The drive {reason}")
        # Taken now: once it's detached there's nothing to ask.
        facts = self._removed.describe(state)
        if facts["wwid"] and (others := [d for d in self._removed.disks_with(facts["wwid"]) if d != disk]):
            raise SpinDownError(f"The drive is also attached as {', '.join(others)} (a second path); "
                                "spinning it down would leave that path in place.")
        logger.info("spinning down %s (%s) for removal", disk, traits.serial)
        result = _run_helper("stop", disk, STOP_TIMEOUT_S)
        try:
            outcome = json.loads(result)
            stopped, problems = bool(outcome["stopped"]), list(outcome["problems"])
        except (ValueError, KeyError, TypeError):
            stopped, problems = False, []
        if not stopped or problems:
            logger.warning("%s detached, stop confirmed: %s; %s", disk, stopped, problems)
        self._removed.spun_down(context.guid, facts, stopped, problems)

    def restore(self, guid: str) -> None:
        """Rescan a detached drive's address until the kernel has it back."""
        entry = self._removed.get(guid)
        if entry is None:
            raise SpinDownError("That drive isn't waiting to be removed.")
        if entry["address"] is None:
            raise SpinDownError("Its SCSI address isn't known: pull it and plug it back in.")
        logger.info("bringing back %s at %s", entry["drive"].get("block_device"), entry["address"])
        _run_helper("restore", entry["address"], RESTORE_TIMEOUT_S)
        deadline = time.monotonic() + self._appear_s
        while not self._removed.attached(entry):
            if time.monotonic() >= deadline:
                raise SpinDownError("It hasn't come back yet. It may still be spinning up; if it doesn't "
                                    "appear within a minute or two, pull it and plug it back in.")
            time.sleep(0.25)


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

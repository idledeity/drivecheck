"""
drives.removed_drives — drives recently taken away, for their phantom cards.

A drive gets an entry when it's spun down and detached (drives.spindown) or
when a scan no longer finds it. The entry keeps what /api/drives last said
about it, so its card can stay in place, and where it was, so it can be found
or brought back. Entries are in the database: they outlive a restart.

An entry ends when the drive is back, when it's dismissed, or after
collector.removed_drive_hours. "Back" means registered again and, where it
can be told, attached: a drive just spun down stays registered for a few
seconds until the next scan, and must not count as back; nor may a drive that
is attached ever show as safe to pull.
"""

import json
import logging
import re
import threading
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

from database import db
from drives.connection import bay_facts
from drives.drive_models import DriveState
from settings import cfg
from system_utils import clock

logger = logging.getLogger(__name__)

cfg.register("collector.removed_drive_hours",
    default=24, type="int", label="Keep removed drives' cards",
    section="Collector",
    description="Hours a drive that was removed or disconnected keeps a dimmed card, unless it comes back or "
                "its card is dismissed. 0 shows none.",
    min=0, max=720, restart_required=False,
)

SYSFS = Path("/sys")
_DISK = re.compile(r"sd[a-z]{1,3}")
_ADDRESS = re.compile(r"\d+:\d+:\d+:\d+")


class RemovedDrives:
    def __init__(self, describe: Callable[[DriveState], dict], sysfs: Path = SYSFS):
        self._describe = describe      # a drive as /api/drives serves it
        self._sysfs = sysfs
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}
        # Where each present drive is: a drive that's gone can't be asked.
        self._places: dict[str, dict] = {}

    def load(self) -> None:
        """Read the saved entries; once, after db.init()."""
        with self._lock:
            for guid, text in db.get_removed_drives().items():
                try:
                    self._entries[guid] = json.loads(text)
                except ValueError:
                    logger.warning("unreadable removed-drive entry for %s: dropped", guid)
                    db.delete_removed_drive(guid)

    # --- drives going and coming back ------------------------------------------

    def describe(self, state: DriveState) -> dict:
        """An entry's facts for a drive still attached; take it before detaching."""
        return {"drive": self._describe(state), **self._place(state)}

    def spun_down(self, guid: str, facts: dict, stopped: bool, problems: list[str]) -> None:
        """The drive was detached on purpose. facts: describe()'s, from before."""
        self._add(guid, {**facts, "spun_down": True, "stopped": stopped, "problems": problems})

    def scanned(self, present: list[DriveState], gone: list[DriveState]) -> None:
        """After each scan: the drives registered now, and those it just dropped."""
        for state in present:
            self._places[state.context.guid] = self._place(state)
        self._drop_returned({s.context.guid for s in present})
        for state in gone:
            guid = state.context.guid
            place = self._places.pop(guid, None) or self._place(state)
            with self._lock:
                known = guid in self._entries    # spun down: it already says how it left
            if not known:
                self._add(guid, {"drive": self._describe(state), **place,
                                 "spun_down": False, "stopped": False, "problems": []})

    def _add(self, guid: str, entry: dict) -> None:
        entry = {**entry, "at": clock.now_iso()}
        with self._lock:
            self._entries[guid] = entry
            db.set_removed_drive(guid, json.dumps(entry, default=str))

    def _drop(self, guid: str) -> None:
        """Caller holds self._lock."""
        if self._entries.pop(guid, None) is not None:
            db.delete_removed_drive(guid)

    def _drop_returned(self, registered: set[str]) -> None:
        with self._lock:
            for guid in [g for g in self._entries if g in registered]:
                if self.attached(self._entries[guid]) is not False:
                    self._drop(guid)

    def dismiss(self, guid: str) -> None:
        with self._lock:
            self._drop(guid)

    # --- reading ---------------------------------------------------------------

    def get(self, guid: str) -> dict | None:
        with self._lock:
            return self._entries.get(guid)

    def served(self, registered: set[str]) -> list[dict]:
        """Each entry as /api/drives shows it, oldest first: the drive as last
        seen plus "removed": {at, spun_down, stopped, problems, location,
        returning}. returning: the system has the disk again, but no scan has
        registered it yet. Not to be listed as live drives meanwhile."""
        self._drop_returned(registered)
        cutoff = clock.now() - timedelta(hours=cfg.get("collector.removed_drive_hours"))
        with self._lock:
            for guid in [g for g, e in self._entries.items() if clock.parse(e["at"]) <= cutoff]:
                self._drop(guid)
            entries = sorted(self._entries.values(), key=lambda e: e["at"])
            return [{**e["drive"], "removed": {
                **{k: e.get(k) for k in ("at", "spun_down", "stopped", "problems", "location")},
                "returning": self.attached(e) is True,
            }} for e in entries]

    # --- sysfs -------------------------------------------------------------------

    def attached(self, entry: dict) -> bool | None:
        """Whether the kernel has the disk now; None if there's no way to tell
        (no block device, e.g. behind a RAID controller)."""
        if entry["wwid"]:
            return bool(self.disks_with(entry["wwid"]))
        if entry["address"]:
            return (self._sysfs / "class" / "scsi_disk" / entry["address"]).exists()
        return None

    def disks_with(self, wwid: str) -> list[str]:
        """The sd* disks with this WWID: more than one means several paths."""
        try:
            disks = sorted(p.name for p in (self._sysfs / "block").iterdir())
        except OSError:
            return []
        return [d for d in disks if _DISK.fullmatch(d) and self._wwid(d) == wwid]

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

    def _place(self, state: DriveState) -> dict:
        """Where a drive is: how to recognise it, and the enclosure slot to
        look in (the user's own bay text is in the drive's facts)."""
        disk = state.context.block_device
        facts = bay_facts(disk, self._sysfs)
        slot = facts.get("enclosure_slot") or facts.get("enclosure_slot_name")
        enclosure = " ".join(v for k in ("enclosure_vendor", "enclosure_model") if (v := facts.get(k)))
        return {
            "wwid": self._wwid(disk) if disk else None,
            "address": self._address(disk) if disk else None,
            "location": f"{enclosure} slot {slot}".strip() if slot else None,
        }

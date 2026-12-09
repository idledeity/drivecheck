"""
probes.scan.smartctl_scan — default scan probe.

Runs `smartctl --scan-open` and converts each discovered device into a
DriveDescriptor. One descriptor per device entry; duplicates (e.g. the
same physical drive accessible via two paths) are resolved later by the
collector after the traits probe populates serial numbers.

The scan leaves some disks out: smartctl 7.2 skips every disk behind an HPE
Smart Array (hpsa) controller, even one in HBA mode where each drive is its
own /dev/sdX, because it wants `-d cciss,N` for them. cciss,N numbers drives
across the whole controller, not per device node (/dev/sda -d cciss,1 is a
different drive), so it is no way to reach a given sdX. Instead, any SCSI
disk in /sys/block the scan didn't list is read with `-i -d scsi` and kept
if it answers with a serial number.
"""

import logging
import os

from drives.tools import smartctl
from drives.drive_models import DriveDescriptor

logger = logging.getLogger(__name__)

_SYS_BLOCK = "/sys/block"
# SCSI peripheral device type of a disk (sr CD drives are 5, enclosures 13).
_DIRECT_ACCESS = "0"


def run() -> list[DriveDescriptor]:
    data = smartctl.scan()
    # Real output always carries the "smartctl" block, even with no drives; {}
    # means the call timed out. Raise so the collector keeps its drive list
    # rather than reading a failed scan as "every drive was removed".
    if "smartctl" not in data:
        raise RuntimeError("smartctl --scan-open returned no output (timed out?)")
    descriptors = []
    for dev in data.get("devices", []):
        descriptors.append(DriveDescriptor(
            device_name=dev["name"],
            access_type=dev["type"],
            info_name=dev["info_name"],
        ))
    descriptors += _unscanned_disks({d.device_name for d in descriptors})
    logger.debug("scan found %d device(s)", len(descriptors))
    return descriptors


def _read_attr(name: str, attr: str) -> str | None:
    try:
        with open(os.path.join(_SYS_BLOCK, name, "device", attr)) as f:
            return f.read().strip()
    except OSError:
        return None


def _candidates(scanned: set[str]) -> list[str]:
    """Physical SCSI disks in /sys/block that the scan didn't list.

    Leaves out what isn't a SCSI disk (NVMe namespaces, which the scan lists
    by controller, have no scsi_device; virtual devices have no device link),
    what isn't a disk (CD drives, enclosures), and logical volumes of a RAID
    controller: hpsa gives each LUN a raid_level, "N/A" on a physical drive.
    """
    try:
        names = sorted(os.listdir(_SYS_BLOCK))
    except OSError:
        return []
    found = []
    for name in names:
        if f"/dev/{name}" in scanned:
            continue
        if not os.path.isdir(os.path.join(_SYS_BLOCK, name, "device", "scsi_device")):
            continue
        if _read_attr(name, "type") != _DIRECT_ACCESS:
            continue
        raid_level = _read_attr(name, "raid_level")
        if raid_level is not None and raid_level != "N/A":
            logger.debug("scan fallback: skipping %s, a %s logical volume", name, raid_level)
            continue
        found.append(name)
    return found


def _unscanned_disks(scanned: set[str]) -> list[DriveDescriptor]:
    descriptors = []
    for name in _candidates(scanned):
        device = f"/dev/{name}"
        info = smartctl.info(device, "scsi")
        # As with the scan: no output means smartctl timed out. Raise so a drive
        # that is merely slow to answer isn't read as removed.
        if "smartctl" not in info:
            raise RuntimeError(f"smartctl -i -d scsi {device} returned no output (timed out?)")
        if not info.get("serial_number"):
            logger.debug("scan fallback: %s gave no serial number under -d scsi, skipping", device)
            continue
        # A SATA drive behind a SAS HBA answers SCSI commands through the HBA's
        # translation layer, which reports the vendor as "ATA": read it as SAT,
        # as --scan-open would, so its ATA attributes come through.
        if (info.get("scsi_vendor") or "").strip() == "ATA":
            descriptors.append(DriveDescriptor(device_name=device, access_type="sat",
                                               info_name=f"{device} [SAT]"))
        else:
            descriptors.append(DriveDescriptor(device_name=device, access_type="scsi",
                                               info_name=device))
        logger.debug("scan fallback: added %s as %s", device, descriptors[-1].access_type)
    return descriptors

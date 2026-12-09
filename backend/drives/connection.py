"""
drives.connection — how a drive is connected to this machine, read from sysfs.

Facts only, from the kernel's view of the block device: its SCSI address,
the SCSI host and its driver, and the PCI device (the controller, or the
drive itself for NVMe) with its name and PCIe link. No drive I/O — these are
file reads plus one `lspci` per controller, cached — so they're read when
served rather than collected.

bay_facts() reads where the OS itself knows a drive's bay or slot: an SES
enclosure slot (the kernel's ses driver), a SAS end device's bay identifier
(mpt2sas/mpt3sas), the PCIe slot an NVMe drive sits in, a USB port. Behind a
RAID controller (MegaRAID/PERC, a Smart Array in RAID mode) the firmware
hides the backplane, so nothing shows here; that needs the vendor's
interface as root. A Smart Array in HBA mode (hpsa) passes SES through.
Controller phy/port numbers are deliberately not offered as bays: cabling
decides which port reaches which bay.
"""

import functools
import logging
import re
import shlex
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

SYSFS = Path("/sys")

_PCI_ADDRESS = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
_HCTL = re.compile(r"^\d+:\d+:\d+:\d+$")
_SCSI_HOST = re.compile(r"^host\d+$")
_ATA_PORT = re.compile(r"^ata\d+$")
_SAS_END_DEVICE = re.compile(r"^end_device-[\d:]+$")
_USB_PORT = re.compile(r"^\d+-\d+(\.\d+)*$")
_ENCLOSURE_LINK = "enclosure_device:"
_NO_ENCLOSURE_ID = re.compile(r"^(0x)?0*$")


def connection_facts(block_device: str | None, sysfs: Path = SYSFS) -> dict:
    """What sysfs says about how `block_device` (e.g. "sdb") is attached.
    {} if it has no block device or sysfs doesn't know it."""
    if not block_device:
        return {}
    try:
        device_path = (sysfs / "block" / block_device / "device").resolve(strict=True)
    except OSError:
        return {}

    parts = device_path.parts
    facts: dict = {"device_path": str(device_path.relative_to(sysfs)) if device_path.is_relative_to(sysfs)
                   else str(device_path)}

    if _HCTL.match(parts[-1]):
        facts["scsi_address"] = parts[-1]
    ata_port = next((p for p in reversed(parts) if _ATA_PORT.match(p)), None)
    if ata_port:
        facts["ata_port"] = ata_port   # libata port (onboard SATA / AHCI), e.g. "ata3"
    host = next((p for p in reversed(parts) if _SCSI_HOST.match(p)), None)
    if host:
        facts["scsi_host"] = host
        facts["scsi_host_driver"] = _read(sysfs / "class" / "scsi_host" / host / "proc_name")

    # The PCI function nearest the drive: the HBA / RAID controller / AHCI
    # controller for SCSI-attached drives, the drive itself for NVMe.
    pci = next((p for p in reversed(parts) if _PCI_ADDRESS.match(p)), None)
    if pci:
        pci_dir = sysfs / "bus" / "pci" / "devices" / pci
        facts["pci_address"] = pci
        facts["pci_driver"] = _link_name(pci_dir / "driver")
        facts["pci_name"], facts["pci_subsystem"] = _lspci_names(pci)
        facts["pci_link_speed"] = _read(pci_dir / "current_link_speed")
        facts["pci_link_width"] = _read(pci_dir / "current_link_width")
        facts["pci_max_link_speed"] = _read(pci_dir / "max_link_speed")
        facts["pci_max_link_width"] = _read(pci_dir / "max_link_width")
    return {k: v for k, v in facts.items() if v not in (None, "")}


def bay_facts(block_device: str | None, sysfs: Path = SYSFS) -> dict:
    """Where sysfs says `block_device` sits, from whichever sources exist;
    {} when none do. Keys:
      enclosure_slot_name   the SES element's name, e.g. "SLOT 01" ("3" when the
                            enclosure gives no descriptor text: its index)
      enclosure_slot        the slot number the enclosure reports for it
      enclosure_id          the enclosure's logical id (e.g. "0x500605b0...")
      enclosure_vendor / enclosure_model   the enclosure (SES device)
      enclosure_locate      True if the slot has a locate control (drives.bay_leds)
      sas_bay / sas_enclosure_id   a SAS end device's bay_identifier and
                            enclosure_identifier (mpt3sas), when in an enclosure
      pcie_slot             the PCIe slot name an NVMe drive's function is in
      usb_port              the USB port path, e.g. "2-1.3"
    """
    if not block_device:
        return {}
    try:
        device_dir = (sysfs / "block" / block_device / "device").resolve(strict=True)
    except OSError:
        return {}
    parts = device_dir.parts
    facts: dict = {}

    # SES: the kernel links the drive's SCSI device to its enclosure element.
    element = _enclosure_element(device_dir)
    if element:
        name, component = element
        enclosure = component.parent
        facts["enclosure_slot_name"] = name
        facts["enclosure_slot"] = _read(component / "slot")
        facts["enclosure_id"] = _read(enclosure / "id")
        facts["enclosure_vendor"] = _read(enclosure / "device" / "vendor")
        facts["enclosure_model"] = _read(enclosure / "device" / "model")
        facts["enclosure_locate"] = (component / "locate").exists()

    end_device = next((p for p in reversed(parts) if _SAS_END_DEVICE.match(p)), None)
    if end_device:
        sas_dir = sysfs / "class" / "sas_device" / end_device
        enclosure_id = _read(sas_dir / "enclosure_identifier")
        # Outside an enclosure the driver reports id 0 (bay 0 then means nothing).
        if enclosure_id and not _NO_ENCLOSURE_ID.match(enclosure_id):
            facts["sas_bay"] = _read(sas_dir / "bay_identifier")
            facts["sas_enclosure_id"] = enclosure_id

    pci = next((p for p in reversed(parts) if _PCI_ADDRESS.match(p)), None)
    if pci and _link_name(sysfs / "bus" / "pci" / "devices" / pci / "driver") == "nvme":
        facts["pcie_slot"] = _pci_slot(pci, sysfs)

    usb_port = next((p for p in reversed(parts) if _USB_PORT.match(p)), None)
    if usb_port:
        facts["usb_port"] = usb_port
    return {k: v for k, v in facts.items() if v not in (None, "")}


def enclosure_element(block_device: str | None, sysfs: Path = SYSFS) -> Path | None:
    """The sysfs directory of the SES enclosure element (slot) `block_device`
    sits in, e.g. /sys/devices/.../enclosure/7:0:13:0/ArrayElement0004, or
    None when no enclosure claims it."""
    if not block_device:
        return None
    try:
        device_dir = (sysfs / "block" / block_device / "device").resolve(strict=True)
    except OSError:
        return None
    element = _enclosure_element(device_dir)
    return element[1] if element else None


def _enclosure_element(device_dir: Path) -> tuple[str, Path] | None:
    """(element name, element dir) from the disk's enclosure_device:* link."""
    links = sorted(device_dir.glob(_ENCLOSURE_LINK + "*"))
    if not links:
        return None
    return links[0].name[len(_ENCLOSURE_LINK):], links[0].resolve()


def _pci_slot(pci_address: str, sysfs: Path) -> str | None:
    """The name of the physical PCIe slot holding `pci_address` (e.g.
    "0000:03:00.0"), from /sys/bus/pci/slots/<name>/address ("0000:03:00",
    no function), or None when the platform doesn't describe its slots."""
    device = pci_address.rsplit(".", 1)[0]
    try:
        slots = sorted((sysfs / "bus" / "pci" / "slots").iterdir())
    except OSError:
        return None
    for slot in slots:
        if _read(slot / "address") == device:
            return slot.name
    return None


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _link_name(path: Path) -> str | None:
    try:
        return path.resolve(strict=True).name
    except OSError:
        return None


@functools.lru_cache(maxsize=32)
def _lspci_names(pci_address: str) -> tuple[str | None, str | None]:
    """(chip, card) names for a PCI address from `lspci -mm`; (None, None) if
    lspci is missing or doesn't know it."""
    try:
        result = subprocess.run(["lspci", "-mm", "-s", pci_address],
                                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.debug("lspci failed for %s: %s", pci_address, e)
        return None, None
    return parse_lspci_mm(result.stdout)


def parse_lspci_mm(output: str) -> tuple[str | None, str | None]:
    """From one `lspci -mm` line, "vendor device" (the chip) and "subsystem
    vendor subsystem device" (the card it's on, often the more recognisable
    name), e.g. from
      00:10.0 "RAID bus controller" "Broadcom / LSI" "MegaRAID SAS 2008 [Falcon]" -r03 -p00 "Dell" "PERC H310 Mini Monolithics"
    ("Broadcom / LSI MegaRAID SAS 2008 [Falcon]", "Dell PERC H310 Mini Monolithics").
    Fields: slot, class, vendor, device, then -r/-p options, then the
    subsystem pair (empty strings when it has none)."""
    line = output.strip().splitlines()[0] if output.strip() else ""
    try:
        values = [f for f in shlex.split(line) if not f.startswith("-")]
    except ValueError:
        return None, None
    if len(values) < 4:
        return None, None
    chip = f"{values[2]} {values[3]}".strip() or None
    sub = " ".join(v for v in values[4:6] if v).strip() or None
    return chip, sub

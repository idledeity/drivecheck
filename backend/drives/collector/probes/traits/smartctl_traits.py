"""
probes.traits.smartctl_traits — traits probe backed by smartctl -i.

Accepts a DriveDescriptor, queries the drive for static identity fields,
and returns a populated DriveTraits. Stable data — serial, model, capacity,
type, form factor, rpm, bus — that the collector caches in DriveContext and
re-uses across polls rather than re-querying every time.
"""

import logging

import drives.manufacturer as mfr_db
from drives.catalog import lookup_drive_model
from drives.tools import smartctl
from drives.drive_models import DriveDescriptor, DriveTraits, DriveType

logger = logging.getLogger(__name__)


def run(descriptor: DriveDescriptor) -> DriveTraits:
    """Query a drive's static identity via smartctl -i and return its traits."""
    data = smartctl.info(descriptor.device_name, descriptor.access_type)

    rotation_rate = data.get("rotation_rate")

    # Resolve manufacturer. SCSI/SAS drives expose a vendor string directly;
    # SATA/NVMe drives carry an OUI in their WWN that maps to an IEEE name.
    scsi_vendor = data.get("scsi_vendor")
    if scsi_vendor:
        mfr = mfr_db.from_ieee_name(scsi_vendor) or mfr_db.from_name(scsi_vendor)
    else:
        mfr = mfr_db.from_oui(data.get("wwn", {}).get("oui"))

    raw_model  = data.get("model_name") or data.get("scsi_product")
    model_info = lookup_drive_model(raw_model)

    # model_family from smartctl db wins; drive_models.json fills the gap
    model_family = data.get("model_family") or (model_info or {}).get("family")
    # Strip redundant manufacturer prefix ("Seagate Exos X16" → "Exos X16")
    if model_family and mfr and model_family.lower().startswith(mfr.name.lower()):
        model_family = model_family[len(mfr.name):].strip()

    traits = DriveTraits(
        serial=data.get("serial_number"),
        model=model_family or raw_model,
        manufacturer=mfr.name if mfr else scsi_vendor,
        manufacturer_short=mfr.short if mfr else scsi_vendor,
        white_label=(model_info or {}).get("white_label"),
        capacity_bytes=data.get("user_capacity", {}).get("bytes"),
        drive_type=_infer_drive_type(data),
        form_factor=data.get("form_factor", {}).get("name"),
        rpm=rotation_rate if rotation_rate and rotation_rate > 0 else None,
        bus=_parse_bus(data),
        logical_block_size=data.get("logical_block_size"),
        # The whole -i output, for Drive Info (analysis.drive_info). {} on a
        # timeout: nothing to keep, and the merge keeps the previous read's.
        extras={"smartctl_info": data} if data else {},
    )
    logger.debug(
        "traits for %s: serial=%s model=%s type=%s",
        descriptor.info_name, traits.serial, traits.model, traits.drive_type,
    )
    return traits


def _infer_drive_type(data: dict) -> DriveType:
    """Infer DriveType from the protocol smartctl spoke to the drive, and rotation_rate.

    The protocol, not just the device type: a SAS drive behind a MegaRAID
    controller has type "megaraid,5", which doesn't say what the drive is."""
    device = data.get("device", {})
    device_type = device.get("type", "").lower()
    protocol = device.get("protocol", "").upper()
    rotation_rate = data.get("rotation_rate")

    if protocol == "NVME" or "nvme" in device_type:
        return DriveType.NVME
    if protocol == "SCSI" or "scsi" in device_type or "sas" in device_type:
        return DriveType.SAS
    # ATA / SAT / unknown — use rotation_rate to distinguish HDD vs SSD
    if rotation_rate is not None:
        return DriveType.HDD if rotation_rate > 0 else DriveType.SSD
    return DriveType.UNKNOWN


def _parse_bus(data: dict) -> str | None:
    """Return a human-readable bus string, e.g. "SATA III · 6.0 Gb/s" or "NVMe"."""
    # SATA: interface_speed.current.string → e.g. "6.0 Gb/s"
    speed_str = (
        data.get("interface_speed", {})
            .get("current", {})
            .get("string")
    )
    if speed_str:
        # Map speed string to SATA generation label
        gen_map = {"1.5 Gb/s": "SATA I", "3.0 Gb/s": "SATA II", "6.0 Gb/s": "SATA III"}
        gen = gen_map.get(speed_str, "SATA")
        return f"{gen} · {speed_str}"

    # SAS: use transport protocol name for an accurate label ("SAS (SPL-4)" etc.)
    sas_transport = data.get("scsi_transport_protocol", {}).get("name")
    if sas_transport:
        return sas_transport

    # NVMe / other: fall back to protocol field
    protocol = data.get("device", {}).get("protocol")
    return protocol or None


if __name__ == "__main__":
    from dataclasses import asdict
    from drives.collector.probes.scan.smartctl_scan import run as scan_drives

    for descriptor in scan_drives():
        print(f"\n{descriptor.info_name}")
        traits = run(descriptor)
        for key, value in asdict(traits).items():
            print(f"  {key}: {value}")

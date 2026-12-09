"""
probes.vitals.smartctl_vitals — fallback temperature via smartctl.

The vitals channel's last temperature source, for drives no earlier probe
(hwmon, scsi_temp) read. Deliberately narrow: only extracts
temperature.current. Full SMART-attribute mapping stays the telemetry
channel's job (probes.telemetry.smartctl_telemetry).

ATA drives are asked for SCT status alone (`-l scttempsts`: 3 commands
against `-A`'s 4-6); one whose reply has no temperature (no SCT) is
remembered and read with `-A` from then on. Every other drive gets `-A`.
"""

import logging
import threading

from drives.tools import smartctl
from drives.drive_models import DriveState, DriveVitals

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_no_sct: set[str] = set()   # drive GUIDs whose SCT status gave no temperature


def _is_ata(access_type: str) -> bool:
    return access_type == "ata" or access_type.startswith("sat")


def run(vitals: DriveVitals, state: DriveState) -> DriveVitals:
    """Fill in temp/temp_source via smartctl, if no earlier probe provided one."""
    if vitals.temp is not None:
        return vitals

    descriptor = state.context.descriptor
    guid = state.context.guid
    with _lock:
        try_sct = _is_ata(descriptor.access_type) and guid not in _no_sct
    if try_sct:
        data = smartctl.sct_temperature(descriptor.device_name, descriptor.access_type)
        # {} is a timeout: says nothing about SCT, and -A would likely time out too.
        if data and data.get("temperature", {}).get("current") is None:
            with _lock:
                _no_sct.add(guid)
            logger.info("%s gave no SCT temperature; reading it with smartctl -A", descriptor.info_name)
            data = smartctl.attributes_only(descriptor.device_name, descriptor.access_type)
    else:
        data = smartctl.attributes_only(descriptor.device_name, descriptor.access_type)
    temp = data.get("temperature", {}).get("current")
    if temp is not None:
        vitals.temp = temp
        vitals.temp_source = "smartctl"
        logger.debug("fallback smartctl temp for %s: %dC", descriptor.info_name, temp)
    return vitals


if __name__ == "__main__":
    import uuid
    from system_utils import clock

    from drives.collector.probes.scan.smartctl_scan import run as scan_drives
    from drives.collector.probes.traits.smartctl_traits import run as fetch_traits
    from drives.drive_models import DriveContext

    for descriptor in scan_drives():
        traits = fetch_traits(descriptor)
        context = DriveContext(guid=str(uuid.uuid4()), descriptor=descriptor, traits=traits)
        state = DriveState(context=context, traits=traits)
        vitals = run(DriveVitals(captured_at=clock.now()), state)
        print(f"{descriptor.info_name}: temp={vitals.temp} source={vitals.temp_source}")

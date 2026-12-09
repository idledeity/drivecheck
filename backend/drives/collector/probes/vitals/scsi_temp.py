"""
probes.vitals.scsi_temp — SAS/SCSI drive temperature from the Temperature log page.

One LOG SENSE per read (drives.tools.scsi_temp), against the ~14 commands
`smartctl -A` sends a SAS drive. Runs for drives smartctl addresses as
`-d scsi` at a /dev/sd* name, when no earlier probe found a temperature.
Leaves vitals alone otherwise, so smartctl_vitals after it still covers:
  - every drive, while the helper isn't installed (sudo refuses it; asked
    again every _RECHECK_S, so installing it needs no restart);
  - a drive whose page 0x0D gives no temperature (remembered per drive, not
    asked again until restart).
"""

import logging
import threading
import time

from drives.drive_models import DriveState, DriveVitals
from drives.tools import scsi_temp

logger = logging.getLogger(__name__)

_RECHECK_S = 600

_lock = threading.Lock()
_unavailable_until = 0.0
_no_page: set[str] = set()   # drive GUIDs whose page 0x0D gave no temperature


def run(vitals: DriveVitals, state: DriveState) -> DriveVitals:
    """Fill in temp/temp_source from the drive's Temperature log page, if
    nothing earlier in the chain did."""
    global _unavailable_until
    if vitals.temp is not None:
        return vitals
    descriptor = state.context.descriptor
    guid = state.context.guid
    if descriptor.access_type != "scsi" or not scsi_temp.handles(descriptor.device_name):
        return vitals
    with _lock:
        if guid in _no_page or time.monotonic() < _unavailable_until:
            return vitals

    try:
        temp = scsi_temp.read_temperature(descriptor.device_name)
    except scsi_temp.HelperUnavailable as e:
        with _lock:
            if time.monotonic() >= _unavailable_until:
                logger.info("SCSI temperature helper unavailable (%s); using smartctl. "
                            "Install it with scripts/install-scsi-temp.sh.", e)
            _unavailable_until = time.monotonic() + _RECHECK_S
        return vitals

    if temp is None:
        with _lock:
            _no_page.add(guid)
        logger.info("%s gave no temperature on log page 0x0D; using smartctl for it", descriptor.info_name)
        return vitals
    vitals.temp = temp
    vitals.temp_source = "scsi_log"
    logger.debug("scsi log temp for %s: %dC", descriptor.info_name, temp)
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

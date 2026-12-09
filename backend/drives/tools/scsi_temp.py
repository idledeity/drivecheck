"""
drives.tools.scsi_temp — a SAS/SCSI drive's temperature from one LOG SENSE.

`smartctl -A` on a SAS drive sends ~14 SCSI commands (inquiry, VPD pages,
capacity, several log pages) to report one temperature. The Temperature log
page (0x0D) alone has it. Reading that page needs root, so this runs a
root-owned helper through sudo, installed by scripts/install-scsi-temp.sh:

    /usr/local/sbin/drivecheck-scsi-temp /dev/sdX

The helper takes only a /dev/sd* block device and runs
`sg_logs --page=0xd --maxlen=64 -xx --readonly --raw` on it (no INQUIRY, no
length probe), printing the page in binary.
"""

import logging
import re
import subprocess

from drives.tools.timeout import get_timeout

logger = logging.getLogger(__name__)

HELPER = "/usr/local/sbin/drivecheck-scsi-temp"

# The helper's own check, repeated so a bad name never reaches sudo.
_DEVICE = re.compile(r"/dev/sd[a-z]{1,3}")

_TEMPERATURE_PAGE = 0x0D
_CURRENT_TEMPERATURE = 0x0000   # parameter code; SPC: byte 5 is °C, 0xFF = not available


class HelperUnavailable(Exception):
    """sudo refused the helper (not installed, or no sudoers rule for it)."""


def handles(device_name: str) -> bool:
    """Whether the helper accepts this device name."""
    return _DEVICE.fullmatch(device_name) is not None


def read_temperature(device_name: str) -> int | None:
    """The drive's current temperature in °C, or None when it doesn't report
    one on page 0x0D (unsupported page, or "not available").

    Raises HelperUnavailable if sudo won't run the helper, and ValueError for
    a device name the helper wouldn't take."""
    if not handles(device_name):
        raise ValueError(f"not a /dev/sd* device: {device_name}")
    try:
        result = subprocess.run(
            ["sudo", "-n", HELPER, device_name],
            capture_output=True,
            timeout=get_timeout(),
        )
    except subprocess.TimeoutExpired:
        logger.warning("%s timed out on %s", HELPER, device_name)
        return None
    if result.returncode != 0:
        stderr = result.stderr.decode(errors="replace").strip()
        # sudo's own refusals start "sudo:"; sg_logs' failures (e.g. the page
        # isn't supported) don't.
        if stderr.startswith("sudo:"):
            raise HelperUnavailable(stderr)
        logger.debug("%s %s failed (%d): %s", HELPER, device_name, result.returncode, stderr)
        return None
    return parse_temperature_page(result.stdout)


def parse_temperature_page(page: bytes) -> int | None:
    """Current temperature from a raw Temperature log page, or None if the
    page isn't one or doesn't report it."""
    if len(page) < 4 or page[0] & 0x3F != _TEMPERATURE_PAGE:
        return None
    end = min(len(page), 4 + int.from_bytes(page[2:4], "big"))
    pos = 4
    while pos + 4 <= end:
        code = int.from_bytes(page[pos:pos + 2], "big")
        length = page[pos + 3]
        value = page[pos + 4:pos + 4 + length]
        if code == _CURRENT_TEMPERATURE:
            return value[1] if len(value) >= 2 and value[1] != 0xFF else None
        pos += 4 + length
    return None

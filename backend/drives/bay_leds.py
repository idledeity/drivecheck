"""
drives.bay_leds — a bay's own locate and fault LEDs, through the kernel's SES
driver.

When a drive sits in an SES enclosure (a backplane with an expander, on a
plain HBA), the kernel links it to its slot's element
(drives.connection.enclosure_element), which has `locate` and `fault` files:
reading one asks the enclosure whether that LED is requested on, writing 1 or
0 requests it on or off. Each read or write is one SES command to the
enclosure (a few ms), never drive I/O.

The files are root's. scripts/install-bay-leds.sh installs a udev rule that
gives them to the drivecheck group whenever an enclosure appears, so
drivecheck writes them as itself: no sudo, nothing but these two LEDs.

The LEDs belong to the slot, not the drive: one left on stays on for the next
drive put in that bay. Behind a RAID controller (MegaRAID, a Smart Array in
RAID mode) there is no element, so no bay LEDs.

  locate  "find me": the bay's identify light (often blue, or a blink).
  fault   "replace me": the bay's fault light (often solid amber). Only ever
          set by the user.
"""

import logging
import os
from pathlib import Path

from drives.connection import SYSFS, enclosure_element

logger = logging.getLogger(__name__)

LEDS = ("locate", "fault")

SETUP_HINT = "Run scripts/install-bay-leds.sh once to let DriveCheck set bay LEDs."


class BayLedError(Exception):
    """An LED couldn't be set; the message is for the user."""


def bay_leds(block_device: str | None, sysfs: Path = SYSFS) -> dict | None:
    """The bay's LEDs for `block_device`: {"locate": bool | None, "fault":
    bool | None, "writable": bool}, None when it isn't in an enclosure slot
    with any. An LED is None when the slot has no control for it or the
    enclosure didn't answer; writable is whether drivecheck may set them
    (the udev rule's group permission)."""
    element = enclosure_element(block_device, sysfs)
    if element is None:
        return None
    present = [led for led in LEDS if (element / led).exists()]
    if not present:
        return None
    state: dict = {led: _read_led(element / led) if led in present else None for led in LEDS}
    state["writable"] = all(os.access(element / led, os.W_OK) for led in present)
    return state


def set_bay_led(block_device: str | None, led: str, on: bool, sysfs: Path = SYSFS) -> dict:
    """Request a bay LED on or off; the bay's LEDs after. Raises BayLedError
    when the drive has no bay LED, drivecheck may not set it, or the
    enclosure refuses."""
    if led not in LEDS:
        raise ValueError(f"unknown LED {led!r}")
    element = enclosure_element(block_device, sysfs)
    if element is None or not (element / led).exists():
        raise BayLedError("This drive's bay has no LED DriveCheck can reach (it isn't in an SES enclosure slot).")
    try:
        (element / led).write_text("1" if on else "0")
    except PermissionError:
        raise BayLedError(f"DriveCheck isn't allowed to set this bay's LEDs. {SETUP_HINT}") from None
    except OSError as e:
        logger.warning("bay %s LED %s failed for %s: %s", led, "on" if on else "off", block_device, e)
        raise BayLedError(f"The enclosure refused: {e.strerror or e}.") from None
    logger.info("bay %s LED %s: %s (%s)", led, "on" if on else "off", block_device, element.name)
    return bay_leds(block_device, sysfs) or {}


def _read_led(path: Path) -> bool | None:
    try:
        return path.read_text().strip() not in ("", "0")
    except OSError:
        return None

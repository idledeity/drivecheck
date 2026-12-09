"""
drives.ata_endurance — How much of its rated endurance a SATA SSD has used,
from one smartctl -j read: the SATA counterpart of NVMe's percentage_used.

Sources, in order:
  1. Device statistics, Solid State Device Statistics page: "Percentage Used
     Endurance Indicator". Standard (ACS-3), the same measure as NVMe's
     percentage_used, so it's used whenever the drive reports it. smartctl
     reads it with -x or -l devstat.
  2. Otherwise vendor attributes whose name, as smartctl's drive database
     gives it, says they count remaining life in their normalized value (or,
     for one, life used in its raw value). Only used if every such attribute
     agrees to within a point: if they don't, which one is right isn't known,
     so nothing is reported rather than a guess.

Not used: 177 Wear_Leveling_Count. On Samsung drives its normalized value is
the life remaining, but other drives give the same name to an attribute
that isn't (seen: an EDILOCA EN206 showing 100 while its device statistics
report 43% used).
"""

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_DEVSTAT_PAGE = 7
_DEVSTAT_NAME = "Percentage Used Endurance Indicator"

# Attribute names whose normalized value (1–100) is the life remaining.
_REMAINING_IN_VALUE = {"SSD_Life_Left", "Percent_Lifetime_Remain", "Remaining_Lifetime_Perc",
                       "Media_Wearout_Indicator"}
# Attribute names whose raw value is the life used, in percent.
_USED_IN_RAW = {"Percent_Lifetime_Used"}

# How far apart two attributes may be and still count as agreeing: vendors
# round the same reading differently.
_AGREE_WITHIN = 1


@dataclass(frozen=True)
class EnduranceUsed:
    percent: int                    # of rated endurance used; may pass 100
    source: str                     # where it came from, display-ready
    attribute_id: int | None = None  # the attribute it came from, if one did


def endurance_used(data: dict) -> EnduranceUsed | None:
    """The drive's rated endurance used, or None if the read doesn't say
    (a hard disk, a read without device statistics from a drive with no
    recognized attribute, or attributes that disagree)."""
    return _from_device_statistics(data) or _from_attributes(data)


def _from_device_statistics(data: dict) -> EnduranceUsed | None:
    for page in data.get("ata_device_statistics", {}).get("pages", []):
        if page.get("number") != _DEVSTAT_PAGE:
            continue
        for entry in page.get("table", []):
            if entry.get("name") == _DEVSTAT_NAME and entry.get("flags", {}).get("valid", True) \
                    and isinstance(entry.get("value"), int):
                return EnduranceUsed(entry["value"], f"Device statistics: {_DEVSTAT_NAME}")
    return None


def _from_attributes(data: dict) -> EnduranceUsed | None:
    found: list[EnduranceUsed] = []
    for entry in data.get("ata_smart_attributes", {}).get("table", []):
        name, attr_id = entry.get("name"), entry.get("id")
        if name in _REMAINING_IN_VALUE:
            value = entry.get("value")
            # A normalized value past 100 isn't a percentage (some drives
            # start at 200 or 253).
            if not isinstance(value, int) or not 0 <= value <= 100:
                continue
            used = 100 - value
        elif name in _USED_IN_RAW:
            used = entry.get("raw", {}).get("value")
            if not isinstance(used, int) or used < 0:
                continue
        else:
            continue
        found.append(EnduranceUsed(used, f"ATA {attr_id} {name}", attr_id))
    if not found:
        return None
    if max(f.percent for f in found) - min(f.percent for f in found) > _AGREE_WITHIN:
        logger.debug("endurance attributes disagree, not reported: %s",
                     ", ".join(f"{f.source}={f.percent}%" for f in found))
        return None
    # The most worn of them, as the more cautious reading.
    return max(found, key=lambda f: f.percent)

"""
analysis.partition_types — friendly names for partition table type codes: GPT
type GUIDs (lowercase, as storage_stack keeps them) and MBR type bytes as udev
writes them ("0x83", "0x7": no zero padding).

The names come from util-linux's own tables, listed by `sfdisk -T` (the same
ones lsblk's PARTTYPENAME uses), read once per run: they update with the OS
rather than being ours to keep. sfdisk only lists its tables here; it opens no
disk. A code neither it nor _MISSING names shows as itself.
"""

import functools
import logging
import shutil
import subprocess

logger = logging.getLogger(__name__)

# sfdisk lives in sbin, which an unprivileged user's PATH usually leaves out.
_SFDISK_PATH = "/usr/sbin:/sbin:/usr/bin:/bin"

# Types util-linux doesn't name (as of 2.41), from gdisk's table.
_MISSING = {
    "ca7d7ccb-63ed-4c53-861c-1742536059cc": "Linux LUKS",
}

# An MBR extended partition only holds the logical partitions (5 and up): the
# kernel gives it a 1 KiB node, and its real extent is theirs.
_MBR_EXTENDED = {0x05, 0x0f, 0x85}


def partition_type_name(code: str | None) -> str | None:
    if code is None:
        return None
    mbr = _mbr_byte(code)
    if mbr is not None:
        return _tables()[1].get(mbr) or code
    return _tables()[0].get(code) or _MISSING.get(code) or code


def is_mbr_extended(code: str | None) -> bool:
    return _mbr_byte(code) in _MBR_EXTENDED


def parse_sfdisk_types(text: str, *, mbr: bool) -> dict:
    """`sfdisk --label gpt|dos -T` output ("Id  Name", then "<id>  <name>"
    lines) as {lowercase GUID: name} or {MBR byte: name}."""
    names: dict = {}
    for line in text.splitlines()[1:]:  # skip the header
        code, _, name = line.strip().partition(" ")
        name = name.strip()
        if not code or not name:
            continue
        if mbr:
            try:
                names.setdefault(int(code, 16), name)
            except ValueError:
                continue
        else:
            names.setdefault(code.lower(), name)
    return names


@functools.cache
def _tables() -> tuple[dict[str, str], dict[int, str]]:
    """(GPT names, MBR names) from sfdisk; empty if it can't be run."""
    sfdisk = shutil.which("sfdisk", path=_SFDISK_PATH)
    if sfdisk is None:
        logger.warning("sfdisk not found: partition types show as codes")
        return {}, {}
    tables = []
    for label in ("gpt", "dos"):
        try:
            out = subprocess.run([sfdisk, "--label", label, "-T"], capture_output=True, text=True,
                                 timeout=10, check=True).stdout
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning("sfdisk --label %s -T failed (%s): partition types show as codes", label, e)
            out = ""
        tables.append(parse_sfdisk_types(out, mbr=label == "dos"))
    return tables[0], tables[1]


def _mbr_byte(code: str | None) -> int | None:
    if not code or not code.startswith("0x"):
        return None
    try:
        return int(code, 16)
    except ValueError:
        return None

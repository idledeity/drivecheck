"""
drives.storage_stack — what sits on a drive's block device and what holds it.

Reads facts only, from files the kernel and udev keep, with no subprocess and no
root, so it's cheap enough for every vitals poll:

  /sys/class/block/<dev>/[<part>/]dev, size, start, partition, holders/, device/{vendor,model}
  /run/udev/data/b<major>:<minor>   udev's blkid results (E:ID_FS_TYPE=… lines)
  /proc/self/mountinfo, /proc/swaps, /proc/spl/kstat/zfs/<pool>/
  /sys/fs/btrfs/<uuid>/devices/     devices of mounted btrfs filesystems

Two facts come from the drive itself: an LVM PV's volume group lives only in
the PV's own metadata (first 8 KiB), and a btrfs filesystem's device count only
in its superblock (4 KiB at 64 KiB). Those reads are cached by signature uuid,
so the periodic read touches each one once per run — never repeatedly, which
would load a parked drive's heads. A check_exclusive read always re-reads.

analysis.storage_membership judges the result (in use / array member / data).
The collector reads it each vitals poll for display; the job API and job start
read it fresh, with check_exclusive, right before anything destructive.
"""

import errno
import fcntl
import logging
import os
import re
import struct
import threading
from pathlib import Path

from drives.drive_models import StorageFacts, StorageHolder, StorageNode
from system_utils import clock

logger = logging.getLogger(__name__)

SYS_ROOT = Path("/sys")
UDEV_ROOT = Path("/run/udev/data")
PROC_ROOT = Path("/proc")


def read_storage_facts(
    block_device: str,
    *,
    check_exclusive: bool = False,
    sys_root: Path = SYS_ROOT,
    udev_root: Path = UDEV_ROOT,
    proc_root: Path = PROC_ROOT,
    dev_root: Path = Path("/dev"),
) -> StorageFacts:
    """Read the storage facts for a kernel block device name ("sdi", "nvme0n1").

    Missing files read as unknown, never as an error: a node with no udev
    record has no signature fields. check_exclusive also opens the disk O_EXCL
    and closes it straight away (exclusive_busy) — a check, not a claim.
    """
    disk_dir = sys_root / "class" / "block" / block_device
    mounted = _mounted_devices(proc_root)
    swaps = _swap_devices(proc_root)

    nodes = [_read_node(disk_dir, block_device, False, sys_root, udev_root, mounted, swaps)]
    for part_dir in sorted(_partition_dirs(disk_dir), key=lambda p: _natural_key(p.name)):
        nodes.append(_read_node(part_dir, part_dir.name, True, sys_root, udev_root, mounted, swaps))
    for node in nodes:
        if node.fs_type == "LVM2_member" and node.fs_uuid:
            vg = _cached_disk_read(dev_root / node.name, node.fs_uuid, _read_lvm_vg, fresh=check_exclusive)
            if vg is not None:
                node.lvm_vg_name, node.lvm_vg_uuid = vg
        elif node.fs_type == "btrfs" and node.fs_uuid:
            node.btrfs_num_devices = _cached_disk_read(
                dev_root / node.name, node.fs_uuid, _read_btrfs_num_devices, fresh=check_exclusive)

    disk_dev = _read(disk_dir / "dev")
    disk_props = _udev_properties(udev_root / f"b{disk_dev}") if disk_dev else {}
    return StorageFacts(
        read_at=clock.now(),
        nodes=nodes,
        part_table_type=disk_props.get("ID_PART_TABLE_TYPE"),
        disk_udev_known=bool(disk_props),
        imported_zfs_pools=_imported_zfs_pools(proc_root),
        active_lvm_vg_uuids=_active_lvm_vg_uuids(sys_root),
        scsi_vendor=_read(disk_dir / "device" / "vendor"),
        scsi_model=_read(disk_dir / "device" / "model"),
        exclusive_busy=_exclusive_busy(dev_root / block_device) if check_exclusive else None,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _read_node(node_dir: Path, name: str, is_partition: bool, sys_root: Path, udev_root: Path,
               mounted: dict[str, list[str]], swaps: set[str]) -> StorageNode:
    dev = _read(node_dir / "dev")  # "8:129"
    props = _udev_properties(udev_root / f"b{dev}") if dev else {}
    part_type = props.get("ID_PART_ENTRY_TYPE")
    fs_uuid = props.get("ID_FS_UUID") or None
    mountpoints = (mounted.get(dev, []) if dev else []) + mounted.get(f"/dev/{name}", [])
    return StorageNode(
        name=name,
        is_partition=is_partition,
        size_bytes=_sectors(node_dir / "size"),
        start_bytes=_sectors(node_dir / "start") if is_partition else None,
        part_number=_int(node_dir / "partition") if is_partition else None,
        fs_type=props.get("ID_FS_TYPE") or None,
        fs_usage=props.get("ID_FS_USAGE") or None,
        fs_version=props.get("ID_FS_VERSION") or None,
        fs_label=props.get("ID_FS_LABEL") or None,
        fs_uuid=fs_uuid,
        part_type=part_type.lower() if part_type else None,
        part_name=props.get("ID_PART_ENTRY_NAME") or None,
        part_uuid=props.get("ID_PART_ENTRY_UUID") or None,
        holders=[_read_holder(sys_root, h) for h in _list_names(node_dir / "holders")],
        mountpoints=list(dict.fromkeys(mountpoints)),
        is_swap=f"/dev/{name}" in swaps,
        in_mounted_btrfs=(props.get("ID_FS_TYPE") == "btrfs" and fs_uuid is not None
                          and (sys_root / "fs" / "btrfs" / fs_uuid / "devices" / name).exists()),
    )


def _read_holder(sys_root: Path, name: str) -> StorageHolder:
    holder_dir = sys_root / "class" / "block" / name
    return StorageHolder(
        name=name,
        dm_name=_read(holder_dir / "dm" / "name"),
        dm_uuid=_read(holder_dir / "dm" / "uuid"),
        md_level=_read(holder_dir / "md" / "level"),
        md_array_state=_read(holder_dir / "md" / "array_state"),
    )


def _partition_dirs(disk_dir: Path) -> list[Path]:
    """A disk's partitions: the subdirectories of its sysfs node that have a
    `partition` file (sdi/sdi1, nvme0n1/nvme0n1p1)."""
    try:
        return [p for p in disk_dir.iterdir() if (p / "partition").is_file()]
    except OSError:
        return []


def _udev_properties(path: Path) -> dict[str, str]:
    """The E:KEY=VALUE properties from a udev database record."""
    props: dict[str, str] = {}
    text = _read(path, strip=False)
    for line in (text or "").splitlines():
        if line.startswith("E:") and "=" in line:
            key, _, value = line[2:].partition("=")
            props[key] = value
    return props


def _mounted_devices(proc_root: Path) -> dict[str, list[str]]:
    """Mount points keyed both by device number ("8:1") and by mount source
    ("/dev/sdb4"), from mountinfo — exact, unlike matching /proc/mounts by a
    /dev path prefix (sdb would match sdba1). The source covers filesystems
    whose mountinfo device number is anonymous (btrfs: "0:44")."""
    result: dict[str, list[str]] = {}
    for line in (_read(proc_root / "self" / "mountinfo", strip=False) or "").splitlines():
        fields = line.split(" ")
        if len(fields) <= 4:
            continue
        mountpoint = _unescape_mount(fields[4])
        result.setdefault(fields[2], []).append(mountpoint)
        if "-" in fields[5:]:
            after = fields[fields.index("-", 5) + 1:]  # fstype, source, super options
            if len(after) > 1 and after[1].startswith("/dev/"):
                result.setdefault(_unescape_mount(after[1]), []).append(mountpoint)
    return result


def _unescape_mount(path: str) -> str:
    """mountinfo octal-escapes space, tab, newline and backslash ("\\040")."""
    for code, char in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
        path = path.replace(code, char)
    return path


def _swap_devices(proc_root: Path) -> set[str]:
    lines = (_read(proc_root / "swaps", strip=False) or "").splitlines()[1:]  # skip the header
    return {line.split()[0] for line in lines if line.strip()}


def _imported_zfs_pools(proc_root: Path) -> list[str] | None:
    """Imported pools: the directories under /proc/spl/kstat/zfs (alongside
    plain stat files). None when the ZFS module isn't loaded."""
    zfs_dir = proc_root / "spl" / "kstat" / "zfs"
    try:
        return sorted(p.name for p in zfs_dir.iterdir() if p.is_dir())
    except OSError:
        return None


def _active_lvm_vg_uuids(sys_root: Path) -> list[str]:
    """VGs with an active LV: device-mapper uuids are "LVM-" + VG uuid + LV
    uuid, 32 characters each, without dashes."""
    uuids = set()
    for name in _list_names(sys_root / "class" / "block"):
        if name.startswith("dm-"):
            dm_uuid = _read(sys_root / "class" / "block" / name / "dm" / "uuid") or ""
            if dm_uuid.startswith("LVM-") and len(dm_uuid) >= 36:
                uuids.add(dm_uuid[4:36])
    return sorted(uuids)


_DISK_CACHE: dict[tuple[str, str, str], object] = {}
_DISK_CACHE_LOCK = threading.Lock()


def _cached_disk_read(device: Path, signature_uuid: str, reader, fresh: bool):
    """reader(open file) for the node at device, cached by (device, reader,
    signature uuid): a new signature on the node is a new key. None if the
    device can't be read."""
    key = (str(device), reader.__name__, signature_uuid)
    with _DISK_CACHE_LOCK:
        if not fresh and key in _DISK_CACHE:
            return _DISK_CACHE[key]
    try:
        with open(device, "rb") as f:
            value = reader(f)
    except OSError as e:
        logger.debug("%s of %s: %s", reader.__name__, device, e.strerror)
        value = None
    with _DISK_CACHE_LOCK:
        _DISK_CACHE[key] = value
    return value


def _read_lvm_vg(f) -> tuple[str, str] | None:
    return parse_lvm_vg(f.read(_LVM_READ_BYTES), f)


def _read_btrfs_num_devices(f) -> int | None:
    f.seek(_BTRFS_SUPER_OFFSET)
    return parse_btrfs_num_devices(f.read(4096))


_BTRFS_SUPER_OFFSET = 0x10000


def parse_btrfs_num_devices(superblock: bytes) -> int | None:
    """num_devices from the primary btrfs superblock (the 4 KiB at 64 KiB):
    magic "_BHRfS_M" at 0x40, num_devices (u64) at 0x88. None if not btrfs."""
    if len(superblock) < 0x90 or superblock[0x40:0x48] != b"_BHRfS_M":
        return None
    return struct.unpack_from("<Q", superblock, 0x88)[0]


_LVM_READ_BYTES = 8192
_LVM_MDA_MAGIC = b" LVM2 x[5A%r0N*>"
_VG_HEADER_RE = re.compile(rb'^([A-Za-z0-9+_.-]+) \{\n\s*id = "([A-Za-z0-9-]+)"', re.M)


def parse_lvm_vg(head: bytes, f=None) -> tuple[str, str] | None:
    """The VG an LVM2 PV belongs to, from the PV's first bytes: the label
    (LABELONE in one of the first 4 sectors) points at the metadata area,
    whose header points at the current metadata text, which opens with
    "<vg name> {\nid = \"<uuid>\"". f, if given, reads text past `head`.
    None for an orphan PV (no metadata) or anything unparseable."""
    for sector in range(4):
        base = sector * 512
        if head[base:base + 8] == b"LABELONE" and head[base + 24:base + 32] == b"LVM2 001":
            break
    else:
        return None
    pv = base + struct.unpack_from("<I", head, base + 20)[0]
    pos = pv + 32 + 8                       # PV uuid, device size
    for _ in range(2):                      # data areas, then metadata areas, each 0,0-terminated
        areas = []
        while pos + 16 <= len(head):
            offset, size = struct.unpack_from("<QQ", head, pos)
            pos += 16
            if offset == 0 and size == 0:
                break
            areas.append((offset, size))
    if not areas:
        return None
    mda_offset, mda_size = areas[0]
    header = _bytes_at(head, f, mda_offset, 512)
    if header is None or header[4:20] != _LVM_MDA_MAGIC:
        return None
    text_offset, text_size = struct.unpack_from("<QQ", header, 40)  # first raw_locn
    if text_size == 0:
        return None
    if text_offset + text_size > mda_size:  # wraps round the circular buffer
        first = mda_size - text_offset
        text = (_bytes_at(head, f, mda_offset + text_offset, first) or b"") + \
               (_bytes_at(head, f, mda_offset + 512, text_size - first) or b"")
    else:
        text = _bytes_at(head, f, mda_offset + text_offset, text_size) or b""
    match = _VG_HEADER_RE.search(text)
    if match is None:
        return None
    return match.group(1).decode(), match.group(2).decode().replace("-", "")


def _bytes_at(head: bytes, f, offset: int, size: int) -> bytes | None:
    if offset + size <= len(head):
        return head[offset:offset + size]
    if f is None:
        return None
    try:
        f.seek(offset)
        data = f.read(size)
    except OSError:
        return None
    return data if len(data) == size else None


def _exclusive_busy(device: Path) -> bool | None:
    """True if an O_EXCL open fails with EBUSY: a mount, an assembled array,
    dm-crypt, swap, an imported ZFS pool or another exclusive opener holds it.
    None if the device couldn't be opened for another reason."""
    try:
        fd = os.open(device, os.O_RDONLY | os.O_EXCL)
    except OSError as e:
        if e.errno == errno.EBUSY:
            return True
        logger.debug("exclusive check of %s: %s", device, e.strerror)
        return None
    os.close(fd)
    return False


# _IO(0x12, 95): re-read the partition table, as `blockdev --rereadpt` does.
BLKRRPART = 0x125F


def reread_partitions(device: str) -> bool:
    """Ask the kernel to re-read a disk's partition table, after a destructive
    task: until something does, the kernel keeps listing the partitions it read
    at boot even once the table is overwritten. Not part of polling: a re-read
    reads the disk (waking an idle drive) and sends udev events, which can
    auto-assemble arrays from what's on it. Opened O_EXCL, so it's skipped if
    anything holds the disk. True if the kernel re-read it."""
    try:
        fd = os.open(device, os.O_RDONLY | os.O_EXCL)
    except OSError as e:
        logger.info("partition table of %s not re-read: %s", device, e.strerror)
        return False
    try:
        fcntl.ioctl(fd, BLKRRPART)
    except OSError as e:
        logger.info("partition table of %s not re-read: %s", device, e.strerror)
        return False
    finally:
        os.close(fd)
    logger.info("re-read the partition table of %s", device)
    return True


def _list_names(path: Path) -> list[str]:
    try:
        return sorted(p.name for p in path.iterdir())
    except OSError:
        return []


def _read(path: Path, strip: bool = True) -> str | None:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return None
    return (text.strip() or None) if strip else text


def _int(path: Path) -> int | None:
    text = _read(path)
    try:
        return int(text) if text is not None else None
    except ValueError:
        return None


def _sectors(path: Path) -> int | None:
    """A sysfs size or start: 512-byte units, whatever the logical sector size."""
    n = _int(path)
    return n * 512 if n is not None else None


def _natural_key(name: str) -> tuple:
    """sdi2 before sdi10."""
    head = name.rstrip("0123456789")
    tail = name[len(head):]
    return (head, int(tail) if tail else -1)


if __name__ == "__main__":
    import sys
    from pprint import pprint

    for device in sys.argv[1:] or sorted(p.name for p in (SYS_ROOT / "block").iterdir()):
        pprint(read_storage_facts(device, check_exclusive=True))

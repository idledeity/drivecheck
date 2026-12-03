"""Snapshot the files drives.storage_stack reads, for the given drives, into a
fixture tree (sys/, udev/, proc/, dev/) that read_storage_facts can be pointed
at. Serials and WWNs in udev records are replaced with placeholders.

    cd backend && .venv/bin/python tests/drives/fixtures/storage/capture.py lab_active sdb sdi

Symlinks and directories whose names are all the reader uses (holders,
btrfs devices, ZFS pools) become empty files, so git keeps them.
dev/ gets the first 8 KiB of each LVM PV (its label and metadata) and the
superblock of each btrfs device (at its real 64 KiB offset, zeros before it).
"""

import re
import shutil
import sys
from pathlib import Path

SYS = Path("/sys")
HERE = Path(__file__).parent


def run(name: str, disks: list[str]) -> None:
    out = HERE / name
    if out.exists():
        shutil.rmtree(out)
    redact = {}
    for disk in disks:
        disk_dir = SYS / "class" / "block" / disk
        _node(out, disk_dir, f"class/block/{disk}", redact)
        for part in sorted(p for p in disk_dir.iterdir() if (p / "partition").is_file()):
            _node(out, part, f"class/block/{disk}/{part.name}", redact)
    for dm in sorted((SYS / "class" / "block").glob("dm-*")):
        _copy(dm / "dm" / "uuid", out / "sys" / "class" / "block" / dm.name / "dm" / "uuid")
    for devices in (SYS / "fs" / "btrfs").glob("*/devices"):
        for d in devices.iterdir():
            if any(d.name.startswith(disk) for disk in disks):
                _touch(out / "sys" / "fs" / "btrfs" / devices.parent.name / "devices" / d.name)
    (out / "proc" / "self").mkdir(parents=True, exist_ok=True)
    mountinfo = Path("/proc/self/mountinfo").read_text().splitlines()
    keep = [l for l in mountinfo if any(f"/dev/{d}" in l for d in disks)]
    (out / "proc" / "self" / "mountinfo").write_text("".join(l + "\n" for l in keep))
    swaps = Path("/proc/swaps").read_text().splitlines()
    (out / "proc" / "swaps").write_text("".join(l + "\n" for l in swaps[:1] + [l for l in swaps[1:] if any(f"/dev/{d}" in l for d in disks)]))
    zfs = Path("/proc/spl/kstat/zfs")
    if zfs.is_dir():
        for pool in zfs.iterdir():
            if pool.is_dir():
                _touch(out / "proc" / "spl" / "kstat" / "zfs" / pool.name / ".keep")
    for udev_file in (out / "udev").glob("b*"):
        text = udev_file.read_text()
        for real, fake in redact.items():
            text = text.replace(real, fake)
        udev_file.write_text(text)
    print(f"captured {', '.join(disks)} into {out}")


def _node(out: Path, node_dir: Path, rel: str, redact: dict) -> None:
    dst = out / "sys" / rel
    dst.mkdir(parents=True, exist_ok=True)
    for attr in ("dev", "partition", "size", "start"):
        _copy(node_dir / attr, dst / attr)
    for h in sorted((node_dir / "holders").iterdir()):
        _touch(dst / "holders" / h.name)
        for attr in ("dm/name", "dm/uuid", "md/level", "md/array_state"):
            _copy(SYS / "class" / "block" / h.name / attr, out / "sys" / "class" / "block" / h.name / attr)
    if "/" not in rel.removeprefix("class/block/"):  # the disk
        for attr in ("vendor", "model"):
            _copy(node_dir / "device" / attr, dst / "device" / attr)
    dev = (node_dir / "dev").read_text().strip()
    udev = Path(f"/run/udev/data/b{dev}")
    if udev.exists():
        text = udev.read_text()
        for m in re.finditer(r"^E:(ID_SCSI_SERIAL|ID_SERIAL_SHORT|ID_WWN)=(\S+)", text, re.M):
            real = m.group(2).removeprefix("0x")
            if real not in redact:
                redact[real] = real[:4] + "X" * (len(real) - 5) + str(len(redact))
        _copy(udev, out / "udev" / udev.name)
        if "E:ID_FS_TYPE=LVM2_member" in text:
            (out / "dev").mkdir(exist_ok=True)
            with open(f"/dev/{node_dir.name}", "rb") as f:
                (out / "dev" / node_dir.name).write_bytes(f.read(8192))
        elif "E:ID_FS_TYPE=btrfs" in text:
            (out / "dev").mkdir(exist_ok=True)
            with open(f"/dev/{node_dir.name}", "rb") as f:
                f.seek(0x10000)
                (out / "dev" / node_dir.name).write_bytes(b"\0" * 0x10000 + f.read(4096))


def _touch(path: Path) -> None:
    """An empty file where sysfs has a symlink or directory: git keeps files,
    not empty directories, and the reader only checks the name exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _copy(src: Path, dst: Path) -> None:
    if src.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())


if __name__ == "__main__":
    run(sys.argv[1], sys.argv[2:])

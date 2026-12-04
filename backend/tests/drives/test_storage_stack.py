"""drives.storage_stack — reading storage facts from sysfs, the udev database
and /proc. The udev records, mountinfo and swaps files are real captures from
the dev box (fixtures/storage); the sysfs tree around them is built per test,
since sysfs attributes are single values with no format to get wrong."""

import errno
import os
from pathlib import Path

import pytest

from drives import storage_stack
from drives.storage_stack import read_storage_facts

FIXTURES = Path(__file__).parent / "fixtures" / "storage"


class FakeHost:
    """A sysfs / udev / proc tree in tmp_path."""

    def __init__(self, root: Path):
        self.sys = root / "sys"
        self.udev = root / "udev"
        self.proc = root / "proc"
        for d in (self.sys / "class" / "block", self.udev, self.proc / "self"):
            d.mkdir(parents=True)
        (self.proc / "self" / "mountinfo").write_text("")
        (self.proc / "swaps").write_text("Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n")

    def disk(self, name: str, dev: str, udev_fixture: str | None = None, vendor=None, model=None) -> Path:
        d = self.sys / "class" / "block" / name
        (d / "holders").mkdir(parents=True)
        (d / "dev").write_text(dev + "\n")
        if vendor or model:
            (d / "device").mkdir()
            (d / "device" / "vendor").write_text(f"{vendor:<8}\n")
            (d / "device" / "model").write_text(f"{model:<16}\n")
        self._udev(dev, udev_fixture)
        return d

    def partition(self, disk: str, name: str, dev: str, udev_fixture: str | None = None) -> Path:
        p = self.sys / "class" / "block" / disk / name
        (p / "holders").mkdir(parents=True)
        (p / "dev").write_text(dev + "\n")
        (p / "partition").write_text(name.rstrip("0123456789p")[-1:] + "\n")
        self._udev(dev, udev_fixture)
        return p

    def holder(self, node_dir: Path, name: str, **attrs: str) -> None:
        (node_dir / "holders" / name).mkdir()
        h = self.sys / "class" / "block" / name
        for path, value in attrs.items():
            f = h / path.replace("__", "/")
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(value + "\n")

    def _udev(self, dev: str, fixture: str | None) -> None:
        if fixture:
            (self.udev / f"b{dev}").write_text((FIXTURES / fixture).read_text())

    def read(self, device: str, **kw):
        return read_storage_facts(device, sys_root=self.sys, udev_root=self.udev, proc_root=self.proc, **kw)


@pytest.fixture
def host(tmp_path):
    return FakeHost(tmp_path)


def test_zfs_member_partition_from_real_udev_record(host):
    host.disk("sdi", "8:128", vendor="HGST", model="HUS726060ALS640")
    host.partition("sdi", "sdi1", "8:129", "udev_sdi1_zfs_member")
    host.partition("sdi", "sdi9", "8:137", "udev_sdi9_zfs_reserved")

    facts = host.read("sdi")

    assert [n.name for n in facts.nodes] == ["sdi", "sdi1", "sdi9"]
    disk, member, reserved = facts.nodes
    assert not disk.is_partition and disk.fs_type is None
    assert member.is_partition
    assert member.fs_type == "zfs_member"
    assert member.fs_usage == "filesystem"   # not "raid": the type table has to know zfs_member
    assert member.fs_label == "basin"
    assert member.fs_uuid == "10809989930088562433"
    assert member.part_type == "6a898cc3-1dd2-11b2-99a6-080020736631"
    assert reserved.fs_type is None
    assert reserved.part_type == "6a945a3b-1dd2-11b2-99a6-080020736631"
    assert facts.scsi_vendor == "HGST" and facts.scsi_model == "HUS726060ALS640"
    assert facts.imported_zfs_pools is None   # no /proc/spl: ZFS not loaded
    assert facts.exclusive_busy is None       # not checked unless asked


def test_ntfs_partition(host):
    host.disk("sde", "8:64")
    host.partition("sde", "sde1", "8:65", "udev_sde1_ntfs")
    node = host.read("sde").nodes[1]
    assert node.fs_type == "ntfs"
    assert node.part_type == "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"


def test_mounts_matched_by_device_number_not_path_prefix(host):
    host.disk("sda", "8:0")
    host.partition("sda", "sda1", "8:1", "udev_sda1_ext4")
    host.partition("sda", "sda5", "8:5")
    (host.proc / "self" / "mountinfo").write_text((FIXTURES / "mountinfo_root_sda1").read_text())
    (host.proc / "swaps").write_text((FIXTURES / "swaps_sda5").read_text())

    facts = host.read("sda")

    sda1, sda5 = facts.nodes[1], facts.nodes[2]
    assert sda1.fs_type == "ext4" and sda1.mountpoints == ["/"]
    assert not sda1.is_swap
    assert sda5.is_swap and sda5.mountpoints == []
    assert facts.nodes[0].mountpoints == []


def test_mountpoint_escapes_are_decoded(host):
    host.disk("sdb", "8:16")
    (host.proc / "self" / "mountinfo").write_text(
        "40 29 8:16 / /mnt/my\\040disk rw,relatime shared:9 - ext4 /dev/sdb rw\n")
    assert host.read("sdb").nodes[0].mountpoints == ["/mnt/my disk"]


def test_holders_read_md_and_dm_attributes(host):
    disk = host.disk("sdb", "8:16")
    host.holder(disk, "md0", md__level="raid5", md__array_state="clean")
    part = host.partition("sdb", "sdb1", "8:17")
    host.holder(part, "dm-2", dm__name="vg0-data", dm__uuid="LVM-abc")

    facts = host.read("sdb")

    md = facts.nodes[0].holders[0]
    assert (md.name, md.md_level, md.md_array_state, md.dm_uuid) == ("md0", "raid5", "clean", None)
    dm = facts.nodes[1].holders[0]
    assert (dm.name, dm.dm_name, dm.dm_uuid, dm.md_level) == ("dm-2", "vg0-data", "LVM-abc", None)


def test_imported_zfs_pools_are_the_kstat_directories(host):
    host.disk("sdi", "8:128")
    zfs = host.proc / "spl" / "kstat" / "zfs"
    (zfs / "basin").mkdir(parents=True)
    (zfs / "tank").mkdir()
    (zfs / "arcstats").write_text("")  # a stat file, not a pool
    assert host.read("sdi").imported_zfs_pools == ["basin", "tank"]


def test_partitions_sort_naturally(host):
    host.disk("sdc", "8:32")
    for n in (10, 2, 1):
        host.partition("sdc", f"sdc{n}", f"8:{32 + n}")
    assert [n.name for n in host.read("sdc").nodes] == ["sdc", "sdc1", "sdc2", "sdc10"]


def test_missing_disk_reads_as_unknown(host):
    facts = host.read("sdz")
    assert [n.name for n in facts.nodes] == ["sdz"]
    assert facts.nodes[0].fs_type is None and facts.nodes[0].holders == []


def test_exclusive_check_on_a_free_file(host, tmp_path):
    host.disk("img", "7:0")
    dev = tmp_path / "dev"
    dev.mkdir()
    (dev / "img").write_bytes(b"\0" * 512)
    assert host.read("img", check_exclusive=True, dev_root=dev).exclusive_busy is False


def test_exclusive_check_unopenable_is_unknown(host, tmp_path):
    host.disk("gone", "7:1")
    assert host.read("gone", check_exclusive=True, dev_root=tmp_path).exclusive_busy is None


@pytest.mark.skipif(not os.path.exists("/sys/class/block"), reason="needs a Linux sysfs")
def test_reads_this_host_without_error():
    """The real files, read-only: the first block device present parses."""
    first = sorted(os.listdir("/sys/block"))[0]
    facts = read_storage_facts(first)
    assert facts.nodes[0].name == first


def test_disk_udev_record_and_table_type(host):
    host.disk("sdc", "8:32", "erased_stale/udev/b8:32")
    host.partition("sdc", "sdc1", "8:33")
    erased = host.read("sdc")
    assert erased.disk_udev_known and erased.part_table_type is None
    host.disk("sdd", "8:48")  # no udev record
    assert not host.read("sdd").disk_udev_known


class FakeIoctl:
    def __init__(self, open_error=None, ioctl_error=None):
        self.open_error, self.ioctl_error = open_error, ioctl_error
        self.calls, self.closed = [], []

    def open(self, path, flags):
        if self.open_error:
            raise self.open_error
        self.calls.append(("open", path, flags))
        return 7

    def ioctl(self, fd, request):
        self.calls.append(("ioctl", fd, request))
        if self.ioctl_error:
            raise self.ioctl_error

    def close(self, fd):
        self.closed.append(fd)


def _patch_ioctl(monkeypatch, fake):
    monkeypatch.setattr(storage_stack.os, "open", fake.open)
    monkeypatch.setattr(storage_stack.os, "close", fake.close)
    monkeypatch.setattr(storage_stack.fcntl, "ioctl", fake.ioctl)


def test_reread_partitions_opens_exclusively_and_asks_the_kernel(monkeypatch):
    fake = FakeIoctl()
    _patch_ioctl(monkeypatch, fake)
    assert storage_stack.reread_partitions("/dev/sdc") is True
    assert fake.calls == [("open", "/dev/sdc", os.O_RDONLY | os.O_EXCL), ("ioctl", 7, 0x125F)]
    assert fake.closed == [7]


def test_reread_partitions_skips_a_held_disk(monkeypatch):
    fake = FakeIoctl(open_error=OSError(errno.EBUSY, "Device or resource busy"))
    _patch_ioctl(monkeypatch, fake)
    assert storage_stack.reread_partitions("/dev/sdc") is False
    assert fake.calls == []


def test_reread_partitions_closes_after_a_failed_ioctl(monkeypatch):
    fake = FakeIoctl(ioctl_error=OSError(errno.EBUSY, "Device or resource busy"))
    _patch_ioctl(monkeypatch, fake)
    assert storage_stack.reread_partitions("/dev/sdc") is False
    assert fake.closed == [7]

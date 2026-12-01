"""drives.storage_stack + analysis.storage_membership against real host state,
captured from two scratch drives (tests/drives/fixtures/storage/capture.py)
set up with storage_lab.sh:

  sdb (GPT): 1 md raid1 | 2 LVM PV (holds the LV) | 3 LUKS2 | 4 btrfs (2-device) | 5 xfs | 6 RAID type, no signature
  sdi (MBR): 1 0xfd md raid1 | 2 0x8e LVM PV (no LV on it) | 3 btrfs (2nd device) | 4 swap

lab_active: everything assembled, active, unlocked, mounted and swapped on.
lab_dormant: all of it stopped, closed and unmounted; signatures left in place.
The btrfs superblocks in both were read in the dormant state (added after the
active capture); num_devices doesn't change with mounting.
"""

from pathlib import Path

import pytest

from analysis.storage_membership import classify, describe
from drives.storage_stack import parse_btrfs_num_devices, parse_lvm_vg, read_storage_facts

LAB = Path(__file__).parent.parent / "drives" / "fixtures" / "storage"


def findings(state: str, disk: str) -> list[tuple[str, str]]:
    root = LAB / state
    facts = read_storage_facts(disk, sys_root=root / "sys", udev_root=root / "udev",
                               proc_root=root / "proc", dev_root=root / "dev")
    return [(f.tier, describe(f)) for f in classify(facts)]


def test_active_sdb():
    assert findings("lab_active", "sdb") == [
        ("in_use", "md RAID array 'md127' on sdb1 (assembled, raid1, clean)"),
        ("in_use", "LVM volume 'dclab_vg-data' on sdb2 (active)"),
        ("in_use", "Encrypted volume 'dclab_crypt' on sdb3 (unlocked)"),
        ("in_use", "Mounted filesystem 'dclab_btrfs' on sdb4 (btrfs mounted at /mnt/dclab_btrfs)"),
        ("member", "md RAID array on sdb6 (the partition type says so; no readable signature)"),
        ("data", "Filesystem 'dclab_xfs' on sdb5 (xfs, not mounted)"),
    ]


def test_active_sdi():
    # sdi2 and sdi3 have nothing stacked on them and aren't in mountinfo: the
    # VG is found from the PV's metadata, the btrfs device from /sys/fs/btrfs.
    assert findings("lab_active", "sdi") == [
        ("in_use", "md RAID array 'md127' on sdi1 (assembled, raid1, clean)"),
        ("in_use", "LVM volume group 'dclab_vg' on sdi2 (active on this host)"),
        ("in_use", "Mounted filesystem 'dclab_btrfs' on sdi3 (a device of a mounted multi-device btrfs filesystem)"),
        ("in_use", "Active swap on sdi4 (in use as swap)"),
    ]


def test_dormant_sdb():
    # Nothing holds any of it — an O_EXCL open succeeds on both drives — yet
    # wiping sdb1-3 would destroy an array, a VG and an encrypted volume.
    assert findings("lab_dormant", "sdb") == [
        ("member", "md RAID array 'hdd-diag:dclab' on sdb1 (array not assembled on this host)"),
        ("member", "LVM volume group 'dclab_vg' on sdb2 (volume group not active on this host)"),
        ("member", "LUKS encrypted volume 'dclab_luks' on sdb3 (not unlocked on this host)"),
        ("member", "Multi-device btrfs filesystem 'dclab_btrfs' on sdb4 (one of 2 devices; not mounted on this host)"),
        ("member", "md RAID array on sdb6 (the partition type says so; no readable signature)"),
        ("data", "Filesystem 'dclab_xfs' on sdb5 (xfs, not mounted)"),
    ]


def test_dormant_sdi():
    assert findings("lab_dormant", "sdi") == [
        ("member", "md RAID array 'hdd-diag:dclab' on sdi1 (array not assembled on this host)"),
        ("member", "LVM volume group 'dclab_vg' on sdi2 (volume group not active on this host)"),
        ("member", "Multi-device btrfs filesystem 'dclab_btrfs' on sdi3 (one of 2 devices; not mounted on this host)"),
        ("data", "Swap signature 'dclab_swap' on sdi4 (not active)"),
    ]


def test_member_keys_survive_activation():
    """An override acknowledges a dormant finding's key; the same signature
    keeps its key, so a later recheck matches what the user confirmed."""
    def keys(state):
        root = LAB / state
        facts = read_storage_facts("sdb", sys_root=root / "sys", udev_root=root / "udev",
                                   proc_root=root / "proc", dev_root=root / "dev")
        return {f.device: f.key for f in classify(facts)}
    assert keys("lab_dormant")["sdb6"] == keys("lab_active")["sdb6"]


@pytest.mark.parametrize("pv", ["sdb2", "sdi2"])
def test_parse_lvm_vg_from_real_pv(pv):
    head = (LAB / "lab_active" / "dev" / pv).read_bytes()
    assert parse_lvm_vg(head) == ("dclab_vg", "ZZBp19eEf0hnfxapPnu1NV8Xd2uf1p54")


def test_parse_lvm_vg_rejects_non_pv_and_truncated():
    head = (LAB / "lab_active" / "dev" / "sdi2").read_bytes()
    assert parse_lvm_vg(b"\0" * 8192) is None
    assert parse_lvm_vg(head[:4096]) is None  # metadata text cut off, no file to read on


@pytest.mark.parametrize("node", ["sdb4", "sdi3"])
def test_parse_btrfs_num_devices_from_real_superblock(node):
    data = (LAB / "lab_dormant" / "dev" / node).read_bytes()
    assert parse_btrfs_num_devices(data[0x10000:]) == 2


def test_parse_btrfs_num_devices_rejects_other_data():
    assert parse_btrfs_num_devices(b"\0" * 4096) is None
    assert parse_btrfs_num_devices(b"") is None

"""analysis.storage_layout — partitions in disk order with the free space
between them. The lab drives are real captures (test_storage_lab.py); the
edge cases (MBR extended, bare-disk filesystem, empty table) are built."""

from pathlib import Path

import pytest

from analysis import partition_types
from analysis.partition_types import is_mbr_extended, parse_sfdisk_types, partition_type_name
from analysis.storage_layout import MIN_FREE_BYTES, storage_layout
from analysis.storage_membership import classify
from drives.drive_models import StorageFacts, StorageHolder, StorageNode
from drives.storage_stack import read_storage_facts
from system_utils import clock

LAB = Path(__file__).parent.parent / "drives" / "fixtures" / "storage"
# Real `sfdisk --label gpt|dos -T` output (util-linux 2.41), so names don't
# depend on the host's sfdisk.
SFDISK_GPT = (Path(__file__).parent / "fixtures" / "sfdisk_gpt_types.txt").read_text()
SFDISK_DOS = (Path(__file__).parent / "fixtures" / "sfdisk_dos_types.txt").read_text()


@pytest.fixture(autouse=True)
def sfdisk_tables(monkeypatch):
    tables = (parse_sfdisk_types(SFDISK_GPT, mbr=False), parse_sfdisk_types(SFDISK_DOS, mbr=True))
    monkeypatch.setattr(partition_types, "_tables", lambda: tables)
GiB = 1024 ** 3
MiB = 1024 ** 2


def lab_layout(state: str, disk: str) -> dict:
    root = LAB / state
    facts = read_storage_facts(disk, sys_root=root / "sys", udev_root=root / "udev",
                               proc_root=root / "proc", dev_root=root / "dev")
    return storage_layout(facts, classify(facts))


def brief(layout: dict) -> list[tuple]:
    return [(e["kind"], e.get("device"), e["start_bytes"], e["size_bytes"], e.get("type"), e.get("tier"))
            for e in layout["entries"]]


def test_lab_dormant_sdb_gpt():
    layout = lab_layout("lab_dormant", "sdb")
    assert (layout["table"], layout["size_bytes"]) == ("gpt", 6001175126016)
    starts = [MiB + i * GiB for i in range(6)]  # back to back
    assert brief(layout) == [
        ("partition", "sdb1", starts[0], GiB, "Linux RAID", "member"),
        ("partition", "sdb2", starts[1], GiB, "Linux LVM", "member"),
        ("partition", "sdb3", starts[2], GiB, "Linux LUKS", "member"),
        ("partition", "sdb4", starts[3], GiB, "Linux filesystem", "member"),
        ("partition", "sdb5", starts[4], GiB, "Linux filesystem", "data"),
        ("partition", "sdb6", starts[5], GiB, "Linux RAID", "member"),
        ("free", None, starts[5] + GiB, 6001175126016 - starts[5] - GiB, None, None),
    ]
    sdb2 = layout["entries"][1]
    assert (sdb2["fs_type"], sdb2["label"], sdb2["number"]) == ("LVM2_member", "dclab_vg", 2)


def test_lab_active_sdi_mbr_shows_holders_mounts_and_swap():
    entries = {e.get("device"): e for e in lab_layout("lab_active", "sdi")["entries"]}
    assert entries["sdi1"]["type"] == "Linux raid autodetect"
    assert entries["sdi1"]["holders"] == ["md127"]
    assert entries["sdi4"]["swap"] is True
    assert {e["tier"] for d, e in entries.items() if d} == {"in_use"}


def facts(*nodes, table="dos") -> StorageFacts:
    return StorageFacts(read_at=clock.now(), nodes=list(nodes), part_table_type=table)


def part(n, start, size, **kw) -> StorageNode:
    return StorageNode(name=f"sdx{n}", is_partition=True, part_number=n, start_bytes=start, size_bytes=size, **kw)


def test_mbr_extended_takes_no_space_and_gaps_are_listed():
    disk = StorageNode(name="sdx", size_bytes=100 * GiB)
    layout = storage_layout(facts(
        disk,
        part(1, MiB, 10 * GiB, part_type="0x83", fs_type="ext4", fs_usage="filesystem"),
        part(2, 20 * GiB, 1024, part_type="0x5"),               # extended: a 1 KiB node
        part(5, 20 * GiB + MiB, 30 * GiB, part_type="0x7", fs_type="ntfs", fs_usage="filesystem"),
    ), [])
    assert brief(layout) == [
        ("partition", "sdx1", MiB, 10 * GiB, "Linux", None),
        ("free", None, MiB + 10 * GiB, 20 * GiB - MiB - 10 * GiB, None, None),
        ("partition", "sdx2", 20 * GiB, 1024, "Extended", None),
        ("partition", "sdx5", 20 * GiB + MiB, 30 * GiB, "HPFS/NTFS/exFAT", None),
        ("free", None, 50 * GiB + MiB, 50 * GiB - MiB, None, None),
    ]
    assert [e.get("extended") for e in layout["entries"]] == [False, None, True, False, None]


def test_small_gaps_are_alignment_not_free_space():
    disk = StorageNode(name="sdx", size_bytes=10 * GiB)
    layout = storage_layout(facts(disk, part(1, MiB, 10 * GiB - MiB - (MIN_FREE_BYTES - 1))), [])
    assert [e["kind"] for e in layout["entries"]] == ["partition"]


def test_whole_disk_signature_and_empty_disks():
    pv = StorageNode(name="sdx", size_bytes=GiB, fs_type="LVM2_member", fs_usage="raid", lvm_vg_name="vg0",
                     holders=[StorageHolder("dm-0", dm_name="vg0-data")])
    whole = storage_layout(facts(pv, table=None), [])
    assert whole["entries"] == [{
        "kind": "whole_disk", "device": "sdx", "number": None, "start_bytes": None, "size_bytes": GiB,
        "type": None, "type_code": None, "name": None, "fs_type": "LVM2_member", "label": "vg0",
        "mountpoints": [], "holders": ["vg0-data"], "swap": False, "tier": None,
    }]
    blank = StorageNode(name="sdx", size_bytes=GiB)
    assert storage_layout(facts(blank, table=None), [])["entries"] == []
    assert brief(storage_layout(facts(blank, table="gpt"), [])) == [("free", None, 0, GiB, None, None)]


def test_partition_type_names_from_sfdisk():
    assert partition_type_name("c12a7328-f81f-11d2-ba4b-00a0c93ec93b") == "EFI System"
    assert partition_type_name("ebd0a0a2-b9e5-4433-87c0-68b6b72699c7") == "Microsoft basic data"
    assert partition_type_name("ca7d7ccb-63ed-4c53-861c-1742536059cc") == "Linux LUKS"  # not in util-linux
    assert partition_type_name("0xc") == "W95 FAT32 (LBA)"
    assert partition_type_name("0xfd") == "Linux raid autodetect"
    assert partition_type_name("0x99") == "0x99"
    assert partition_type_name("1234abcd-0000-0000-0000-000000000000") == "1234abcd-0000-0000-0000-000000000000"
    assert partition_type_name(None) is None


def test_parse_sfdisk_types_real_output():
    gpt = parse_sfdisk_types(SFDISK_GPT, mbr=False)
    dos = parse_sfdisk_types(SFDISK_DOS, mbr=True)
    assert len(gpt) == 222 and len(dos) == 101
    assert gpt["a19d880f-05fc-4d3b-a006-743f0f84911e"] == "Linux RAID"
    assert (dos[0x0], dos[0x5], dos[0x83]) == ("Empty", "Extended", "Linux")


def test_mbr_extended_codes_as_udev_writes_them():
    assert all(is_mbr_extended(c) for c in ("0x5", "0xf", "0x85", "0x05"))
    assert not any(is_mbr_extended(c) for c in ("0x83", None, "0fc63daf-8483-4772-8e79-3d69d8477de4"))


def test_no_sfdisk_shows_codes(monkeypatch):
    monkeypatch.setattr(partition_types, "_tables", lambda: ({}, {}))
    assert partition_type_name("0x83") == "0x83"
    assert partition_type_name("a19d880f-05fc-4d3b-a006-743f0f84911e") == "a19d880f-05fc-4d3b-a006-743f0f84911e"


def test_lab_erased_sdc_partitions_are_stale():
    # Real capture: badblocks -w overwrote sdc's GPT, so udev found no table, but
    # the kernel still lists the two partitions it read at boot.
    layout = lab_layout("erased_stale", "sdc")
    assert layout["table"] is None
    parts = [e for e in layout["entries"] if e["kind"] == "partition"]
    assert [e["device"] for e in parts] == ["sdc1", "sdc2"]
    assert all(e["stale"] is True for e in parts)
    assert {e["tier"] for e in parts} == {None}


def test_partitions_on_a_disk_with_a_table_are_not_stale():
    disk = StorageNode(name="sdx", size_bytes=10 * GiB)
    layout = storage_layout(StorageFacts(read_at=clock.now(), nodes=[disk, part(1, MiB, GiB)],
                                         part_table_type="gpt", disk_udev_known=True), [])
    assert "stale" not in layout["entries"][0]

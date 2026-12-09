"""analysis.storage_membership — judging storage facts into in_use / member /
data findings. Facts are built directly: fs_type values are libblkid's type
names (zfs_member and ntfs as read on the dev box; ext4/swap as blkid -p
printed them for scratch images — see tests/drives/fixtures/storage)."""

from analysis.storage_membership import (
    DATA, IN_USE, MEMBER, classify, refusal_reason, stale_partitions, storage_view, unacknowledged_members,
    worst_tier,
)
from drives.drive_models import StorageFacts, StorageHolder, StorageNode
from system_utils import clock


def facts(*nodes: StorageNode, **kw) -> StorageFacts:
    return StorageFacts(read_at=clock.now(), nodes=list(nodes), **kw)


def disk(name="sdi", **kw) -> StorageNode:
    return StorageNode(name=name, **kw)


def part(name="sdi1", **kw) -> StorageNode:
    return StorageNode(name=name, is_partition=True, **kw)


ZFS_SDI1 = dict(fs_type="zfs_member", fs_usage="filesystem", fs_label="basin", fs_uuid="10809989930088562433",
                part_type="6a898cc3-1dd2-11b2-99a6-080020736631", part_uuid="ba0eae8b-d228-b946-ae80-c8f8958c8a09")


def tiers(findings):
    return [(f.tier, f.kind, f.name, f.device) for f in findings]


def test_blank_drive_has_no_findings():
    assert classify(facts(disk())) == []
    assert worst_tier([]) is None


def test_none_facts():
    assert classify(None) == []
    assert storage_view(None) is None


def test_exported_zfs_pool_is_a_member():
    found = classify(facts(disk(), part(**ZFS_SDI1), part("sdi9", part_type="6a945a3b-1dd2-11b2-99a6-080020736631")))
    assert tiers(found) == [(MEMBER, "ZFS pool", "basin", "sdi1")]
    assert "not imported" in found[0].detail


def test_imported_zfs_pool_is_in_use():
    found = classify(facts(disk(), part(**ZFS_SDI1), imported_zfs_pools=["basin"]))
    assert tiers(found) == [(IN_USE, "ZFS pool", "basin", "sdi1")]


def test_zfs_loaded_but_other_pool_imported_is_still_a_member():
    found = classify(facts(disk(), part(**ZFS_SDI1), imported_zfs_pools=["tank"]))
    assert worst_tier(found) == MEMBER


def test_signature_types_and_usage_fallback():
    cases = {
        ("linux_raid_member", "raid"): "md RAID array",
        ("LVM2_member", "raid"): "LVM volume group",
        ("crypto_LUKS", "crypto"): "LUKS encrypted volume",
        ("isw_raid_member", "raid"): "Intel RST RAID",
        ("nvidia_raid_member", "raid"): "RAID member (nvidia_raid_member)",
        ("something_new", "crypto"): "Encrypted volume",
    }
    for (fs_type, usage), kind in cases.items():
        found = classify(facts(disk(fs_type=fs_type, fs_usage=usage, fs_uuid="u")))
        assert tiers(found) == [(MEMBER, kind, None, "sdi")], fs_type


def test_array_partition_type_without_signature_is_a_member():
    found = classify(facts(disk(), part(part_type="a19d880f-05fc-4d3b-a006-743f0f84911e", part_uuid="p")))
    assert tiers(found) == [(MEMBER, "md RAID array", None, "sdi1")]
    mbr = classify(facts(disk(), part(part_type="0x8e")))
    assert tiers(mbr) == [(MEMBER, "LVM physical volume", None, "sdi1")]


def test_assembled_md_holder_is_in_use_and_hides_the_signature():
    member = part(fs_type="linux_raid_member", fs_usage="raid", fs_label="nas:0",
                  holders=[StorageHolder("md127", md_level="raid6", md_array_state="clean")])
    found = classify(facts(disk(), member))
    assert tiers(found) == [(IN_USE, "md RAID array", "md127", "sdi1")]
    assert found[0].detail == "assembled, raid6, clean"


def test_dm_holders_by_uuid_prefix():
    for uuid, kind in (("LVM-x", "LVM volume"), ("CRYPT-LUKS2-x", "Encrypted volume"),
                       ("mpath-x", "Multipath device"), ("", "Stacked device")):
        found = classify(facts(disk(holders=[StorageHolder("dm-0", dm_name="vg-lv", dm_uuid=uuid)])))
        assert tiers(found) == [(IN_USE, kind, "vg-lv", "sdi")], uuid


def test_mounted_and_swap_are_in_use():
    found = classify(facts(disk("sda"), part("sda1", fs_type="ext4", fs_usage="filesystem", mountpoints=["/"]),
                           part("sda5", fs_type="swap", fs_usage="other", is_swap=True)))
    assert tiers(found) == [(IN_USE, "Mounted filesystem", None, "sda1"), (IN_USE, "Active swap", None, "sda5")]


def test_plain_filesystems_are_data():
    found = classify(facts(disk("sde"), part("sde1", fs_type="ntfs", fs_usage="filesystem", fs_uuid="01DC")))
    assert tiers(found) == [(DATA, "Filesystem", None, "sde1")]
    swap = classify(facts(disk("sdb", fs_type="swap", fs_usage="other")))
    assert tiers(swap) == [(DATA, "Swap signature", None, "sdb")]


def test_btrfs_by_device_count():
    single = classify(facts(disk(), part(fs_type="btrfs", fs_usage="filesystem", btrfs_num_devices=1)))
    assert tiers(single) == [(DATA, "Filesystem", None, "sdi1")]
    unknown = classify(facts(disk(), part(fs_type="btrfs", fs_usage="filesystem")))
    assert tiers(unknown) == [(DATA, "Filesystem", None, "sdi1")]
    multi = classify(facts(disk(), part(fs_type="btrfs", fs_usage="filesystem", fs_label="pool", btrfs_num_devices=3)))
    assert tiers(multi) == [(MEMBER, "Multi-device btrfs filesystem", "pool", "sdi1")]
    assert multi[0].detail == "one of 3 devices; not mounted on this host"


def test_bare_partition_table_is_data():
    found = classify(facts(disk("sdc"), part("sdc1"), part("sdc2")))
    assert tiers(found) == [(DATA, "Partition table", None, "sdc")]
    assert found[0].detail == "2 partitions, no recognised filesystem"


def test_partitions_left_after_the_table_is_gone_are_stale_not_data():
    gone = facts(disk("sdc"), part("sdc1"), part("sdc2"), disk_udev_known=True)
    assert stale_partitions(gone)
    assert classify(gone) == []
    # Without a udev record for the disk, a missing table type says nothing.
    unknown = facts(disk("sdc"), part("sdc1"), part("sdc2"))
    assert not stale_partitions(unknown)
    assert not stale_partitions(facts(disk("sdc"), part("sdc1"), part_table_type="gpt", disk_udev_known=True))
    assert not stale_partitions(facts(disk("sdc"), disk_udev_known=True))


def test_hardware_raid_virtual_disk():
    for vendor, model in (("AVAGO", "MR9361-8i"), ("LSI", "MR9260-8i"), ("DELL", "PERC H730P Mini"),
                          ("HP", "LOGICAL VOLUME"), ("Adaptec", "Device 0")):
        found = classify(facts(disk("sdb"), scsi_vendor=vendor, scsi_model=model))
        assert tiers(found) == [(IN_USE, "Hardware RAID virtual disk", None, "sdb")], vendor
    for vendor, model in (("ATA", "ST14000NM001G-2K"), ("HGST", "HUS726060ALS640"), ("HP", "MB4000GCWDC"),
                          ("SEAGATE", "ST4000NM0023")):
        assert classify(facts(disk("sdb"), scsi_vendor=vendor, scsi_model=model)) == [], vendor


def test_exclusive_busy_without_other_explanation():
    found = classify(facts(disk("sdb"), exclusive_busy=True))
    assert tiers(found) == [(IN_USE, "Held by another program", None, "sdb")]
    explained = classify(facts(disk("sda"), part("sda1", fs_type="ext4", mountpoints=["/"]), exclusive_busy=True))
    assert [f.kind for f in explained] == ["Mounted filesystem"]


def test_worst_tier_first():
    found = classify(facts(disk(), part(**ZFS_SDI1), part("sdi2", fs_type="ext4", fs_usage="filesystem"),
                           part("sdi3", fs_type="ext4", mountpoints=["/mnt"])))
    assert [f.tier for f in found] == [IN_USE, MEMBER, DATA]


def test_refusal_and_acknowledgement():
    found = classify(facts(disk(), part(**ZFS_SDI1)))
    key = found[0].key
    assert key == "sdi1:zfs_member:10809989930088562433"
    assert refusal_reason(found) == "belongs to ZFS pool 'basin' on sdi1 (pool not imported on this host)"
    assert refusal_reason(found, [key]) is None
    assert unacknowledged_members(found, {"sdi1:zfs_member:other"}) == found

    in_use = classify(facts(disk(), part(**ZFS_SDI1), imported_zfs_pools=["basin"]))
    assert refusal_reason(in_use, [key]).startswith("is in use:")

    data = classify(facts(disk("sde"), part("sde1", fs_type="ntfs")))
    assert refusal_reason(data) is None


def test_protected_members_refuse_whatever_is_acknowledged():
    found = classify(facts(disk(), part(**ZFS_SDI1)))
    assert refusal_reason(found, [found[0].key], protect_members=True) == (
        "belongs to ZFS pool 'basin' on sdi1 (pool not imported on this host)"
        " — array members are protected on this host (jobs.protect_array_members)")
    in_use = classify(facts(disk(), part(**ZFS_SDI1), imported_zfs_pools=["basin"]))
    assert refusal_reason(in_use, protect_members=True).startswith("is in use:")
    data = classify(facts(disk("sde"), part("sde1", fs_type="ntfs")))
    assert refusal_reason(data, protect_members=True) is None
    assert storage_view(facts(disk(), part(**ZFS_SDI1)), protect_members=True)["members_protected"]
    assert not storage_view(facts(disk("sde"), part("sde1", fs_type="ntfs")), protect_members=True)["members_protected"]


def test_storage_view_shape():
    view = storage_view(facts(disk(), part(**ZFS_SDI1)))
    assert view["tier"] == MEMBER
    assert view["findings"][0] == {
        "tier": MEMBER, "device": "sdi1", "kind": "ZFS pool", "name": "basin",
        "detail": "pool not imported on this host", "key": "sdi1:zfs_member:10809989930088562433",
    }
    assert view["read_at"].endswith("+00:00")

"""
analysis.storage_membership — whether a drive belongs to an array, pool or
volume, judged from drives.storage_stack facts. Decides what destructive
operations may do to it.

Three tiers, worst first:

  in_use  Something on this host is using the drive right now: a mounted
          filesystem, active swap, an assembled md array or device-mapper
          target (LVM, dm-crypt) stacked on it, an imported ZFS pool, a
          hardware RAID controller's virtual disk, or an exclusive opener.
          Destructive operations are refused outright.
  member  The drive carries an array, pool or encryption signature but nothing
          here holds it: an exported or foreign ZFS pool, a stopped md array,
          an inactive LVM PV, firmware RAID metadata, a locked LUKS volume.
          Wiping it can destroy an array that lives elsewhere or is degraded.
          Refused unless the request acknowledges each member finding by key,
          or outright when the host protects members (protect_members).
  data    An ordinary filesystem or a partition table, not in use. Worth a
          warning in the confirmation, nothing more — vetting used drives
          often means wiping exactly these.
"""

import re
from dataclasses import asdict, dataclass

from drives.drive_models import StorageFacts, StorageHolder, StorageNode
from system_utils import clock

IN_USE = "in_use"
MEMBER = "member"
DATA = "data"
_TIER_ORDER = {IN_USE: 0, MEMBER: 1, DATA: 2}


@dataclass
class StorageFinding:
    tier: str          # IN_USE | MEMBER | DATA
    device: str        # the node it was found on: "sdi1"
    kind: str          # "ZFS pool" | "md RAID array" | "Mounted filesystem" | …
    name: str | None   # the array/pool/volume's own name when known: "basin"
    detail: str        # one line for the UI: "not imported on this host"
    # Stable id for a member finding, acknowledged by a destructive request's
    # override and re-checked when the job starts: a member signature that
    # wasn't acknowledged (it appeared after queueing) still refuses.
    key: str


def classify(facts: StorageFacts | None) -> list[StorageFinding]:
    """Every finding for a drive, worst tier first. [] when nothing is known
    or the drive is blank."""
    if facts is None:
        return []
    findings: list[StorageFinding] = []
    if (hw := _hardware_raid(facts)) is not None:
        findings.append(hw)
    imported = set(facts.imported_zfs_pools or [])
    active_vgs = set(facts.active_lvm_vg_uuids)
    for node in facts.nodes:
        findings.extend(_node_findings(node, imported, active_vgs))
    if facts.exclusive_busy and not any(f.tier == IN_USE for f in findings):
        disk = facts.nodes[0].name if facts.nodes else "?"
        findings.append(StorageFinding(IN_USE, disk, "Held by another program", None,
                                       "the kernel reports the device busy", f"{disk}:busy"))
    partitions = [n for n in facts.nodes if n.is_partition]
    if partitions and not findings and not stale_partitions(facts):
        disk = facts.nodes[0].name
        findings.append(StorageFinding(
            DATA, disk, "Partition table", None,
            f"{len(partitions)} partition{'s' if len(partitions) != 1 else ''}, no recognised filesystem",
            f"{disk}:partitions"))
    findings.sort(key=lambda f: _TIER_ORDER[f.tier])
    return findings


def stale_partitions(facts: StorageFacts) -> bool:
    """The kernel still lists partitions the disk no longer has: udev probed the
    disk and found no partition table (an erase overwrote it), but the kernel
    keeps its last table read until it re-reads (BLKRRPART) or reboots."""
    return (facts.disk_udev_known and facts.part_table_type is None
            and any(n.is_partition for n in facts.nodes))


def worst_tier(findings: list[StorageFinding]) -> str | None:
    return findings[0].tier if findings else None


def unacknowledged_members(findings: list[StorageFinding], acknowledged: set[str] | list[str] | None) -> list[StorageFinding]:
    """Member findings the request didn't acknowledge by key."""
    ack = set(acknowledged or ())
    return [f for f in findings if f.tier == MEMBER and f.key not in ack]


def storage_view(facts: StorageFacts | None, protect_members: bool = False) -> dict | None:
    """The API shape: {tier, findings, layout, read_at, members_protected}. None
    before the first read. members_protected: the drive has member findings and
    the host refuses those outright (jobs.protect_array_members)."""
    from analysis.storage_layout import storage_layout  # it builds on this module
    if facts is None:
        return None
    findings = classify(facts)
    return {
        "tier": worst_tier(findings),
        "findings": [asdict(f) for f in findings],
        "layout": storage_layout(facts, findings),
        "read_at": clock.iso(facts.read_at),
        "members_protected": protect_members and any(f.tier == MEMBER for f in findings),
    }


def refusal_reason(findings: list[StorageFinding], acknowledged=None, protect_members: bool = False) -> str | None:
    """Why a destructive operation must not run, or None. in_use always refuses;
    a member refuses unless acknowledged, or whatever is acknowledged when
    protect_members is set."""
    in_use = [f for f in findings if f.tier == IN_USE]
    if in_use:
        return "is in use: " + "; ".join(describe(f) for f in in_use)
    if protect_members and (members := [f for f in findings if f.tier == MEMBER]):
        return ("belongs to " + "; ".join(describe(f) for f in members)
                + " — array members are protected on this host (jobs.protect_array_members)")
    members = unacknowledged_members(findings, acknowledged)
    if members:
        return "belongs to " + "; ".join(describe(f) for f in members)
    return None


def describe(f: StorageFinding) -> str:
    """One line: "ZFS pool 'basin' on sdi1 (not imported on this host)"."""
    name = f" '{f.name}'" if f.name else ""
    return f"{f.kind}{name} on {f.device} ({f.detail})"


# ---------------------------------------------------------------------------
# Signature tables. Type names are libblkid's (ID_FS_TYPE); GUIDs are GPT
# partition type GUIDs, lowercase; "0x.." are MBR partition types.
# ---------------------------------------------------------------------------

# fs_type -> kind. Anything else udev classes as usage "raid" or "crypto" is a
# member too (the firmware RAID formats: isw, ddf, nvidia, promise, via, …).
_MEMBER_TYPES = {
    "zfs_member": "ZFS pool",
    "linux_raid_member": "md RAID array",
    "LVM2_member": "LVM volume group",
    "LVM1_member": "LVM volume group",
    "crypto_LUKS": "LUKS encrypted volume",
    "BitLocker": "BitLocker encrypted volume",
    "bcache": "bcache device",
    "ceph": "Ceph OSD",
    "ceph_bluestore": "Ceph OSD",
    "drbd": "DRBD volume",
    "VMFS_volume_member": "VMware VMFS extent",
    "stratis": "Stratis pool",
    "vdo": "VDO volume",
    "isw_raid_member": "Intel RST RAID",
    "ddf_raid_member": "DDF RAID",
    "lsi_mega_raid_member": "LSI MegaRAID (software)",
}

# Partition types that mean array membership even when the signature itself
# is gone or unreadable.
_MEMBER_PART_TYPES = {
    "6a898cc3-1dd2-11b2-99a6-080020736631": "ZFS pool",
    "516e7cba-6ecf-11d6-8ff8-00022d09712b": "ZFS pool",       # FreeBSD ZFS
    "a19d880f-05fc-4d3b-a006-743f0f84911e": "md RAID array",
    "e6d6d379-f507-44c2-a23c-238f2a3df928": "LVM physical volume",
    "ca7d7ccb-63ed-4c53-861c-1742536059cc": "LUKS encrypted volume",
    "4fbd7e29-9d25-41b8-afd0-062c0ceff05d": "Ceph OSD",
    "e75caf8f-f680-4cee-afa3-b001e56efc2d": "Windows Storage Spaces pool",
    "5808c8aa-7e8f-42e0-85d2-e1e90434cfb3": "Windows dynamic disk",  # LDM metadata
    "af9b60a0-1431-4f62-bc68-3311714a69ad": "Windows dynamic disk",  # LDM data
    "52414944-0000-11aa-aa11-00306543ecac": "Apple RAID set",
    "0xfd": "md RAID array",
    "0x8e": "LVM physical volume",
    "0x42": "Windows dynamic disk",
}

# A hardware RAID controller presents its virtual disk with the controller's
# inquiry data. Writing it writes the whole array.
_HW_RAID_VENDOR = re.compile(r"^(LSI|AVAGO|BROADCOM|ADAPTEC|ASR\d*|3WARE|AMCC|ARECA|HPE?|COMPAQ)$", re.I)
_HW_RAID_MODEL = re.compile(r"MR9\d{3}|MegaRAID|PERC|LOGICAL VOLUME|ServeRAID|Smart Array|RAID|MR SAS|Virtual Drive", re.I)


def _hardware_raid(facts: StorageFacts) -> StorageFinding | None:
    vendor, model = facts.scsi_vendor or "", facts.scsi_model or ""
    # HP/HPE also make real drives; only a "LOGICAL VOLUME" model is a virtual disk.
    if vendor.upper() in ("HP", "HPE", "COMPAQ"):
        hit = "LOGICAL VOLUME" in model.upper()
    else:
        hit = bool(_HW_RAID_VENDOR.match(vendor) or _HW_RAID_MODEL.search(model))
    if not hit:
        return None
    disk = facts.nodes[0].name if facts.nodes else "?"
    return StorageFinding(IN_USE, disk, "Hardware RAID virtual disk", None,
                          f"presented by the controller as {vendor} {model}".strip(), f"{disk}:hwraid")


def _node_findings(node: StorageNode, imported_pools: set[str], active_vgs: set[str]) -> list[StorageFinding]:
    findings = [_holder_finding(node, h) for h in node.holders]
    if node.mountpoints:
        findings.append(StorageFinding(IN_USE, node.name, "Mounted filesystem", node.fs_label,
                                       f"{node.fs_type or 'filesystem'} mounted at {', '.join(node.mountpoints)}",
                                       f"{node.name}:mounted"))
    elif node.in_mounted_btrfs:
        findings.append(StorageFinding(IN_USE, node.name, "Mounted filesystem", node.fs_label,
                                       "a device of a mounted multi-device btrfs filesystem",
                                       f"{node.name}:mounted"))
    if node.is_swap:
        findings.append(StorageFinding(IN_USE, node.name, "Active swap", None, "in use as swap",
                                       f"{node.name}:swap"))
    if findings:
        return findings  # in use: the signature underneath is already explained

    key = f"{node.name}:{node.fs_type or node.part_type}:{node.fs_uuid or node.part_uuid or ''}"
    if node.lvm_vg_uuid is not None and node.lvm_vg_uuid in active_vgs:
        return [StorageFinding(IN_USE, node.name, "LVM volume group", node.lvm_vg_name,
                               "active on this host", key)]
    kind = _MEMBER_TYPES.get(node.fs_type or "")
    if kind is None and node.fs_usage in ("raid", "crypto"):
        kind = "Encrypted volume" if node.fs_usage == "crypto" else f"RAID member ({node.fs_type})"
    if kind is not None:
        if node.fs_type == "zfs_member" and node.fs_label in imported_pools:
            return [StorageFinding(IN_USE, node.name, kind, node.fs_label, "imported on this host", key)]
        return [StorageFinding(MEMBER, node.name, kind, node.lvm_vg_name or node.fs_label, _member_detail(node), key)]
    if node.fs_type is None and (part_kind := _MEMBER_PART_TYPES.get(node.part_type or "")):
        return [StorageFinding(MEMBER, node.name, part_kind, node.part_name,
                               "the partition type says so; no readable signature", key)]
    if node.fs_type == "btrfs" and (node.btrfs_num_devices or 1) > 1:
        return [StorageFinding(MEMBER, node.name, "Multi-device btrfs filesystem", node.fs_label,
                               f"one of {node.btrfs_num_devices} devices; not mounted on this host", key)]
    if node.fs_type is not None:
        what = "Swap signature" if node.fs_type == "swap" else "Filesystem"
        detail = f"{node.fs_type}, not mounted" if what == "Filesystem" else "not active"
        return [StorageFinding(DATA, node.name, what, node.fs_label, detail, key)]
    return []


def _member_detail(node: StorageNode) -> str:
    if node.fs_type == "zfs_member":
        return "pool not imported on this host"
    if node.fs_type == "linux_raid_member":
        return "array not assembled on this host"
    if node.fs_type in ("LVM2_member", "LVM1_member"):
        if node.lvm_vg_name is None:
            return "physical volume; volume group unknown or none"
        return "volume group not active on this host"
    if node.fs_usage == "crypto":
        return "not unlocked on this host"
    return "not active on this host"


def _holder_finding(node: StorageNode, holder: StorageHolder) -> StorageFinding:
    key = f"{node.name}:holder:{holder.name}"
    uuid = holder.dm_uuid or ""
    if holder.md_level is not None or holder.name.startswith("md"):
        state = ", ".join(s for s in ("assembled", holder.md_level, holder.md_array_state) if s)
        return StorageFinding(IN_USE, node.name, "md RAID array", holder.name, state, key)
    if uuid.startswith("LVM-"):
        return StorageFinding(IN_USE, node.name, "LVM volume", holder.dm_name, "active", key)
    if uuid.startswith("CRYPT-"):
        return StorageFinding(IN_USE, node.name, "Encrypted volume", holder.dm_name, "unlocked", key)
    if uuid.startswith("mpath-"):
        return StorageFinding(IN_USE, node.name, "Multipath device", holder.dm_name, "active", key)
    if holder.name.startswith("bcache"):
        return StorageFinding(IN_USE, node.name, "bcache device", holder.name, "active", key)
    return StorageFinding(IN_USE, node.name, "Stacked device", holder.dm_name or holder.name,
                          "a kernel device is built on it", key)

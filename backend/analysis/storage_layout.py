"""
analysis.storage_layout — a drive's partitions in disk order, with the free
space between them, for display: the destructive confirmation and Drive Info
(and a segmented bar of relative sizes). Built from StorageFacts when served,
with each partition's worst finding from analysis.storage_membership.
"""

from analysis.partition_types import is_mbr_extended, partition_type_name
from analysis.storage_membership import StorageFinding, stale_partitions, worst_tier
from drives.drive_models import StorageFacts, StorageNode

# Gaps smaller than this are alignment and table space, not free space worth
# listing (partitions start at 1 MiB; GPT keeps a copy of itself at the end).
MIN_FREE_BYTES = 16 * 1024 * 1024


def storage_layout(facts: StorageFacts, findings: list[StorageFinding]) -> dict:
    """{size_bytes, table, entries}: entries are "partition", "free" (unallocated
    space between or after partitions) or "whole_disk" (a filesystem or array
    signature on the disk itself, no partition table), in disk order. An MBR
    extended partition is listed (extended: true) but takes no space of its
    own: its logical partitions are listed in its place. Partitions the kernel
    still lists after the disk's table is gone are marked stale: true."""
    disk, parts = facts.nodes[0], facts.nodes[1:]
    entries: list[dict] = []
    if not parts:
        if disk.fs_type is not None or disk.holders or disk.mountpoints:
            entries.append({"kind": "whole_disk", **_node_entry(disk, findings)})
        elif facts.part_table_type and disk.size_bytes:
            entries.append(_free(0, disk.size_bytes))
        return {"size_bytes": disk.size_bytes, "table": facts.part_table_type, "entries": entries}

    stale = stale_partitions(facts)
    placed = sorted(parts, key=lambda p: (p.start_bytes is None, p.start_bytes or 0, p.part_number or 0))
    cursor = 0
    for part in placed:
        extended = is_mbr_extended(part.part_type)
        if part.start_bytes is not None and part.start_bytes - cursor >= MIN_FREE_BYTES:
            entries.append(_free(cursor, part.start_bytes - cursor))
        entry = {"kind": "partition", **_node_entry(part, findings), "extended": extended}
        if stale:
            entry["stale"] = True
        entries.append(entry)
        if part.start_bytes is not None:
            # An extended partition's node is 1 KiB: only its start moves the cursor.
            end = part.start_bytes if extended else part.start_bytes + (part.size_bytes or 0)
            cursor = max(cursor, end)
    if disk.size_bytes is not None and disk.size_bytes - cursor >= MIN_FREE_BYTES:
        entries.append(_free(cursor, disk.size_bytes - cursor))
    return {"size_bytes": disk.size_bytes, "table": facts.part_table_type, "entries": entries}


def _node_entry(node: StorageNode, findings: list[StorageFinding]) -> dict:
    return {
        "device": node.name,
        "number": node.part_number,
        "start_bytes": node.start_bytes,
        "size_bytes": node.size_bytes,
        "type": partition_type_name(node.part_type),
        "type_code": node.part_type,
        "name": node.part_name,
        "fs_type": node.fs_type,
        "label": node.fs_label or node.lvm_vg_name,
        "mountpoints": node.mountpoints,
        "holders": [h.dm_name or h.name for h in node.holders],
        "swap": node.is_swap,
        "tier": worst_tier([f for f in findings if f.device == node.name]),
    }


def _free(start: int, size: int) -> dict:
    return {"kind": "free", "start_bytes": start, "size_bytes": size}

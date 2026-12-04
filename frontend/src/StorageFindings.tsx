import { useState } from "react"
import { formatBytes, formatCapacity } from "./format"
import type { LayoutEntry, StorageFinding, StorageLayout, StorageTier } from "./types"
import { TIER_LABEL } from "./storageSummary"
import "./StorageFindings.css"

/* What's on a drive (backend analysis/storage_membership.py), shown the same
   way wherever it appears: the destructive confirm, the card's storage
   popover, Drive Info. */

/** "md RAID array **hdd-diag:dclab** on sdb1 — array not assembled on this host";
 *  without the name where a column of its own shows it (PartitionTable). */
export function FindingText({ finding: f, showDevice = true, showName = true }: { finding: StorageFinding; showDevice?: boolean; showName?: boolean }) {
  return (
    <span className="sf-text">
      {f.kind}{showName && f.name && <> <b>{f.name}</b></>}
      {showDevice && <span className="sf-dim"> on {f.device}</span>}
      {f.detail && <span className="sf-dim"> — {f.detail}</span>}
    </span>
  )
}

/** Each finding with its tier tag, worst first (the server's order). */
export function FindingList({ findings, label }: { findings: StorageFinding[]; label?: string }) {
  return (
    <ul className="sf-list" aria-label={label}>
      {findings.map(f => (
        <li key={f.key} className={`sf-item sf-${f.tier}`}>
          <span className="sf-tier">{TIER_LABEL[f.tier]}</span>
          <FindingText finding={f} />
        </li>
      ))}
    </ul>
  )
}

const TABLE_NAME: Record<string, string> = { gpt: "GPT", dos: "MBR" }

/** The tag in the partition table's own column, short so the column stays narrow. */
const SHORT_TIER: Record<StorageTier, string> = { in_use: "In use", member: "Array", data: "Data" }

/** A drive's partitions in disk order, each with what was found on it (its
 *  findings, else its filesystem), and the free space between them. The worst
 *  finding's tier is a short tag in a column of its own, so the contents line
 *  up across rows. Findings
 *  on the disk itself (a hardware RAID volume, a partition table with nothing
 *  recognised on it) are listed above the table. */
export function PartitionTable({ layout, findings, label, warn = false }: {
  layout: StorageLayout; findings: StorageFinding[]; label?: string
  /** About to be erased: the bar raises its alarm (PartitionBar). */
  warn?: boolean
}) {
  const rowDevices = new Set(layout.entries.flatMap(e => (e.kind === "free" ? [] : [e.device])))
  const diskFindings = findings.filter(f => !rowDevices.has(f.device))
  const table = layout.table ? TABLE_NAME[layout.table] ?? layout.table.toUpperCase() : null
  // The entry under the pointer, in the bar or the table: both mark it.
  const [hot, setHot] = useState<string | null>(null)
  const hasBar = layout.entries.some(e => e.kind === "free" || !e.extended)
  // Only free space: the bar says it all; a table of one "Unallocated" row adds nothing.
  const hasParts = layout.entries.some(e => e.kind !== "free")
  return (
    <div className="sf-layout" aria-label={label}>
      {/* With a bar, its end cap shows this; the line stays for screen readers. */}
      <div className={`sf-layout-head${hasBar ? " sf-visually-hidden" : ""}`}>
        {table ? `${table} partition table` : "No partition table"}
        {layout.size_bytes !== null && <span className="sf-dim"> · {formatCapacity(layout.size_bytes)}</span>}
      </div>
      {/* The table says it all in words; the bar is a picture of it. */}
      <PartitionBar layout={layout} hot={hot} onHot={setHot} decorative warn={warn} />
      {diskFindings.length > 0 && <FindingList findings={diskFindings} />}
      {!hasParts && <div className="sf-layout-none">No partitions.</div>}
      {hasParts && (
        <table className="sf-parts">
          {/* Fixed widths (StorageFindings.css), so several drives' tables line up. */}
          <colgroup>
            <col className="sf-col-device" /><col className="sf-col-tag" /><col className="sf-col-name" />
            <col className="sf-col-type" /><col className="sf-col-size" /><col />
          </colgroup>
          <thead>
            <tr><th><span className="sf-wide-label">Partition</span><abbr className="sf-narrow-label" title="Partition">Part</abbr></th><th><span className="sf-visually-hidden">Found</span></th><th>Name</th><th>Type</th><th className="sf-size-col">Size</th><th className="sf-contents-col">Contents</th></tr>
          </thead>
          <tbody>
            {layout.entries.map(e => (
              <LayoutRow key={entryKey(e)} entry={e} findings={findings} hot={hot === entryKey(e)} onHot={setHot} />
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}

function LayoutRow({ entry: e, findings, hot, onHot }: {
  entry: LayoutEntry; findings: StorageFinding[]; hot: boolean; onHot: (key: string | null) => void
}) {
  const hover = { onMouseEnter: () => onHot(entryKey(e)), onMouseLeave: () => onHot(null) }
  if (e.kind === "free") {
    return (
      <tr className={`sf-free${hot ? " sf-hot" : ""}`} {...hover}>
        <td className="sf-device"><Swatch cls="sf-swatch-free" />—</td><td colSpan={3} className="sf-free-label">Unallocated</td>
        <td className="sf-size-col">{formatBytes(e.size_bytes)}</td><td className="sf-contents-col" />
      </tr>
    )
  }
  const own = findings.filter(f => f.device === e.device)
  return (
    <tr className={[e.tier && `sf-${e.tier}`, e.stale && "sf-stale", hot && "sf-hot"].filter(Boolean).join(" ") || undefined} {...hover}>
      <td className="sf-device">
        {/* Its colour in the bar; an extended partition has no segment, so a blank swatch keeps the names lined up. */}
        <Swatch cls={e.extended ? "sf-swatch-none" : e.stale ? "sf-swatch-stale" : `sf-fam-${fsFamily(e.fs_type)}`} />{e.device}
      </td>
      <td className="sf-tag-cell">
        {e.tier && <span className="sf-tier" title={TIER_LABEL[e.tier]}>{SHORT_TIER[e.tier]}</span>}
        {e.stale && <span className="sf-tier" title={STALE_NOTE}>Stale</span>}
      </td>
      <td className="sf-name-cell">
        {own.length > 0
          ? own.map(f => <div key={f.key} className="sf-finding" title={f.name ?? undefined}>{f.name ?? <NoName />}</div>)
          : <div title={e.label ?? undefined}>{e.label ?? <NoName />}</div>}
      </td>
      <td>
        {e.kind === "whole_disk" ? "Whole disk" : e.type ?? "—"}
        {e.name && <span className="sf-dim"> “{e.name}”</span>}
      </td>
      <td className="sf-size-col">{e.extended ? "—" : e.size_bytes !== null ? formatBytes(e.size_bytes) : "—"}</td>
      <td className="sf-contents-col">
        {own.length > 0
          ? own.map(f => (
              <div key={f.key} className="sf-finding">
                <FindingText finding={f} showDevice={false} showName={false} />
              </div>
            ))
          : <span className="sf-dim">{e.stale ? STALE_NOTE : plainContents(e)}</span>}
      </td>
    </tr>
  )
}

function entryKey(e: LayoutEntry): string {
  return e.kind === "free" ? `free-${e.start_bytes}` : e.device
}

/** A drive's layout as one bar: partitions and free space in disk order, each
 *  as wide as its share of the disk but never under a few pixels
 *  (StorageFindings.css), so a 1 GB partition on a 6 TB drive still shows and
 *  can be counted. Coloured by tier. An extended partition holds the logical
 *  ones, which have their own segments, so it has none. `decorative` where a
 *  table beside it says the same in words; otherwise the bar is labelled. */
export function PartitionBar({ layout, hot = null, onHot, decorative = false, warn = false }: {
  layout: StorageLayout; hot?: string | null; onHot?: (key: string | null) => void; decorative?: boolean
  /** Where the drive is about to be erased: the frame glows in the worst
   *  tier's colour and in-use segments get warning stripes. Elsewhere (Drive
   *  Info) the same colours, without the alarm. */
  warn?: boolean
}) {
  const segments = layout.entries.filter(e => !(e.kind !== "free" && e.extended))
  if (segments.length === 0) return null
  const parts = segments.filter(e => e.kind !== "free" && !e.stale).length
  const stale = segments.filter(e => e.kind !== "free" && e.stale).length
  const free = segments.reduce((n, e) => n + (e.kind === "free" ? e.size_bytes : 0), 0)
  // Shares of the whole, as flex weights (raw bytes run to 10^13).
  const total = segments.reduce((n, e) => n + (e.size_bytes ?? 0), 0) || 1
  const summary = [
    parts > 0 ? `${parts} ${parts === 1 ? "partition" : "partitions"}` : "No partitions",
    stale > 0 && `${stale} stale ${stale === 1 ? "partition" : "partitions"} the disk no longer has`,
    free > 0 && `${formatBytes(free)} unallocated`,
  ].filter(Boolean).join(", ")
  // With warn, the frame glows in the worst tier's colour: a warning only when one is due.
  const worst = warn ? (["in_use", "member"] as const).find(t => segments.some(e => e.kind !== "free" && e.tier === t)) : undefined
  return (
    <div
      className={["sf-bar", warn && "sf-bar-warn", worst && `sf-bar-${worst}`].filter(Boolean).join(" ")}
      {...(decorative ? { "aria-hidden": true } : { role: "img", "aria-label": summary })}
    >
      {/* Chamfered: the frame is a clipped layer the border colour, the track a clipped layer inside it. */}
      <div className="sf-bar-frame"><div className="sf-bar-track">
      {/* The plate at the left end: partition table and capacity. */}
      <span className="sf-bar-cap">
        <b>{layout.table ? TABLE_NAME[layout.table] ?? layout.table.toUpperCase() : "No table"}</b>
        {layout.size_bytes !== null && <span>{formatCapacity(layout.size_bytes)}</span>}
      </span>
      {segments.map(e => {
        const key = entryKey(e)
        // Colour says what's on it; risk (the tier) is an edge, and only where it's about to be erased.
        const cls = e.kind === "free" ? "sf-seg-free" : e.stale ? "sf-seg-stale"
          : [`sf-fam-${fsFamily(e.fs_type)}`, e.tier && e.tier !== "data" && `sf-risk-${e.tier}`].filter(Boolean).join(" ")
        return (
          <span
            key={key}
            className={`sf-seg ${cls}${hot === key ? " sf-hot" : ""}`}
            style={{ flexGrow: ((e.size_bytes ?? 0) / total) * 1000 }}
            title={segmentTitle(e)}
            onMouseEnter={onHot && (() => onHot(key))}
            onMouseLeave={onHot && (() => onHot(null))}
          >
            <span className="sf-seg-label">{segmentLabel(e)}</span>
          </span>
        )
      })}
      </div></div>
    </div>
  )
}

/** What kind of thing a partition holds, for its segment's colour: a few
 *  families rather than a colour per filesystem. */
type FsFamily = "linux" | "volume" | "foreign" | "swap" | "other" | "unknown"
const FS_FAMILY: Record<string, FsFamily> = {
  ext2: "linux", ext3: "linux", ext4: "linux", xfs: "linux", btrfs: "linux", f2fs: "linux", jfs: "linux",
  reiserfs: "linux", bcachefs: "linux", nilfs2: "linux",
  linux_raid_member: "volume", LVM2_member: "volume", crypto_LUKS: "volume", zfs_member: "volume", bcache: "volume",
  BitLocker: "volume", ddf_raid_member: "volume", isw_raid_member: "volume", promise_fasttrack_raid_member: "volume",
  adaptec_raid_member: "volume", nvidia_raid_member: "volume",
  ntfs: "foreign", vfat: "foreign", exfat: "foreign", hfs: "foreign", hfsplus: "foreign", apfs: "foreign",
  iso9660: "foreign", udf: "foreign", refs: "foreign",
  swap: "swap",
}
function fsFamily(fs: string | null): FsFamily {
  return fs ? FS_FAMILY[fs] ?? "other" : "unknown"
}

/** blkid's type names, shortened to fit a segment's minimum width. */
const SHORT_FS: Record<string, string> = {
  linux_raid_member: "md", LVM2_member: "lvm", crypto_LUKS: "luks", zfs_member: "zfs",
  vfat: "fat", hfsplus: "hfs+", iso9660: "iso", ddf_raid_member: "raid", isw_raid_member: "raid",
  promise_fasttrack_raid_member: "raid", adaptec_raid_member: "raid", nvidia_raid_member: "raid",
}

function segmentLabel(e: LayoutEntry): string {
  if (e.kind === "free") return "free"
  if (e.stale) return "stale"
  return e.fs_type ? SHORT_FS[e.fs_type] ?? e.fs_type : "unknown"
}

function segmentTitle(e: LayoutEntry): string {
  if (e.kind === "free") return `Unallocated · ${formatBytes(e.size_bytes)}`
  if (e.stale) return [e.device, e.size_bytes !== null && formatBytes(e.size_bytes), STALE_NOTE].filter(Boolean).join(" · ")
  return [
    e.device,
    e.size_bytes !== null && formatBytes(e.size_bytes),
    e.kind === "whole_disk" ? "Whole disk" : e.type,
    e.tier && TIER_LABEL[e.tier],
    e.label,
  ].filter(Boolean).join(" · ")
}

const STALE_NOTE = "Left over in the kernel: the disk has no partition table now. Clears when the table is re-read or at a reboot."

/** A partition's colour in the bar, beside its name in the table. */
function Swatch({ cls }: { cls: string }) {
  return <span className={`sf-swatch ${cls}`} aria-hidden="true" />
}

function NoName() {
  return <span className="sf-no-name">—</span>
}

function plainContents(e: Exclude<LayoutEntry, { kind: "free" }>): string {
  if (e.extended) return "Holds the logical partitions below"
  if (!e.fs_type) return "No recognised filesystem"
  return [e.fs_type, e.mountpoints.length > 0 && `mounted at ${e.mountpoints.join(", ")}`]
    .filter(Boolean).join(" ")
}

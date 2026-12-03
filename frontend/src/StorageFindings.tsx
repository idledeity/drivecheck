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
export function PartitionTable({ layout, findings, label }: { layout: StorageLayout; findings: StorageFinding[]; label?: string }) {
  const rowDevices = new Set(layout.entries.flatMap(e => (e.kind === "free" ? [] : [e.device])))
  const diskFindings = findings.filter(f => !rowDevices.has(f.device))
  const table = layout.table ? TABLE_NAME[layout.table] ?? layout.table.toUpperCase() : null
  return (
    <div className="sf-layout" aria-label={label}>
      <div className="sf-layout-head">
        {table ? `${table} partition table` : "No partition table"}
        {layout.size_bytes !== null && <span className="sf-dim"> · {formatCapacity(layout.size_bytes)}</span>}
      </div>
      {diskFindings.length > 0 && <FindingList findings={diskFindings} />}
      {layout.entries.length > 0 && (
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
            {layout.entries.map(e => <LayoutRow key={e.kind === "free" ? `free-${e.start_bytes}` : e.device} entry={e} findings={findings} />)}
          </tbody>
        </table>
      )}
    </div>
  )
}

function LayoutRow({ entry: e, findings }: { entry: LayoutEntry; findings: StorageFinding[] }) {
  if (e.kind === "free") {
    return (
      <tr className="sf-free">
        <td>—</td><td colSpan={3} className="sf-free-label">Unallocated</td>
        <td className="sf-size-col">{formatBytes(e.size_bytes)}</td><td className="sf-contents-col" />
      </tr>
    )
  }
  const own = findings.filter(f => f.device === e.device)
  return (
    <tr className={e.tier ? `sf-${e.tier}` : undefined}>
      <td className="sf-device">{e.device}</td>
      <td className="sf-tag-cell">
        {e.tier && <span className="sf-tier" title={TIER_LABEL[e.tier]}>{SHORT_TIER[e.tier]}</span>}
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
          : <span className="sf-dim">{plainContents(e)}</span>}
      </td>
    </tr>
  )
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

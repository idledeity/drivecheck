import { formatBytes, formatCapacity } from "./format"
import type { LayoutEntry, StorageFinding, StorageLayout } from "./types"
import { TIER_LABEL } from "./storageSummary"
import "./StorageFindings.css"

/* What's on a drive (backend analysis/storage_membership.py), shown the same
   way wherever it appears: the destructive confirm, the card's storage
   popover, Drive Info. */

/** "md RAID array **hdd-diag:dclab** on sdb1 — array not assembled on this host" */
export function FindingText({ finding: f, showDevice = true }: { finding: StorageFinding; showDevice?: boolean }) {
  return (
    <span className="sf-text">
      {f.kind}{f.name && <> <b>{f.name}</b></>}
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

/** A drive's partitions in disk order, each with what was found on it (its
 *  findings, else its filesystem), and the free space between them. Findings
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
          <thead>
            <tr><th>Partition</th><th>Size</th><th>Type</th><th>Contents</th></tr>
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
        <td>—</td><td>{formatBytes(e.size_bytes)}</td><td colSpan={2}>Unallocated</td>
      </tr>
    )
  }
  const own = findings.filter(f => f.device === e.device)
  return (
    <tr className={e.tier ? `sf-${e.tier}` : undefined}>
      <td className="sf-device">{e.device}</td>
      <td>{e.extended ? "—" : e.size_bytes !== null ? formatBytes(e.size_bytes) : "—"}</td>
      <td>
        {e.kind === "whole_disk" ? "Whole disk" : e.type ?? "—"}
        {e.name && <span className="sf-dim"> “{e.name}”</span>}
      </td>
      <td>
        {own.length > 0
          ? own.map(f => (
              <div key={f.key} className="sf-item">
                <span className="sf-tier">{TIER_LABEL[f.tier]}</span>
                <FindingText finding={f} showDevice={false} />
              </div>
            ))
          : <span className="sf-dim">{plainContents(e)}</span>}
      </td>
    </tr>
  )
}

function plainContents(e: Exclude<LayoutEntry, { kind: "free" }>): string {
  if (e.extended) return "Holds the logical partitions below"
  if (!e.fs_type) return "No recognised filesystem"
  return [e.fs_type, e.label && `“${e.label}”`, e.mountpoints.length > 0 && `mounted at ${e.mountpoints.join(", ")}`]
    .filter(Boolean).join(" ")
}

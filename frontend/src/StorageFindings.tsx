import type { StorageFinding } from "./types"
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

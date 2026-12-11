import { useState } from "react"
import { IconPlugConnectedX } from "@tabler/icons-react"
import type { Drive, RemovedInfo } from "./types"
import AsOf from "./AsOf"
import HealthBadge from "./HealthBadge"
import Serial from "./Serial"
import { makeModel } from "./driveCopyText"
import { formatCapacity } from "./format"
import "./DriveCard.css"
import "./PhantomCard.css"

type Phase = "stopping" | "returning" | "safe" | "unconfirmed" | "gone"

function phaseOf(removed: RemovedInfo | undefined): Phase {
  if (!removed) return "stopping"
  if (removed.returning) return "returning"
  if (!removed.spun_down) return "gone"
  return removed.stopped ? "safe" : "unconfirmed"
}

const TEXT: Record<Phase, { title: string; note?: string }> = {
  stopping: { title: "Spinning down…", note: "Don't pull it yet." },
  returning: { title: "Reconnected", note: "Waiting for the next scan to pick it up." },
  safe: { title: "Safe to remove" },
  unconfirmed: { title: "Detached", note: "The spin-down wasn't confirmed: wait a minute before pulling it." },
  gone: { title: "Disconnected", note: "It wasn't spun down first." },
}

/* The card of a drive that's being spun down, or is gone: what it was as last
   seen, dimmed, in its usual place in the grid, with what happened to it and
   which bay it was in. Nothing can be run on it, so it can't be selected. */
export default function PhantomCard({ drive, onChanged }: {
  /** As last seen; without `removed`, one still spinning down. */
  drive: Drive
  /** It was dismissed or brought back: reload the drives. */
  onChanged: () => Promise<void>
}) {
  const [busy, setBusy] = useState<"restore" | "dismiss" | null>(null)
  const [error, setError] = useState<string | null>(null)
  const { removed } = drive
  const phase = phaseOf(removed)
  const { title, note } = TEXT[phase]
  const where = [drive.bay && `bay ${drive.bay}`, removed?.location].filter(Boolean).join(" · ")
  const name = drive.label ?? makeModel(drive)

  const act = async (action: "restore" | "dismiss") => {
    setBusy(action)
    setError(null)
    const url = `/api/removed-drives/${drive.guid}`
    try {
      const r = action === "restore"
        ? await fetch(`${url}/restore`, { method: "POST" })
        : await fetch(url, { method: "DELETE" })
      if (!r.ok) {
        const body = await r.json().catch(() => null)
        setError(body?.error ?? `Request failed (HTTP ${r.status})`)
      }
    } catch {
      setError("Backend unavailable")
    }
    await onChanged()
    setBusy(null)
  }

  return (
    <div className={`drive-card phantom-card phantom-${phase}`} role="group" aria-label={`${name}: ${title}`}>
      <div className="phantom-faded">
        <div className="dc-r1">
          <div className="dc-r1-id"><span className="phantom-name">{name}</span></div>
          <HealthBadge status={drive.health_status} score={drive.health_pct} />
        </div>
        <div className="dc-traits">
          <div className="dc-traits-left">
            <span className="dc-tv">
              {[drive.drive_type, drive.capacity_bytes != null ? formatCapacity(drive.capacity_bytes) : null, drive.device]
                .filter(Boolean).join(" · ")}
            </span>
          </div>
          {drive.serial && <Serial value={drive.serial} className="dc-serial" />}
        </div>
      </div>
      <div className="phantom-state">
        <div className="phantom-title" role="status">
          <IconPlugConnectedX size={13} aria-hidden="true" />
          <span>{title}</span>
          {removed && <AsOf className="phantom-at" at={removed.at} />}
        </div>
        {where && <div>{where}</div>}
        {note && <div>{note}</div>}
        {removed?.problems.map(p => <div key={p} className="phantom-problem">{p}</div>)}
        {error && <div className="phantom-problem" role="alert">{error}</div>}
      </div>
      {removed && phase !== "returning" && (
        <div className="phantom-actions">
          {removed.spun_down && (
            <button className="tinted-btn tinted-btn-sm tint-cy" disabled={busy !== null} onClick={() => void act("restore")}>
              {busy === "restore" ? "Bringing back…" : "Bring back"}
            </button>
          )}
          <button className="tinted-btn tinted-btn-sm tint-cy" disabled={busy !== null} onClick={() => void act("dismiss")}>
            Dismiss
          </button>
        </div>
      )}
    </div>
  )
}

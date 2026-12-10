import { useCallback, useEffect, useState } from "react"
import type { RemovedDrive, SpinDownState } from "./types"
import "./LitBays.css"

/* Drives being spun down, and those spun down and detached, with the bay to
   pull each from (backend drives/spindown.py). A drive's card goes away once
   it's detached, so this is where it says it's safe to pull, and can be
   brought back. A drive that's back drops off by itself. Hidden when empty. */

const POLL_MS = 5_000

export default function RemovedDrives({ spinDown, onClearFailures }: {
  spinDown: SpinDownState
  onClearFailures: () => void
}) {
  const [removed, setRemoved] = useState<RemovedDrive[]>([])
  const [restoring, setRestoring] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(() =>
    fetch("/api/removed-drives")
      .then(r => (r.ok ? r.json() : null))
      .then((body: { drives?: RemovedDrive[] } | null) => { if (Array.isArray(body?.drives)) setRemoved(body.drives) })
      .catch(() => {}), [])

  // Again at once whenever a spin-down ends (spinDown changes).
  useEffect(() => {
    void load()
    const id = setInterval(load, POLL_MS)
    return () => clearInterval(id)
  }, [load, spinDown])

  const act = async (url: string, method: "POST" | "DELETE") => {
    setError(null)
    try {
      const r = await fetch(url, { method })
      if (!r.ok) {
        const body = await r.json().catch(() => ({}))
        setError(body.error ?? `Request failed (HTTP ${r.status})`)
      }
    } catch {
      setError("Backend unavailable")
    }
    await load()
  }

  const restore = async (guid: string) => {
    setRestoring(guid)
    await act(`/api/removed-drives/${guid}/restore`, "POST")
    setRestoring(null)
  }

  const { pending, failures } = spinDown
  if (removed.length === 0 && pending.length === 0 && failures.length === 0 && !error) return null

  return (
    <div className="lit-bays" role="region" aria-label="Drives to remove">
      {pending.map(name => (
        <div key={name} role="status">Spinning down {name}… don't pull it yet.</div>
      ))}
      {failures.map(f => (
        <div key={f.name} className="lit-bays-warn">Couldn't spin down {f.name}: {f.error}</div>
      ))}
      {failures.length > 0 && (
        <button className="text-link-btn" onClick={onClearFailures}>Dismiss</button>
      )}
      {removed.length > 0 && (
        <ul className="lit-bays-list">
          {removed.map(d => (
            <li key={d.guid} className="lit-bays-row">
              <span className="lit-bays-where">
                <strong>{d.stopped ? "Safe to remove" : "Detached, but the spin-down wasn't confirmed"}</strong>
                {": "}
                {[d.location, d.name, d.serial, d.device].filter(Boolean).join(" · ")}
                {!d.stopped && <span className="lit-bays-warn"> Wait a minute before pulling it.</span>}
                {d.problems.map(p => <span key={p} className="lit-bays-warn"> {p}</span>)}
              </span>
              <button className="tinted-btn tinted-btn-sm tint-cy" disabled={restoring !== null} onClick={() => void restore(d.guid)}>
                {restoring === d.guid ? "Bringing back…" : "Bring back"}
              </button>
              <button className="tinted-btn tinted-btn-sm tint-cy" disabled={restoring === d.guid}
                onClick={() => void act(`/api/removed-drives/${d.guid}`, "DELETE")}>
                Dismiss
              </button>
            </li>
          ))}
        </ul>
      )}
      {error && <div className="lit-bays-warn">{error}</div>}
    </div>
  )
}

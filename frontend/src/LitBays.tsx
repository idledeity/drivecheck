import { useCallback, useEffect, useState } from "react"
import type { BayEnclosure, BayLed, BaySlot, Drive } from "./types"
import "./LocateLight.css"
import "./LitBays.css"

/* Bay lights belong to the bay, not the drive: one left on stays on when its
   drive is pulled, for whatever goes in next, and a drive the kernel hasn't
   linked to its slot (or no drive at all) gives no card to turn it off from.
   So this lists every lit bay LED of every SES enclosure, from the backend's
   cache (GET /api/bay-leds), each with its own Turn off, and says when an
   enclosure isn't answering. Hidden while nothing's lit and every enclosure
   answers. */

type Lit = { enclosure: BayEnclosure; slot: BaySlot; led: BayLed }

const POLL_MS = 10_000

export default function LitBays({ drives }: { drives: Drive[] }) {
  const [enclosures, setEnclosures] = useState<BayEnclosure[]>([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(() =>
    fetch("/api/bay-leds")
      .then(r => (r.ok ? r.json() : null))
      .then((body: { enclosures?: BayEnclosure[] } | null) => { if (Array.isArray(body?.enclosures)) setEnclosures(body.enclosures) })
      .catch(() => {}), [])

  useEffect(() => {
    void load()
    const id = setInterval(load, POLL_MS)
    return () => clearInterval(id)
  }, [load])

  const lit: Lit[] = enclosures.flatMap(enclosure => enclosure.slots.flatMap(slot =>
    (["locate", "fault"] as const).filter(led => slot[led]).map(led => ({ enclosure, slot, led }))))
  const unresponsive = enclosures.filter(e => e.status === "unresponsive")
  if (lit.length === 0 && unresponsive.length === 0) return null

  // One at a time: the enclosure takes them in order anyway.
  const turnOff = async (items: Lit[]) => {
    setBusy(true)
    setError(null)
    for (const { enclosure, slot, led } of items) {
      try {
        const r = await fetch(`/api/bay-leds/${encodeURIComponent(enclosure.name)}/${encodeURIComponent(slot.element)}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ led, on: false }),
        })
        if (!r.ok) {
          const body = await r.json().catch(() => ({}))
          setError(body.error ?? `Couldn't turn the light off (HTTP ${r.status})`)
          break
        }
      } catch {
        setError("Backend unavailable")
        break
      }
    }
    await load()
    setBusy(false)
  }

  const locates = lit.filter(item => item.led === "locate" && item.slot.writable)

  return (
    <div className="lit-bays" role="region" aria-label="Bay lights">
      {unresponsive.map(e => (
        <div key={e.name} className="lit-bays-warn">
          {e.label} isn't answering{e.error ? ` (${e.error})` : ""}: its bay lights are unknown. DriveCheck will try it again later.
        </div>
      ))}
      {lit.length > 0 && (
        <>
          <div className="lit-bays-head">
            <span className="lit-bays-title">Bay lights on</span>
            {locates.length > 1 && (
              <button className="tinted-btn tinted-btn-sm tint-cy" disabled={busy} onClick={() => void turnOff(locates)}>
                Turn off all locate lights
              </button>
            )}
          </div>
          <ul className="lit-bays-list">
            {lit.map(item => (
              <li key={`${item.enclosure.name}/${item.slot.element}/${item.led}`} className="lit-bays-row">
                <span className={`loc-led ${item.led === "fault" ? "loc-fault" : "loc-bay"}`} aria-hidden="true" />
                <span className="lit-bays-led">{item.led === "fault" ? "Fault" : "Locate"}</span>
                <span className="lit-bays-where">
                  {item.enclosure.label} · slot {item.slot.slot ?? item.slot.element} · {occupant(item.slot, drives)}
                </span>
                {item.slot.writable && (
                  <button className="tinted-btn tinted-btn-sm tint-cy" disabled={busy} onClick={() => void turnOff([item])}>
                    Turn off
                  </button>
                )}
              </li>
            ))}
          </ul>
        </>
      )}
      {error && <div className="lit-bays-warn">{error}</div>}
    </div>
  )
}

/** What's in the bay: the drive's device and serial, or "empty". */
function occupant(slot: BaySlot, drives: Drive[]): string {
  if (!slot.device) return "empty"
  const drive = drives.find(d => d.block_device === slot.device || d.block_device === `/dev/${slot.device}`)
  return drive?.serial ? `${slot.device} · ${drive.serial}` : slot.device
}

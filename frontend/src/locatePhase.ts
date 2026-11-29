import { useEffect, useState } from "react"
import type { LocateStatus } from "./types"

/** Whether the drive's light is in a pulse now ("on"), between pulses
 *  ("off"), or not blinking (null). Cycles run from started_at, on the
 *  server's clock: `now` (the server's time when it answered) gives the
 *  browser's offset from it. Re-renders only at each on/off edge. */
export function useLocatePhase(locate: LocateStatus | null): "on" | "off" | null {
  const [phase, setPhase] = useState<"on" | "off" | null>(null)
  const active = locate?.active ? locate : null
  const startedAt = active?.started_at
  const endsAt = active?.ends_at
  const cycleS = active?.cycle_s ?? 0
  // A string so the effect re-runs only when the schedule changes, not on every poll's new array.
  const pulsesKey = active ? JSON.stringify(active.pulses) : ""
  const serverNow = active?.now

  useEffect(() => {
    let timer: number | undefined
    if (!startedAt || !endsAt || !serverNow || !pulsesKey) {
      timer = window.setTimeout(() => setPhase(null), 0)
      return () => clearTimeout(timer)
    }
    const offset = Date.now() - Date.parse(serverNow)
    const start = Date.parse(startedAt) + offset
    const end = Date.parse(endsAt) + offset
    const cycle = cycleS * 1000
    const pulses = (JSON.parse(pulsesKey) as [number, number][]).map(([at, len]) => [at * 1000, (at + len) * 1000])
    const tick = () => {
      const t = Date.now()
      if (t >= end || cycle <= 0 || pulses.length === 0) { setPhase(null); return }
      if (t < start) { setPhase("off"); timer = window.setTimeout(tick, start - t + 5); return }
      const into = (t - start) % cycle
      const pulse = pulses.find(([from, to]) => into >= from && into < to)
      setPhase(pulse ? "on" : "off")
      const nextEdge = pulse ? pulse[1] : (pulses.find(([from]) => from > into)?.[0] ?? cycle + pulses[0][0])
      timer = window.setTimeout(tick, Math.min(nextEdge - into, end - t) + 5)
    }
    timer = window.setTimeout(tick, 0)
    return () => clearTimeout(timer)
  }, [startedAt, endsAt, cycleS, pulsesKey, serverNow])

  return phase
}

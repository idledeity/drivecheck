import { useEffect, useState } from "react"
import type { Drive, LocateStatus } from "./types"
import { useLocatePhase } from "./locatePhase"
import "./LocateLight.css"

/* Locate: the backend blinks a drive's own activity light by reading it in
   bursts (drives/locate.py): a pattern of short and long pulses, then a
   pause, for a minute; drives located together blink in step. The
   drive card's Locate light blinks the same pattern in step, so the card
   and the bay can be matched by eye. */

type LightState = "on" | "off" | "idle" | "error"

function lightState(locate: LocateStatus | null, phase: "on" | "off" | null): LightState {
  if (locate && !locate.active) return "error"
  return phase ?? "idle"
}

const LIGHT_TITLE: Record<LightState, string> = {
  on: "Locating: pulse",
  off: "Locating: between pulses",
  idle: "Locate: blink this drive's activity light",
  error: "Locate stopped",
}

/** The drive card's Locate light: lit cyan while the drive is being read,
 *  dim between bursts, an empty ring when not locating, amber when the last
 *  locate couldn't start or stopped early. */
export default function LocateLight({ locate, phase }: { locate: LocateStatus | null; phase: "on" | "off" | null }) {
  const state = lightState(locate, phase)
  const title = state === "error" && locate && !locate.active ? `${LIGHT_TITLE.error}: ${locate.error}` : LIGHT_TITLE[state]
  return <span className={`loc-led loc-${state}`} aria-label={title} title={title} />
}

/** The Locate light's popover: what it does, its state, start/stop. */
export function LocatePopover({ drive, onLocate }: { drive: Drive; onLocate?: (action: "start" | "stop") => void }) {
  const locate = drive.locate
  const phase = useLocatePhase(locate)
  const blinking = phase !== null
  return (
    <div className="loc-pop">
      <div className="loc-pop-title">Locate</div>
      {drive.bay && <div className="loc-pop-bay">Bay <span>{drive.bay}</span></div>}
      {blinking && locate?.active
        ? <>
            <div className="loc-pop-pattern"><PatternGlyph pattern={locate.pattern} /><span>{patternWords(locate.pattern)}, pause</span></div>
            <div className="loc-pop-text">Blinking this drive's activity light in this pattern, by reading it in bursts. <EndsIn at={locate.ends_at} serverNow={locate.now} /></div>
          </>
        : <div className="loc-pop-text">Blinks this drive's activity light for a minute in a pattern of short and long pulses, by reading it in bursts, so you can spot it in its bay. This card's light blinks with it; drives located together blink in step.</div>}
      {locate && !locate.active && <div className="loc-pop-warn">{locate.error}</div>}
      {onLocate && (
        <div className="loc-pop-actions">
          {blinking
            ? <button className="tinted-btn tinted-btn-sm tint-cy" onClick={e => { e.stopPropagation(); onLocate("stop") }}>Stop</button>
            : <button className="tinted-btn tinted-btn-sm tint-cy" onClick={e => { e.stopPropagation(); onLocate("start") }}>Start</button>}
        </div>
      )}
    </div>
  )
}

/** The pattern drawn as short and long dashes. */
function PatternGlyph({ pattern }: { pattern: string }) {
  return (
    <span className="loc-pat" aria-hidden="true">
      {[...pattern].map((c, i) => <span key={i} className={c === "L" ? "loc-pat-l" : "loc-pat-s"} />)}
    </span>
  )
}

/** "SSL" -> "short, short, long". */
function patternWords(pattern: string): string {
  return [...pattern].map(c => (c === "L" ? "long" : "short")).join(", ")
}

/** "Stops in 42 s.", counting down on the server's clock. */
function EndsIn({ at, serverNow }: { at: string; serverNow: string }) {
  const [left, setLeft] = useState<number | null>(null)
  useEffect(() => {
    const offset = Date.now() - Date.parse(serverNow)
    const update = () => setLeft(Math.max(0, Math.round((Date.parse(at) + offset - Date.now()) / 1000)))
    const first = window.setTimeout(update, 0)
    const id = window.setInterval(update, 1000)
    return () => { clearTimeout(first); clearInterval(id) }
  }, [at, serverNow])
  return left === null ? null : <>Stops in {left} s.</>
}

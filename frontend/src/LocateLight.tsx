import { useEffect, useState } from "react"
import type { BayLed, BayLeds, Drive, LocateStatus } from "./types"
import { useLocatePhase } from "./locatePhase"
import { BAY_LED_SETUP_HINT } from "./bayLeds"
import "./LocateLight.css"

/* Locate: the backend blinks a drive's own activity light by reading it in
   bursts (drives/locate.py): a pattern of short and long pulses, then a
   pause, for a minute; drives located together blink in step. The
   drive card's Locate light blinks the same pattern in step, so the card
   and the bay can be matched by eye.

   Bay LEDs: a drive in an SES enclosure slot also has the bay's own locate
   and fault LEDs (drives/bay_leds.py), separate from the blink: on until
   turned off, so the card's light shows them while on. */

type LightState = "on" | "off" | "idle" | "error" | "bay" | "fault"

function lightState(locate: LocateStatus | null, phase: "on" | "off" | null, bayLeds: BayLeds | null): LightState {
  if (locate && !locate.active) return "error"
  if (phase) return phase
  if (bayLeds?.locate) return "bay"
  if (bayLeds?.fault) return "fault"
  return "idle"
}


const LIGHT_TITLE: Record<LightState, string> = {
  on: "Locating: pulse",
  off: "Locating: between pulses",
  idle: "Locate: blink this drive's activity light",
  error: "Locate stopped",
  bay: "Bay locate LED on",
  fault: "Bay fault LED on",
}

/** The drive card's Locate light: lit cyan while the drive is being read,
 *  dim between bursts, an empty ring when not locating, an amber ring when
 *  the last locate couldn't start or stopped early; a steady cyan ring while
 *  the bay's locate LED is on, solid amber while its fault LED is. */
export default function LocateLight({ locate, phase, bayLeds = null }: { locate: LocateStatus | null; phase: "on" | "off" | null; bayLeds?: BayLeds | null }) {
  const state = lightState(locate, phase, bayLeds)
  const title = state === "error" && locate && !locate.active ? `${LIGHT_TITLE.error}: ${locate.error}` : LIGHT_TITLE[state]
  return <span className={`loc-led loc-${state}`} aria-label={title} title={title} />
}

/** The Locate light's popover: what it does, its state, start/stop; then
 *  the bay's LEDs, when it has them. */
export function LocatePopover({ drive, onLocate, onBayLed }: {
  drive: Drive
  onLocate?: (action: "start" | "stop") => void
  onBayLed?: (led: BayLed, on: boolean) => void
}) {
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
      {drive.bay_leds && <BayLedRows leds={drive.bay_leds} onBayLed={onBayLed} />}
    </div>
  )
}

const BAY_LED_LABEL: Record<BayLed, string> = { locate: "Locate LED", fault: "Fault LED" }

/** The bay's locate and fault LEDs, each with its state and a toggle. */
function BayLedRows({ leds, onBayLed }: { leds: BayLeds; onBayLed?: (led: BayLed, on: boolean) => void }) {
  if (leds.status === "unresponsive") {
    return (
      <>
        <div className="loc-pop-sub">Bay LEDs</div>
        <div className="loc-pop-warn">The enclosure isn't answering, so this bay's LEDs are unknown. DriveCheck will try it again later.</div>
      </>
    )
  }
  if (leds.status === "reading") return null
  const present = (["locate", "fault"] as const).filter(led => leds[led] !== null)
  if (present.length === 0) return null
  return (
    <>
      <div className="loc-pop-sub">Bay LEDs</div>
      {present.map(led => (
        <div key={led} className="loc-pop-row">
          <span className={`loc-led ${leds[led] ? (led === "fault" ? "loc-fault" : "loc-bay") : "loc-idle"}`} aria-hidden="true" />
          <span className="loc-pop-row-label">{BAY_LED_LABEL[led]}</span>
          <span className="loc-pop-row-state">{leds[led] ? "On" : "Off"}</span>
          {onBayLed && leds.writable && (
            <button className="tinted-btn tinted-btn-sm tint-cy"
              onClick={e => { e.stopPropagation(); onBayLed(led, !leds[led]) }}>
              {leds[led] ? "Turn off" : "Turn on"}
            </button>
          )}
        </div>
      ))}
      <div className="loc-pop-text">The bay's own lights: they stay on until turned off, even for the next drive put in the bay.</div>
      {!leds.writable && <div className="loc-pop-warn">{BAY_LED_SETUP_HINT}.</div>}
    </>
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

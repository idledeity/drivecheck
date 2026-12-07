import { formatClock } from "./format"
import type { Job } from "./types"

// Estimated task times, as the Run Task form and queued rows show them: worked out by the
// backend per drive (operations.estimate), summed up here across drives.

/** One drive's estimate for the whole task. `seconds` is null with nothing to
 *  go on; `partial` means it leaves out steps that have no estimate. */
export type DriveEstimate = {
  guid: string
  seconds: number | null
  basis: string | null
  partial?: boolean
}

/** A rough duration: "45s", "12m", "10h 20m", "3d 19h". */
export function formatApproxDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds))
  if (s < 90) return `${s}s`
  const m = Math.round(s / 60)
  if (m < 60) return `${m}m`
  const h = Math.floor(m / 60)
  if (h < 48) return `${h}h ${m % 60}m`
  return `${Math.floor(h / 24)}d ${h % 24}h`
}

/** "10h 20m", or "7h 40m – 19h 40m" when they differ. */
export function formatDurationSpan(values: number[]): string {
  const lo = formatApproxDuration(Math.min(...values))
  const hi = formatApproxDuration(Math.max(...values))
  return lo === hi ? lo : `${lo} – ${hi}`
}

/** A time to come (`t`), relative to `now` (both ms): the clock time today
 *  ("14:05"), with the weekday within the week ("Tue 14:05"), else with the
 *  date ("Dec 8, 14:05"). */
export function formatFutureTime(t: number, now: number): string {
  const d = new Date(t)
  const time = d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })
  if (d.toDateString() === new Date(now).toDateString()) return time
  if (t - now < 6 * 86400_000) return `${d.toLocaleDateString(undefined, { weekday: "short" })} ${time}`
  return `${d.toLocaleDateString(undefined, { month: "short", day: "numeric" })}, ${time}`
}

/** The estimate line's text, or null when there are no drives. */
export function estimateSummary(estimates: DriveEstimate[], now: number): string | null {
  if (estimates.length === 0) return null
  const known = estimates.filter(e => e.seconds !== null)
  const missing = estimates.length - known.length
  if (known.length === 0) {
    return `No time estimate: nothing to go on for ${estimates.length === 1 ? "this drive" : "these drives"} yet`
  }
  const seconds = known.map(e => e.seconds!)
  const longest = known.reduce((a, b) => (b.seconds! > a.seconds! ? b : a))
  const parts = [`Takes ${longest.partial ? "at least " : "about "}${formatDurationSpan(seconds)}`]
  // A partial longest says nothing about when everything ends.
  if (!longest.partial) {
    parts.push(`${known.length > 1 ? "all " : ""}done around ${formatFutureTime(now + longest.seconds! * 1000, now)}`)
  }
  if (missing > 0) parts.push(`no estimate for ${missing} drive${missing === 1 ? "" : "s"}`)
  return parts.join(" · ")
}

/** What the (i) next to the line explains: the basis for one drive, or each
 *  drive's time, under each basis they share. `name` gives a drive's display name. */
export function estimateDetails(estimates: DriveEstimate[], name: (guid: string) => string, footer?: string): string {
  let lines: (string | null)[]
  if (estimates.length === 1) {
    lines = [estimates[0].basis ?? (estimates[0].seconds === null ? "Nothing to work it out from yet." : null)]
  } else {
    const byBasis = new Map<string | null, DriveEstimate[]>()
    for (const e of estimates) byBasis.set(e.basis, [...(byBasis.get(e.basis) ?? []), e])
    // Drives with no estimate (no basis) last.
    const groups = [...byBasis].sort(([a], [b]) => Number(a === null) - Number(b === null))
    lines = groups.flatMap(([basis, group], i) => [
      ...(i > 0 ? [""] : []),
      ...(basis !== null ? [basis] : []),
      ...group.map(e => {
        const time = e.seconds === null ? "no estimate" : `${e.partial ? "at least " : ""}${formatApproxDuration(e.seconds)}`
        return `• ${name(e.guid)}: ${time}`
      }),
    ])
  }
  const notes = [
    ...(estimates.some(e => e.partial) ? ["Steps with nothing to go on aren't counted."] : []),
    ...(footer ? [footer] : []),
  ]
  if (notes.length) lines.push(...(estimates.length > 1 ? [""] : []), ...notes)
  return lines.filter(line => line !== null).join("\n").trim()
}

/** A queued task's time, for its row: when it should start, if that can be
 *  estimated, else when it was queued. `title` gives the other one. */
export function queuedTime(createdAt: string, estimatedStart: string | null, now: number): { text: string; title: string } {
  const at = formatClock(createdAt)
  const queued = `Queued ${at}`
  if (estimatedStart === null) return { text: `queued ${at}`, title: `${queued}; no estimate of when it starts` }
  const start = new Date(estimatedStart).getTime()
  // Due now, or overdue: the estimates ahead of it ran long.
  const text = start - now < 60_000 ? "starts soon" : `starts ~${formatFutureTime(start, now)}`
  return { text, title: `${queued}; estimated start, from the estimates of the tasks ahead of it` }
}

/** How long a batch has left: its running step's time left (`runningLeft`)
 *  plus each queued step's own estimate. Steps run back to back once a batch
 *  starts, so no waiting is added. `partial` when a step has nothing to go on
 *  (left out of the sum); null when none has. */
export function batchTimeLeft(steps: Job[], runningLeft: number | null): { seconds: number; partial: boolean } | null {
  let seconds = 0, known = 0, partial = false
  for (const job of steps) {
    const part = job.status === "running" ? runningLeft
      : job.status === "queued" ? job.estimated_seconds ?? null
      : undefined
    if (part === undefined) continue
    if (part === null) partial = true
    else { seconds += part; known++ }
  }
  return known === 0 ? null : { seconds, partial }
}

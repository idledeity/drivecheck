import { useEffect, useState } from "react"
import type { Job } from "./types"
import { formatDuration } from "./format"

/**
 * How long a running job has been going and how long it has left, kept live:
 * ticks once a second while the job runs, since polled job data only changes
 * every few seconds at best. Everything is null when the job isn't running.
 *
 * `text` is the "4m 10s · 12m 33s left" line both the drive card and job
 * rows show ("—" for the remaining part while there's no estimate yet).
 */
export function useJobTiming(job: Job | undefined) {
  const running = job?.status === "running"
  const now = useSecondTick(running)

  const elapsedSeconds = running && job.started_at
    ? (now - new Date(job.started_at).getTime()) / 1000
    : null
  // The backend already fills this in (operation's own estimate, or a
  // percent/elapsed extrapolation) — see JobRegistry.get_progress().
  const remainingSeconds = useTickDown(running ? job.progress.eta_seconds ?? null : null, job?.progress.received_at, now)
  const text = elapsedSeconds !== null
    ? `${formatDuration(elapsedSeconds)} · ${remainingSeconds !== null ? `${formatDuration(remainingSeconds)} left` : "—"}`
    : null

  return { elapsedSeconds, remainingSeconds, text }
}

/** A polled "seconds left" estimate, counting down once a second between
 *  polls instead of sitting still until the next one arrives. */
export function useCountdown(seconds: number | null, receivedAt?: number): number | null {
  return useTickDown(seconds, receivedAt, useSecondTick(seconds !== null))
}

/** The current time (ms), re-rendering every second while `live`. */
function useSecondTick(live: boolean): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!live) return
    const id = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(id)
  }, [live])
  return now
}

/** `seconds` less the time since it arrived, floored at 0. A new value
 *  restarts the count from its poll's arrival; the same value polled again
 *  keeps counting from when it first came in (an operation's own estimate can
 *  sit unchanged for minutes). Without an arrival stamp the count starts at
 *  the last tick. */
function useTickDown(seconds: number | null, receivedAt: number | undefined, now: number): number | null {
  const [anchor, setAnchor] = useState({ seconds, at: receivedAt ?? now })
  if (anchor.seconds !== seconds) {
    setAnchor({ seconds, at: receivedAt ?? now })
    return seconds
  }
  return seconds === null ? null : Math.max(0, seconds - Math.max(0, now - anchor.at) / 1000)
}

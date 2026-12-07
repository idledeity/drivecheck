import { describe, expect, it } from 'vitest'
import { batchTimeLeft, estimateDetails, estimateSummary, formatApproxDuration, formatDurationSpan, formatFutureTime, queuedTime } from './taskEstimate'
import { makeJob } from './test/fixtures'

const NOW = new Date(2026, 10, 30, 14, 0).getTime()  // Mon 30 Nov 2026, 14:00 local
const clock = (t: number) => new Date(t).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })

describe('formatApproxDuration', () => {
  it('rounds to what matters at each scale', () => {
    expect(formatApproxDuration(45)).toBe('45s')
    expect(formatApproxDuration(125)).toBe('2m')
    expect(formatApproxDuration(37184)).toBe('10h 20m')
    expect(formatApproxDuration(327484)).toBe('3d 18h')
  })

  it('shows a span only when the ends differ', () => {
    expect(formatDurationSpan([600, 610])).toBe('10m')
    expect(formatDurationSpan([27627, 70585])).toBe('7h 40m – 19h 36m')
  })
})

describe('formatFutureTime', () => {
  it('gives the day only when it is not today', () => {
    const later = NOW + 3 * 3600_000
    expect(formatFutureTime(later, NOW)).toBe(clock(later))
    const tomorrow = NOW + 20 * 3600_000
    expect(formatFutureTime(tomorrow, NOW)).toMatch(new RegExp(`^\\S+ ${clock(tomorrow)}$`))
    const weeks = NOW + 20 * 86400_000
    expect(formatFutureTime(weeks, NOW)).toContain(', ')
  })
})

describe('estimateSummary', () => {
  it('gives one drive its time and finish', () => {
    expect(estimateSummary([{ guid: 'a', seconds: 3600, basis: 'x' }], NOW))
      .toBe(`Takes about 1h 0m · done around ${clock(NOW + 3600_000)}`)
  })

  it('spans several drives, finishing with the longest, and counts those without one', () => {
    const text = estimateSummary([
      { guid: 'a', seconds: 1800, basis: null },
      { guid: 'b', seconds: 3600, basis: null },
      { guid: 'c', seconds: null, basis: null },
    ], NOW)
    expect(text).toBe(`Takes about 30m – 1h 0m · all done around ${clock(NOW + 3600_000)} · no estimate for 1 drive`)
  })

  it('says "at least" and gives no finish when the longest leaves steps out', () => {
    expect(estimateSummary([{ guid: 'a', seconds: 3600, basis: null, partial: true }], NOW)).toBe('Takes at least 1h 0m')
  })

  it('says when there is nothing to go on', () => {
    expect(estimateSummary([{ guid: 'a', seconds: null, basis: null }], NOW))
      .toBe('No time estimate: nothing to go on for this drive yet')
    expect(estimateSummary([], NOW)).toBeNull()
  })
})

describe('estimateDetails', () => {
  it('is the basis for one drive, and each drive\'s time under its basis for several', () => {
    expect(estimateDetails([{ guid: 'a', seconds: 60, basis: 'Its Duration setting.' }], g => g)).toBe('Its Duration setting.')
    expect(estimateDetails([
      { guid: 'a', seconds: 3600, basis: 'From its last run.' },
      { guid: 'b', seconds: null, basis: null },
      { guid: 'c', seconds: 7200, basis: 'From its last run.' },
      { guid: 'd', seconds: 60, basis: 'Stated.' },
    ], g => `Drive ${g}`, 'Footer.')).toBe(
      'From its last run.\n• Drive a: 1h 0m\n• Drive c: 2h 0m\n\nStated.\n• Drive d: 60s\n\n• Drive b: no estimate\n\nFooter.')
  })
})

describe('queuedTime', () => {
  it('gives the estimated start, "soon" when it is due, else when it was queued', () => {
    const created = new Date(NOW - 3600_000).toISOString()
    expect(queuedTime(created, new Date(NOW + 2 * 3600_000).toISOString(), NOW).text).toBe(`starts ~${clock(NOW + 2 * 3600_000)}`)
    expect(queuedTime(created, new Date(NOW - 60_000).toISOString(), NOW).text).toBe('starts soon')
    expect(queuedTime(created, null, NOW)).toEqual({ text: `queued ${clock(NOW - 3600_000)}`, title: `Queued ${clock(NOW - 3600_000)}; no estimate of when it starts` })
  })
})

describe('batchTimeLeft', () => {
  const done = makeJob({ status: 'completed' })
  const skipped = makeJob({ status: 'skipped' })
  const running = makeJob({ status: 'running' })
  const queued = (s: number | null) => makeJob({ status: 'queued', estimated_seconds: s })

  it("adds the running step's time left to each queued step's estimate", () => {
    expect(batchTimeLeft([done, running, queued(3600), skipped], 600)).toEqual({ seconds: 4200, partial: false })
  })

  it('sums only the queued steps between steps', () => {
    expect(batchTimeLeft([done, queued(100), queued(200)], null)).toEqual({ seconds: 300, partial: false })
  })

  it('is partial when a step has nothing to go on, and null when none has', () => {
    expect(batchTimeLeft([running, queued(3600)], null)).toEqual({ seconds: 3600, partial: true })
    expect(batchTimeLeft([running, queued(null)], 60)).toEqual({ seconds: 60, partial: true })
    expect(batchTimeLeft([running, queued(null)], null)).toBeNull()
    expect(batchTimeLeft([done, skipped], null)).toBeNull()
  })
})

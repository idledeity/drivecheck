import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useLocatePhase } from './locatePhase'
import type { LocateStatus } from './types'

const T0 = Date.parse('2026-11-26T12:00:00Z')

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(T0)
})
afterEach(() => vi.useRealTimers())

const active = (serverNow: number, over: Partial<LocateStatus> = {}): LocateStatus => ({
  active: true,
  started_at: new Date(T0).toISOString(),
  ends_at: new Date(T0 + 4000).toISOString(),
  // S L: on 0-0.3 s, off, on 0.7-1.6 s, off until the 2.5 s cycle repeats.
  pattern: 'SL',
  pulses: [[0, 0.3], [0.7, 0.9]],
  cycle_s: 2.5,
  now: new Date(serverNow).toISOString(),
  ...over,
} as LocateStatus)

const settle = (ms: number) => act(() => { vi.advanceTimersByTime(ms) })

describe('useLocatePhase', () => {
  it("follows the pattern's pulses from started_at, cycle after cycle, then stops at ends_at", () => {
    const { result } = renderHook(() => useLocatePhase(active(T0)))
    const seen: (string | null)[] = []
    for (const at of [10, 400, 800, 1700, 2600, 3000, 3300, 4100]) {
      settle(at - (seen.length ? [10, 400, 800, 1700, 2600, 3000, 3300, 4100][seen.length - 1] : 0))
      seen.push(result.current)
    }
    //          S     gap    L     pause  S(2)  gap    L(2)  ended
    expect(seen).toEqual(['on', 'off', 'on', 'off', 'on', 'off', 'on', null])
  })

  it("keeps step on the server's clock when the browser's is off", () => {
    // The server is 0.5 s ahead: by its clock the run is 0.5 s in, between S and L.
    const { result } = renderHook(() => useLocatePhase(active(T0 + 500)))
    settle(10)
    expect(result.current).toBe('off')
    settle(250)
    expect(result.current).toBe('on')
  })

  it('is null when not locating or after an error', () => {
    const { result, rerender } = renderHook(({ s }: { s: LocateStatus | null }) => useLocatePhase(s), { initialProps: { s: null as LocateStatus | null } })
    settle(10)
    expect(result.current).toBeNull()
    rerender({ s: { active: false, ended_at: new Date(T0).toISOString(), error: 'nope', now: new Date(T0).toISOString() } })
    settle(10)
    expect(result.current).toBeNull()
  })
})

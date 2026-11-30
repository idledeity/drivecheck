import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useJobTiming } from './useJobTiming'
import { makeJob } from './test/fixtures'
import type { Job } from './types'

const T0 = new Date('2026-11-30T12:00:00Z').getTime()

const runningJob = (eta: number | null, receivedAt: number) => makeJob({
  status: 'running', started_at: '2026-11-30T11:50:00Z',
  progress: { percent: 50, message: null, eta_seconds: eta, received_at: receivedAt },
})

describe('useJobTiming remaining time', () => {
  beforeEach(() => { vi.useFakeTimers(); vi.setSystemTime(T0) })
  afterEach(() => { vi.useRealTimers() })

  it('counts down between polls from when the estimate arrived', () => {
    const { result } = renderHook(({ job }) => useJobTiming(job), { initialProps: { job: runningJob(600, T0) as Job } })
    expect(result.current.remainingSeconds).toBe(600)
    act(() => { vi.advanceTimersByTime(3000) })
    expect(result.current.remainingSeconds).toBe(597)
  })

  it('restarts from a new estimate, but keeps counting through a repeated one', () => {
    const { result, rerender } = renderHook(({ job }) => useJobTiming(job), { initialProps: { job: runningJob(600, T0) as Job } })
    act(() => { vi.advanceTimersByTime(2000) })
    rerender({ job: runningJob(600, T0 + 2000) })  // same estimate polled again
    act(() => { vi.advanceTimersByTime(2000) })
    expect(result.current.remainingSeconds).toBe(596)
    rerender({ job: runningJob(900, T0 + 4000) })  // a fresh estimate
    expect(result.current.remainingSeconds).toBe(900)
    act(() => { vi.advanceTimersByTime(1000) })
    expect(result.current.remainingSeconds).toBe(899)
  })

  it('stops at zero and stays null without an estimate', () => {
    const { result, rerender } = renderHook(({ job }) => useJobTiming(job), { initialProps: { job: runningJob(2, T0) as Job } })
    act(() => { vi.advanceTimersByTime(5000) })
    expect(result.current.remainingSeconds).toBe(0)
    rerender({ job: runningJob(null, T0 + 5000) })
    expect(result.current.remainingSeconds).toBeNull()
    expect(result.current.text).toMatch(/· —$/)
  })
})

import { act } from 'react'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import DriveCard from './DriveCard'
import { JobsContext } from './jobsContext'
import ConfirmProvider from './ConfirmProvider'
import { fetchJsonResponse, makeDrive, makeJob } from './test/fixtures'
import type { SelfTestCoverage, SelfTestEntry } from './types'

function mockMatchMedia(matches: boolean) {
  vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
    matches,
    media: query,
    onchange: null,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })))
}

beforeEach(() => {
  // Default to a touch-like device (no hover) — that path drives popovers
  // via plain clicks, which is far simpler to test deterministically than
  // the hover-intent timer path. A handful of tests below override this.
  mockMatchMedia(false)
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

function renderCard(props: Partial<Parameters<typeof DriveCard>[0]> = {}) {
  const onSelect = vi.fn()
  const onSelectToggle = vi.fn()
  render(<DriveCard
    drive={makeDrive()}
    selected={false}
    onSelect={onSelect}
    onSelectToggle={onSelectToggle}
    queuedJobs={[]}
    {...props}
  />)
  return { onSelect, onSelectToggle }
}

describe('health badge', () => {
  it.each([
    ['Healthy', 'Healthy', 'green'],
    ['Aging', 'Aging', 'aging'],
    ['Degraded', 'Degraded', 'warn'],
    ['Failing', 'Failing', 'red'],
    ['Critical', 'Critical', 'critical'],
  ] as const)('shows "%s" as "%s" in its own color', (status, label, color) => {
    renderCard({ drive: makeDrive({ health_status: status }) })
    expect(screen.getByText(label).closest('.health-badge')).toHaveClass(`health-badge-${color}`)
    expect(screen.getByText(label).closest('.drive-card')).toHaveClass(`bar-${color}`)
  })

  it('shows the score beside the status, and none when unrated', () => {
    renderCard({ drive: makeDrive({ health_status: 'Aging', health_pct: 90 }) })
    expect(screen.getByText('Aging').closest('.health-badge')).toHaveTextContent('Aging90')
    cleanup()
    renderCard({ drive: makeDrive({ health_status: null, health_pct: null }) })
    expect(screen.getByText('Unrated').closest('.health-badge')!.querySelector('.health-badge-score')).toBeNull()
  })

  it('shows Unrated when health_status is null', () => {
    renderCard({ drive: makeDrive({ health_status: null }) })
    expect(screen.getByText('Unrated')).toBeInTheDocument()
  })
})

describe('identity row', () => {
  it('renders manufacturer and model', () => {
    renderCard({ drive: makeDrive({ manufacturer: 'Acme', model: 'ModelX' }) })
    expect(screen.getByText('Acme')).toBeInTheDocument()
    expect(screen.getByText('ModelX')).toBeInTheDocument()
  })

  it('falls back to the device path when model is null', () => {
    renderCard({ drive: makeDrive({ model: null, device: '/dev/sdz' }) })
    expect(document.querySelector('.dc-model')).toHaveTextContent('/dev/sdz')
  })

  it('omits capacity in the identity row when null', () => {
    renderCard({ drive: makeDrive({ capacity_bytes: null }) })
    expect(screen.queryByText(/TB|GB|MB/)).not.toBeInTheDocument()
  })
})

describe('selection', () => {
  it('calls onSelect when the card is clicked on hover-capable devices', async () => {
    mockMatchMedia(true)
    const { onSelect } = renderCard()
    await userEvent.click(screen.getByText('ModelX'))
    expect(onSelect).toHaveBeenCalledOnce()
  })

  it('adds the selected class when selected', () => {
    renderCard({ selected: true })
    expect(screen.getByText('ModelX').closest('.drive-card')).toHaveClass('sel')
  })
})

describe('label display', () => {
  it('shows the label when the drive has one', () => {
    renderCard({ drive: makeDrive({ label: 'NAS pool' }) })
    expect(screen.getByText('(NAS pool)')).toBeInTheDocument()
  })

  it('shows nothing for the label when the drive has none', () => {
    renderCard({ drive: makeDrive({ label: null }) })
    expect(document.querySelector('.dc-label')).not.toBeInTheDocument()
  })
})

describe('traits row', () => {
  it('renders drive type, rpm, and bus when present', () => {
    renderCard({ drive: makeDrive({ drive_type: 'HDD', rpm: 7200, bus: 'SATA III' }) })
    expect(screen.getByText('HDD')).toBeInTheDocument()
    expect(screen.getByText('7.2k RPM')).toBeInTheDocument()
    expect(screen.getByText('SATA III')).toBeInTheDocument()
  })

  it('omits rpm for drives without one (e.g. SSDs)', () => {
    renderCard({ drive: makeDrive({ rpm: null }) })
    expect(screen.queryByText(/RPM/)).not.toBeInTheDocument()
  })
})

describe('state row', () => {
  it('shows the device path', () => {
    renderCard({ drive: makeDrive({ device: '/dev/sdq' }) })
    expect(screen.getByText('/dev/sdq')).toBeInTheDocument()
  })

  it('prefers live vitals temp over the polled temp', () => {
    renderCard({ drive: makeDrive({ temp: 30, vitals: {
      temp: 50, temp_source: 'smartctl', captured_at: null,
      io: { read_iops: null, write_iops: null, read_bytes_per_sec: null, write_bytes_per_sec: null, busy_pct: null },
    } }) })
    expect(screen.getByText('50°C')).toBeInTheDocument()
  })

  it('falls back to the polled temp when vitals has none', () => {
    renderCard({ drive: makeDrive({ temp: 30 }) })
    expect(screen.getByText('30°C')).toBeInTheDocument()
  })

  it('marks temp hot when signal_flags.temp is warn', () => {
    renderCard({ drive: makeDrive({ temp: 55, signal_flags: { temp: 'warn' } }) })
    expect(screen.getByText('55°C')).toHaveClass('hot')
  })

  it('shows mounted vs unmounted status', () => {
    renderCard({ drive: makeDrive({ is_mounted: true }) })
    expect(screen.getByText('mounted')).toBeInTheDocument()
    renderCard({ drive: makeDrive({ is_mounted: false }) })
    expect(screen.getByText('unmounted')).toBeInTheDocument()
  })

  it("names what's on the drive once storage has been read", () => {
    const finding = (tier: 'in_use' | 'member' | 'data', kind: string) =>
      ({ tier, device: 'sdb1', kind, name: null, detail: '', key: `sdb1:${kind}` })
    const storage = (...findings: ReturnType<typeof finding>[]) =>
      ({ tier: findings[0]?.tier ?? null, findings, read_at: '2026-12-01T00:00:00+00:00' })
    const cases: [ReturnType<typeof storage>, string][] = [
      [storage(finding('in_use', 'Mounted filesystem')), 'mounted'],
      [storage(finding('in_use', 'Active swap')), 'swap'],
      [storage(finding('in_use', 'md RAID array')), 'in use'],
      [storage(finding('member', 'ZFS pool')), 'array member'],
      [storage(finding('data', 'Filesystem')), 'has data'],
      [storage(), 'empty'],
    ]
    for (const [s, label] of cases) {
      renderCard({ drive: makeDrive({ storage: s }) })
      expect(screen.getByText(label)).toBeInTheDocument()
      cleanup()
    }
  })
})

describe('task zone', () => {
  it('shows Idle when there is no job', () => {
    renderCard({ job: undefined })
    expect(screen.getByText('Idle')).toBeInTheDocument()
  })

  it("shows an idle drive's last task: its pill, outcome and how long it ran", () => {
    renderCard({ lastTask: [makeJob({
      status: 'completed', operation_name: 'Full Read Test', summary: '0 errors',
      started_at: '2026-01-01T10:00:00', finished_at: '2026-01-01T12:30:00',
    })] })
    expect(screen.getByText('Idle')).toBeInTheDocument()
    expect(screen.getByText('· Last task')).toBeInTheDocument()
    expect(document.querySelector('.dc-tz-last .dc-tn-op')).toHaveTextContent('Full Read Test')
    expect(screen.getByText('0 errors')).toBeInTheDocument()
    expect(screen.getByText('ran 2h 30m')).toBeInTheDocument()
  })

  it('shows a last batch as its recipe pill with the steps it completed', () => {
    const batch = { id: 'b1', step: 0, recipe: 'r', recipe_name: 'Initial Scan', params: {}, stop_on_failure: true, smart: null }
    renderCard({ lastTask: [
      makeJob({ id: 's0', status: 'completed', batch, finished_at: '2026-01-01T10:00:00' }),
      makeJob({ id: 's1', status: 'failed', batch: { ...batch, step: 1 }, operation_name: 'Bad Block Scan', finished_at: '2026-01-01T11:00:00' }),
      makeJob({ id: 's2', status: 'skipped', batch: { ...batch, step: 2 }, finished_at: '2026-01-01T11:00:00' }),
    ] })
    expect(document.querySelector('.dc-tz-last .dc-batch-pill')).toHaveTextContent('Initial Scan1/3')
    expect(screen.getByText('Failed at Bad Block Scan · 1 skipped')).toBeInTheDocument()
  })

  it('marks SMART counters that rose: in a running batch\'s pill, and ahead of a last task\'s outcome', () => {
    const rose = { changes: { reallocated: { before: 0, after: 3, change: 3 }, pending: { before: 0, after: 1, change: 1 } }, worsened: ['reallocated', 'pending'], uncompared: [] }
    const batch = { id: 'b1', step: 1, recipe: 'r', recipe_name: 'Initial Scan', params: {}, stop_on_failure: true, smart: { ...rose, from_step: 0, to_step: 0 } }
    renderCard({ job: makeJob({ id: 's1', status: 'running', batch }) })
    const mark = screen.getByRole('button', { name: 'Initial Scan, step 2 of 2' }).querySelector('.dc-smart-rise')
    expect(mark).toHaveTextContent('+3 Realloc +1')
    expect(mark).toHaveAttribute('title', 'Got worse: Reallocated sectors 0 → 3, Pending sectors 0 → 1')
    cleanup()
    renderCard({ lastTask: [makeJob({ status: 'completed', smart: { before: null, after: null, comparison: rose }, finished_at: '2026-01-01T10:00:00' })] })
    expect(document.querySelector('.dc-tz-msg-text .dc-smart-rise')).toHaveTextContent('+3 Realloc +1')
  })

  it('says so when the drive has never run a task', () => {
    renderCard()
    expect(screen.getByText('No tasks run yet')).toBeInTheDocument()
    expect(screen.queryByText('· Last task')).not.toBeInTheDocument()
  })

  it('shows the queued operation name when queued', () => {
    renderCard({ job: makeJob({ status: 'queued', operation_name: 'Full Read Test' }) })
    expect(screen.getByTitle('Queued: Full Read Test')).toHaveTextContent('Full Read Test')
  })

  it("shows a batch step's batch: a pill with its step, and the bar split per step", () => {
    const batch = { id: 'b1', step: 1, recipe: 'initial_scan', recipe_name: 'Initial Scan', params: {}, stop_on_failure: true, smart: null }
    renderCard({
      job: makeJob({ id: 's1', status: 'running', batch, progress: { percent: 40, message: null, eta_seconds: null } }),
      // The batch's last step, then a lone job behind it.
      queuedJobs: [makeJob({ id: 's2', status: 'queued', batch: { ...batch, step: 2 } }), makeJob({ id: 'q', status: 'queued' })],
    })
    expect(screen.getByRole('button', { name: 'Initial Scan, step 2 of 3' })).toHaveTextContent('Initial Scan2/3')
    // Only what's queued after the batch is counted.
    expect(screen.getByRole('button', { name: '+1 queued' })).toBeInTheDocument()
    expect(document.querySelectorAll('.dc-tz-segs > .dc-tz-bar')).toHaveLength(3)
  })

  it('shows a determinate progress bar and percent when running with a known percent', () => {
    renderCard({ job: makeJob({
      status: 'running', operation_name: 'Full Read Test',
      progress: { percent: 42.5, message: null, eta_seconds: null },
    }) })
    expect(screen.getByText('Full Read Test')).toBeInTheDocument()
    expect(screen.getByText('42.5%')).toBeInTheDocument()
  })

  it('shows an indeterminate bar when percent is null', () => {
    renderCard({ job: makeJob({ status: 'running', progress: { percent: null, message: null, eta_seconds: null } }) })
    expect(document.querySelector('.dc-tz-bar-fill.indeterminate')).toBeInTheDocument()
  })

  it('shows the progress message when present', () => {
    renderCard({ job: makeJob({
      status: 'running',
      progress: { percent: 10, message: 'Reading sector 1234', eta_seconds: null },
    }) })
    expect(screen.getByText('Reading sector 1234')).toBeInTheDocument()
  })

  it('shows a queued-count pill when other jobs are queued for this drive', () => {
    renderCard({
      job: makeJob({ status: 'running' }),
      queuedJobs: [makeJob({ id: 'q1' }), makeJob({ id: 'q2' })],
    })
    expect(screen.getByText('2 queued')).toBeInTheDocument()
  })
})

describe('footer signals', () => {
  it('renders the default signal set for a non-SAS drive', () => {
    renderCard({ drive: makeDrive({ drive_type: 'HDD', power_on_hours: 1234 }) })
    expect(screen.getByText('Power-on')).toBeInTheDocument()
    expect(screen.getByText('1,234h')).toBeInTheDocument()
    expect(screen.getByText('Pending')).toBeInTheDocument()
  })

  it('shows power-on hours with those a counter reset took away, as a lower bound', () => {
    renderCard({ drive: makeDrive({ drive_type: 'SAS', power_on_hours: 7168, reset_hours: 60141 }) })
    const value = screen.getByText('≥67,309h')
    expect(value).toHaveAttribute('title', expect.stringContaining('counter was reset'))
  })

  it('renders the SAS signal set (pending, no CRC or load/unload) for SAS drives', () => {
    renderCard({ drive: makeDrive({ drive_type: 'SAS', load_unload_cycles: 99, pending: 108 }) })
    expect(screen.getByText('Pending')).toBeInTheDocument()   // background-scan errors not yet reassigned
    expect(screen.queryByText('Ld/UL')).not.toBeInTheDocument()
    expect(screen.queryByText('CRC Err')).not.toBeInTheDocument()
  })

  it('respects a footerSignals override from settings', () => {
    renderCard({ footerSignals: { default: ['temp'] }, drive: makeDrive({ temp: 40 }) })
    expect(screen.getByText('Temp')).toBeInTheDocument()
    expect(screen.queryByText('Power-on')).not.toBeInTheDocument()
  })

  it('flags a stat as crit based on signal_flags', () => {
    renderCard({ drive: makeDrive({ reallocated: 5, signal_flags: { reallocated: 'crit' } }) })
    expect(screen.getByText('5')).toHaveClass('dc-stat-value', 'sig-crit')
  })

  it('renders read/write throughput', () => {
    renderCard({ drive: makeDrive({ vitals: {
      temp: null, temp_source: null, captured_at: null,
      io: { read_iops: null, write_iops: null, read_bytes_per_sec: 2e6, write_bytes_per_sec: 1e6, busy_pct: null },
    } }) })
    expect(screen.getByText('2.0 MB/s')).toBeInTheDocument()
    expect(screen.getByText('1.0 MB/s')).toBeInTheDocument()
  })
})

describe('popovers (click-only / no-hover device)', () => {
  it("lists what's on the drive from the storage state", async () => {
    renderCard({ drive: makeDrive({ storage: { tier: 'member', read_at: '2026-12-01T00:00:00+00:00', findings: [
      { tier: 'member', device: 'sdi1', kind: 'ZFS pool', name: 'basin', detail: 'pool not imported on this host', key: 'k1' },
      { tier: 'data', device: 'sdi2', kind: 'Filesystem', name: null, detail: 'ntfs, not mounted', key: 'k2' },
    ] } }) })
    await userEvent.click(screen.getByText('array member'))
    await waitFor(() => expect(screen.getByText('On this drive')).toBeInTheDocument())
    expect(screen.getByRole('list')).toHaveTextContent('Array memberZFS pool basin on sdi1 — pool not imported on this host')
  })

  it('shows the partition bar and table when the drive has a layout', async () => {
    const GB = 1e9
    renderCard({ drive: makeDrive({ storage: { tier: 'data', read_at: '2026-12-01T00:00:00+00:00', findings: [], layout: {
      size_bytes: 2e12, table: 'gpt', entries: [
        { kind: 'partition', device: 'sdi1', number: 1, start_bytes: GB, size_bytes: 500 * GB, type: 'Linux filesystem', type_code: null,
          name: null, fs_type: 'ext4', label: 'photos', mountpoints: [], holders: [], swap: false, tier: 'data', extended: false },
        { kind: 'free', start_bytes: 501 * GB, size_bytes: 1.4e12 },
      ] } } }) })
    await userEvent.click(screen.getByText('has data'))
    await waitFor(() => expect(screen.getByText('On this drive')).toBeInTheDocument())
    expect(screen.getByRole('row', { name: /^sdi1/ })).toHaveTextContent('photos')
    expect(document.querySelector('.dc-storage-pop .sf-bar')).not.toBeNull()
  })

  it('opens the task popover on click and shows job details', async () => {
    renderCard({ job: makeJob({
      status: 'running', settings: [{ name: 'passes', label: 'Write/read passes', value: 1 }],
    }) })
    await userEvent.click(document.querySelector('.dc-tz')!)
    await waitFor(() => expect(screen.getByText('Result')).toBeInTheDocument())
    expect(screen.getByText('Write/read passes')).toBeInTheDocument()
  })

  it('toggles the task popover closed on a second click', async () => {
    renderCard({ job: makeJob({ status: 'running' }) })
    const tz = document.querySelector('.dc-tz')!
    await userEvent.click(tz)
    await waitFor(() => expect(screen.getByText('Result')).toBeInTheDocument())
    await userEvent.click(tz)
    expect(screen.queryByText('Result')).not.toBeInTheDocument()
  })

  it('opens the queued popover from the pill, independent of the task popover', async () => {
    renderCard({
      job: makeJob({ status: 'running' }),
      queuedJobs: [makeJob({ id: 'q1', operation_name: 'Sleep (debug)', category: 'Debug' })],
    })
    await userEvent.click(screen.getByText('1 queued'))
    await waitFor(() => expect(screen.getByText('Sleep (debug)')).toBeInTheDocument())
    expect(screen.queryByText('Result')).not.toBeInTheDocument()
  })

  it('closes the popover on an outside click', async () => {
    renderCard({ job: makeJob({ status: 'running' }) })
    await userEvent.click(document.querySelector('.dc-tz')!)
    await waitFor(() => expect(screen.getByText('Result')).toBeInTheDocument())

    await userEvent.click(document.body)
    expect(screen.queryByText('Result')).not.toBeInTheDocument()
  })

  it('lists the unseen results from the complete pill, with how each ended', async () => {
    renderCard({ newResults: [
      makeJob({ id: 'r1', status: 'failed', operation_name: 'Short Test', error: 'Self-test aborted' }),
      makeJob({ id: 'r2', status: 'completed', operation_name: 'Badblocks', summary: 'No bad blocks' }),
    ] })
    await userEvent.click(screen.getByText('2 complete'))
    const popover = document.querySelector('.dc-popover')!
    expect(popover).toHaveTextContent('Short Test')
    expect(popover).toHaveTextContent('Self-test aborted')
    expect(popover).toHaveTextContent('Badblocks')
    expect(popover).toHaveTextContent('No bad blocks')
  })

  // History for one drive ('d1'), as /api/drives/history serves it.
  const history = (guid: string) => ({
    range: '24h', start: '2026-11-13T12:00:00', end: '2026-11-13T12:10:00', bucket_seconds: 60,
    thresholds: { signals: { temp: { warn_gte: 45, crit_gte: null }, load_unload_cycles: { warn_gte: 500000, crit_gte: 700000 } },
                  health: { healthy_gte: 95, aging_gte: 80, degraded_gte: 40, failing_gte: 15 } },
    drives: { [guid]: {
      vitals: { t: ['2026-11-13T12:00:00', '2026-11-13T12:01:00'], temp_avg: [31, 33], temp_min: [31, 33], temp_max: [31, 34],
                read_bps: [0, 0], write_bps: [0, 0], busy_pct: [0, 0] },
      signals: { load_unload_cycles: [{ t: '2026-11-13T12:00:00', value: 3580 }, { t: '2026-11-13T12:05:00', value: 3581 }] },
      health: [{ t: '2026-11-13T12:00:00', health_pct: 87, health_status: 'Degraded' }],
    } },
    jobs: [],
  })
  const stubHistory = (guid: string) => {
    const fetch = vi.fn().mockResolvedValue(fetchJsonResponse(history(guid)))
    vi.stubGlobal('fetch', fetch)
    return fetch
  }

  it('charts a card value\'s history in its popover: temperature', async () => {
    const drive = makeDrive({ guid: 'd1', temp: 33 })
    const fetch = stubHistory('d1')
    renderCard({ drive })
    await userEvent.click(screen.getByText('33°C'))
    const popover = document.querySelector('.dc-popover')!
    expect(popover).toHaveTextContent('Temperature')
    expect(fetch).toHaveBeenCalledWith('/api/drives/history?guids=d1&range=24h', expect.anything())
    await waitFor(() => expect(popover.querySelector('[aria-label="Temperature over time"] .tsc-line')).not.toBeNull())
    expect(popover).toHaveTextContent('hottest 34 °C')
  })

  it('charts a footer counter with history, but not power-on hours', async () => {
    const drive = makeDrive({ guid: 'd1', drive_type: 'SAS', load_unload_cycles: 3581, power_on_hours: 100,
      last_polled_at: new Date(Date.now() - 40 * 60_000).toISOString() })
    stubHistory('d1')
    renderCard({ drive, footerSignals: { SAS: ['power_on_hours', 'load_unload_cycles'] } })
    const stat = (label: string) => screen.getByText(label).closest('.dc-stat')!
    expect(stat('Ld/UL')).toHaveClass('dc-trend')
    expect(stat('Power-on')).not.toHaveClass('dc-trend')
    await userEvent.click(stat('Ld/UL'))
    const popover = document.querySelector('.dc-popover')!
    await waitFor(() => expect(popover.querySelector('[aria-label="Load/unload cycles over time"] .tsc-line')).not.toBeNull())
    expect(popover).toHaveTextContent('+1 in range')
    expect(popover).toHaveTextContent('warning ≥ 500,000')
    // Dated by the SMART read the card's value came from.
    expect(popover.querySelector('.dtp-title')).toHaveTextContent('Load/unload cycles· read 40m ago')
  })

  it('shows the health overview from the health badge, without selecting the card', async () => {
    stubHistory('d1')
    const { onSelectToggle } = renderCard({ drive: makeDrive({ health_pct: 87, health_status: 'Degraded' }) })
    await userEvent.click(screen.getByText('Degraded'))
    const popover = document.querySelector('.dc-popover')!
    expect(popover).toHaveTextContent('87')
    expect(popover).toHaveTextContent('Nothing lowers the score')
    expect(popover).toHaveTextContent('Health score')       // and its history under the overview
    expect(onSelectToggle).not.toHaveBeenCalled()
  })

  function renderWithJobs(job: ReturnType<typeof makeJob>) {
    const cancelJob = vi.fn()
    render(
      <JobsContext.Provider value={{ jobs: [], unseen: [], lastTasks: new Map(), cancelJob, moveJob: vi.fn(), cancelBatch: vi.fn(), moveBatch: vi.fn(), runOperation: vi.fn(), runRecipe: vi.fn(), markJobsSeen: vi.fn() }}><ConfirmProvider>
        <DriveCard drive={makeDrive()} selected={false} onSelect={vi.fn()} onSelectToggle={vi.fn()} job={job} queuedJobs={[]} />
      </ConfirmProvider></JobsContext.Provider>,
    )
    return cancelJob
  }

  it('cancels a running task from its popover after the confirm pop-up, and closes the popover', async () => {
    const cancelJob = renderWithJobs(makeJob({ id: 'j1', status: 'running', operation_name: 'Badblocks' }))
    await userEvent.click(document.querySelector('.dc-tz')!)
    await userEvent.click(within(document.querySelector('.dc-popover') as HTMLElement).getByRole('button', { name: 'Cancel: Badblocks' }))
    expect(cancelJob).not.toHaveBeenCalled()
    await userEvent.click(screen.getByRole('button', { name: 'Cancel task' }))
    expect(cancelJob).toHaveBeenCalledWith('j1')
    expect(document.querySelector('.dc-popover')).not.toBeInTheDocument()
  })

  it('has an × on the task row itself, which asks before ending a running task', async () => {
    const cancelJob = renderWithJobs(makeJob({ id: 'j1', status: 'running', operation_name: 'Badblocks' }))
    await userEvent.click(within(document.querySelector('.dc-tn') as HTMLElement).getByRole('button', { name: 'Cancel: Badblocks' }))
    expect(document.querySelector('.dc-popover')).not.toBeInTheDocument()
    expect(screen.getByRole('alertdialog')).toHaveTextContent('Cancel Badblocks?')
    await userEvent.click(screen.getByRole('button', { name: 'Keep running' }))
    expect(cancelJob).not.toHaveBeenCalled()
  })

  it('cancels a task that is only queued from the task row without asking', async () => {
    const cancelJob = renderWithJobs(makeJob({ id: 'j1', status: 'queued', operation_name: 'Badblocks' }))
    await userEvent.click(within(document.querySelector('.dc-tn') as HTMLElement).getByRole('button', { name: 'Cancel: Badblocks' }))
    expect(cancelJob).toHaveBeenCalledWith('j1')
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
  })

  it('cancels a queued job from the queued popover', async () => {
    const cancelJob = vi.fn()
    render(
      <JobsContext.Provider value={{ jobs: [], unseen: [], lastTasks: new Map(), cancelJob, moveJob: vi.fn(), cancelBatch: vi.fn(), moveBatch: vi.fn(), runOperation: vi.fn(), runRecipe: vi.fn(), markJobsSeen: vi.fn() }}><ConfirmProvider>
        <DriveCard
          drive={makeDrive()} selected={false} onSelect={vi.fn()} onSelectToggle={vi.fn()}
          job={makeJob({ status: 'running' })}
          queuedJobs={[makeJob({ id: 'q1', status: 'queued', operation_name: 'Sleep (debug)' })]}
        />
      </ConfirmProvider></JobsContext.Provider>,
    )
    await userEvent.click(screen.getByText('1 queued'))
    await userEvent.click(within(document.querySelector('.dc-popover') as HTMLElement).getByTitle('Cancel'))
    expect(cancelJob).toHaveBeenCalledWith('q1')
    expect(screen.getByText('Sleep (debug)')).toBeInTheDocument()
  })

  it('does not open a popover for a queued (not running) job from a plain click', async () => {
    renderCard({ job: makeJob({ status: 'queued', category: 'Scan' }) })
    await userEvent.click(document.querySelector('.dc-tz')!)
    await waitFor(() => expect(screen.getByText('Result')).toBeInTheDocument())
  })
})

describe('long press (touch)', () => {
  it('opens the context menu after holding, and the release does not toggle selection', () => {
    vi.useFakeTimers()
    const onContextMenu = vi.fn()
    const { onSelectToggle } = renderCard({ onContextMenu })
    const card = document.querySelector('.drive-card')!
    fireEvent.pointerDown(card, { clientX: 30, clientY: 40 })
    act(() => { vi.advanceTimersByTime(500) })
    expect(onContextMenu).toHaveBeenCalledWith('guid-1', { x: 30, y: 40 })
    fireEvent.pointerUp(card)
    fireEvent.click(card)
    expect(onSelectToggle).not.toHaveBeenCalled()
    fireEvent.click(card)
    expect(onSelectToggle).toHaveBeenCalledOnce()
  })

  it('treats a short press as a tap', () => {
    vi.useFakeTimers()
    const onContextMenu = vi.fn()
    const { onSelectToggle } = renderCard({ onContextMenu })
    const card = document.querySelector('.drive-card')!
    fireEvent.pointerDown(card)
    act(() => { vi.advanceTimersByTime(200) })
    fireEvent.pointerUp(card)
    fireEvent.click(card)
    act(() => { vi.advanceTimersByTime(500) })
    expect(onContextMenu).not.toHaveBeenCalled()
    expect(onSelectToggle).toHaveBeenCalledOnce()
  })
})

describe('popovers (hover-capable device)', () => {
  beforeEach(() => {
    mockMatchMedia(true)
    vi.useFakeTimers({ shouldAdvanceTime: true })
  })

  it('opens the task popover after the hover-intent delay', async () => {
    renderCard({ job: makeJob({ status: 'running', category: 'Scan' }) })
    const tz = document.querySelector('.dc-tz')!
    fireEvent.mouseEnter(tz, { clientX: 10, clientY: 10 })
    expect(screen.queryByText('Result')).not.toBeInTheDocument()

    // The hover-intent timer's setPopover() fires outside any React event
    // handler, so React doesn't know to batch/flush it unless the timer
    // advance itself is wrapped in act().
    await act(async () => { await vi.advanceTimersByTimeAsync(400) })
    expect(screen.getByText('Result')).toBeInTheDocument()
  })

  it('closes the popover on mouse leave', async () => {
    renderCard({ job: makeJob({ status: 'running' }) })
    const tz = document.querySelector('.dc-tz')!
    fireEvent.mouseEnter(tz, { clientX: 10, clientY: 10 })
    await act(async () => { await vi.advanceTimersByTimeAsync(400) })
    expect(screen.getByText('Result')).toBeInTheDocument()

    fireEvent.mouseLeave(tz)
    expect(screen.getByText('Result')).toBeInTheDocument()
    await act(async () => { await vi.advanceTimersByTimeAsync(300) })
    expect(screen.queryByText('Result')).not.toBeInTheDocument()
  })

  it('stays open while the pointer is over the popover', async () => {
    renderCard({ job: makeJob({ status: 'running' }) })
    const tz = document.querySelector('.dc-tz')!
    fireEvent.mouseEnter(tz, { clientX: 10, clientY: 10 })
    await act(async () => { await vi.advanceTimersByTimeAsync(400) })
    fireEvent.mouseLeave(tz)
    fireEvent.mouseEnter(document.querySelector('.dc-popover')!)
    await act(async () => { await vi.advanceTimersByTimeAsync(1000) })
    expect(screen.getByText('Result')).toBeInTheDocument()
  })

  it('opens the queued list, not the task details, when resting on the pill inside the task bar', async () => {
    renderCard({
      job: makeJob({ status: 'running' }),
      queuedJobs: [makeJob({ id: 'q1', operation_name: 'Sleep (debug)', category: 'Debug' })],
    })
    const tz = document.querySelector('.dc-tz')!
    const pill = screen.getByText('1 queued')
    fireEvent.mouseEnter(tz, { clientX: 10, clientY: 10 })
    fireEvent.mouseEnter(pill, { clientX: 200, clientY: 10 })
    fireEvent.mouseMove(pill, { clientX: 201, clientY: 10 })
    await act(async () => { await vi.advanceTimersByTimeAsync(400) })
    expect(screen.getByText('Sleep (debug)')).toBeInTheDocument()
    expect(screen.queryByText('Result')).not.toBeInTheDocument()
  })

  it('clicking the card while hover-capable just selects it, not the popover', async () => {
    const { onSelect } = renderCard({ job: makeJob({ status: 'running' }) })
    fireEvent.click(document.querySelector('.dc-tz')!)
    expect(onSelect).toHaveBeenCalledOnce()
  })

  it('closes its popover, and cancels a pending one, when the drive menu opens', async () => {
    const onContextMenu = vi.fn()
    renderCard({ onContextMenu })
    const badge = screen.getByText('Healthy')
    fireEvent.mouseEnter(badge, { clientX: 10, clientY: 10 })
    await act(async () => { await vi.advanceTimersByTimeAsync(400) })
    expect(document.querySelector('.dc-popover')).toBeInTheDocument()

    fireEvent.contextMenu(badge, { clientX: 10, clientY: 10 })
    expect(onContextMenu).toHaveBeenCalled()
    expect(document.querySelector('.dc-popover')).not.toBeInTheDocument()
  })

  it('opens no popovers while a drive menu is open', async () => {
    renderCard({ menuOpen: true })
    fireEvent.mouseEnter(screen.getByText('Healthy'), { clientX: 10, clientY: 10 })
    await act(async () => { await vi.advanceTimersByTimeAsync(1000) })
    expect(document.querySelector('.dc-popover')).not.toBeInTheDocument()
  })

  describe('complete pill', () => {
    const pill = () => screen.queryByText(/\d+ complete$/)

    it('is absent without unseen results', () => {
      renderCard()
      expect(pill()).not.toBeInTheDocument()
    })

    it('shows on an idle drive', () => {
      renderCard({ newResults: [makeJob({ status: 'failed', operation_name: 'Short Test' })] })
      expect(pill()).toHaveTextContent('1 complete')
    })

    it('sits next to the queued pill while a job runs', () => {
      renderCard({
        job: makeJob({ status: 'running' }),
        queuedJobs: [makeJob({ id: 'q', status: 'queued' })],
        newResults: [makeJob({ id: 'a' }), makeJob({ id: 'b' }), makeJob({ id: 'c' })],
      })
      expect(pill()).toHaveTextContent('3 complete')
      expect(pill()!.closest('button')!.parentElement).toBe(screen.getByRole('button', { name: '1 queued' }).parentElement)
    })

    it('shows while the next job is only queued', () => {
      renderCard({ job: makeJob({ status: 'queued' }), newResults: [makeJob({ id: 'a' })] })
      expect(pill()).toHaveTextContent('1 complete')
    })
  })
})

describe('reading ages', () => {
  const ago = (s: number) => new Date(Date.now() - s * 1000).toISOString()
  const vitals = (s: number) => ({ ...makeDrive().vitals, temp: 34, captured_at: ago(s) })

  it('dates the footer stats with their SMART read in the self-test popover', async () => {
    renderCard({ drive: makeDrive({ last_polled_at: ago(12 * 60) }) })
    expect(document.querySelector('.dc-ft .asof')).toBeNull()      // not on the card itself
    await userEvent.click(screen.getByText('Self-tests'))
    const age = within(document.querySelector('.dc-popover') as HTMLElement).getByText('12m ago')
    expect(age.closest('.stl-pop-read')).toHaveTextContent('SMART read12m ago')
    expect(age).not.toHaveClass('asof-stale')
  })

  it('marks the SMART age overdue past the smart threshold', async () => {
    renderCard({ drive: makeDrive({ last_polled_at: ago(3 * 3600), stale_after_s: { vitals: 60, smart: 3600 } }) })
    await userEvent.click(screen.getByText('Self-tests'))
    expect(screen.getByText('3h ago')).toHaveClass('asof-stale')
  })

  it('gives fresh live values no age', () => {
    const { container } = render(<DriveCard drive={makeDrive({ vitals: vitals(5) })} selected={false}
      onSelect={vi.fn()} onSelectToggle={vi.fn()} queuedJobs={[]} />)
    expect(container.querySelector('.dc-state .asof')).toBeNull()
    expect(container.querySelector('.dc-io')).not.toHaveClass('stale')
  })

  it('shows overdue live values in amber with their age', () => {
    const { container } = render(<DriveCard drive={makeDrive({ vitals: vitals(5 * 60) })} selected={false}
      onSelect={vi.fn()} onSelectToggle={vi.fn()} queuedJobs={[]} />)
    expect(container.querySelector('.dc-state .asof-stale')).toHaveTextContent('5m ago')
    expect(container.querySelector('.dc-io')).toHaveClass('stale')
  })
})

describe('self-test lights', () => {
  const entry = (over: Partial<SelfTestEntry & { recent: boolean | null }> = {}) => ({
    protocol: 'ata' as const, type_code: 2, type: 'Extended offline', kind: 'long' as const,
    result: 'Completed without error', drive_report: 'ok' as const, hours: 900, age_hours: 100,
    in_drive_log: true, lba_first_failure: null, first_seen_at: '2026-01-01T00:00:00',
    last_seen_at: '2026-01-01T00:00:00', recent: true, ...over,
  })
  const coverage = (latest: Partial<SelfTestCoverage['latest']>, hours_reset = false, log_missing = false): SelfTestCoverage =>
    ({ latest: { short: null, conveyance: null, long: null, ...latest }, hours_reset,
       log_seen_at: log_missing ? '2026-11-15T07:00:00' : null, log_missing })
  const lights = () => [...document.querySelectorAll('.dc-tests .stl-led')].map(l => l.className.replace('stl-led ', ''))

  it('shows an empty ring for a kind never run', () => {
    renderCard()
    expect(lights()).toEqual(['stl-none', 'stl-none'])
  })

  it('is green when recent, dim when not, red when the latest failed', () => {
    renderCard({ drive: makeDrive({ self_test_coverage: coverage({
      short: entry({ kind: 'short', recent: false }),
      long: entry({ drive_report: 'failed', recent: true }),
    }) }) })
    expect(lights()).toEqual(['stl-idle', 'stl-fail'])
    cleanup()
    renderCard({ drive: makeDrive({ self_test_coverage: coverage({ short: entry({ kind: 'short' }) }) }) })
    expect(lights()).toEqual(['stl-pass', 'stl-none'])
  })

  it('turns amber, except a known failure, when the drive stopped returning its log', async () => {
    renderCard({ drive: makeDrive({ self_test_coverage: coverage({
      short: entry({ kind: 'short', recent: true }),
      long: entry({ drive_report: 'failed' }),
    }, false, true) }) })
    expect(lights()).toEqual(['stl-unknown', 'stl-fail'])
    await userEvent.click(screen.getByText('Self-tests'))
    const pop = document.querySelector('.dc-popover') as HTMLElement
    expect(pop).toHaveTextContent("The drive hasn't returned its self-test log since")
    expect(pop).not.toHaveTextContent("no longer in the drive's log")
  })

  it('lists every kind in the popover, with ages and tests the drive no longer holds', async () => {
    renderCard({ drive: makeDrive({ self_test_coverage: coverage({
      long: entry({ age_hours: 3350, in_drive_log: false }),
      short: entry({ kind: 'short', age_hours: null, recent: null }),
    }, true) }) })
    await userEvent.click(screen.getByText('Self-tests'))
    const pop = document.querySelector('.dc-popover') as HTMLElement
    const row = (label: string) => within(pop).getByText(label).closest('.stl-row')!
    expect(row('Long (Extended)')).toHaveTextContent('Completed without error3,350 h ago')
    expect(row('Long (Extended)')).toHaveTextContent("no longer in the drive's log")
    expect(row('Short')).toHaveTextContent('age unknown')
    expect(row('Conveyance')).toHaveTextContent('none recorded')
    expect(pop).toHaveTextContent('power-on hours were reset')
  })
})

describe('locate', () => {
  const T0 = Date.parse('2026-11-26T12:00:00Z')
  const locating = {
    active: true as const, started_at: new Date(T0).toISOString(), ends_at: new Date(T0 + 60_000).toISOString(),
    pattern: 'SSL', pulses: [[0, 0.3], [0.7, 0.3], [1.4, 0.9]] as [number, number][], cycle_s: 3.9, now: new Date(T0).toISOString(),
  }

  it('shows nothing of locate while not locating', () => {
    const { container } = render(<DriveCard drive={makeDrive()} selected={false} onSelect={vi.fn()} onSelectToggle={vi.fn()} queuedJobs={[]} />)
    expect(container.querySelector('.dc-sel-locate')).toBeNull()
    expect(container.querySelector('.loc-led')).toBeNull()
  })

  it('turns the selection dot into the Locate light, blinking in step; the health bar stays still', () => {
    vi.useFakeTimers()
    vi.setSystemTime(T0)
    const { container } = render(<DriveCard drive={makeDrive({ locate: locating })} selected={false} onSelect={vi.fn()} onSelectToggle={vi.fn()} queuedJobs={[]} />)
    act(() => { vi.advanceTimersByTime(10) })
    expect(container.querySelector('.dc-sel-locate .loc-led')).toHaveClass('loc-on')
    act(() => { vi.advanceTimersByTime(1000) })
    expect(container.querySelector('.loc-led')).toHaveClass('loc-off')
    expect(container.querySelector('.drive-card')!.className).not.toMatch(/flash|locate/)
  })

  it("the light's popover stops it", () => {
    vi.useFakeTimers()
    vi.setSystemTime(T0)
    const onLocate = vi.fn()
    const { container } = render(<DriveCard drive={makeDrive({ locate: locating, bay: '6' })} selected={false} onSelect={vi.fn()} onSelectToggle={vi.fn()} queuedJobs={[]} onLocate={onLocate} />)
    act(() => { vi.advanceTimersByTime(10) })
    fireEvent.click(container.querySelector('.dc-sel-locate')!)
    act(() => { vi.advanceTimersByTime(10) })
    expect(screen.getByText('Bay')).toHaveTextContent('Bay 6')
    expect(screen.getByText('short, short, long, pause')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Stop' }))
    expect(onLocate).toHaveBeenCalledWith('stop')
  })

  it('an amber light says why locate stopped', () => {
    const { container } = render(<DriveCard
      drive={makeDrive({ locate: { active: false, ended_at: new Date().toISOString(), error: 'DD Read Test is running on this drive.', now: new Date().toISOString() } })}
      selected={false} onSelect={vi.fn()} onSelectToggle={vi.fn()} queuedJobs={[]} onLocate={vi.fn()} />)
    expect(container.querySelector('.loc-led')).toHaveClass('loc-error')
    fireEvent.click(container.querySelector('.dc-sel-locate')!)
    expect(screen.getByText('DD Read Test is running on this drive.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Start' })).toBeInTheDocument()
  })

  it('a bay LED left on keeps the light on the card; its popover turns it off', () => {
    const onBayLed = vi.fn()
    const { container } = render(<DriveCard
      drive={makeDrive({ bay_leds: { locate: true, fault: false, writable: true, status: 'ok' } })}
      selected={false} onSelect={vi.fn()} onSelectToggle={vi.fn()} queuedJobs={[]} onLocate={vi.fn()} onBayLed={onBayLed} />)
    expect(container.querySelector('.dc-sel-locate .loc-led')).toHaveClass('loc-bay')
    fireEvent.click(container.querySelector('.dc-sel-locate')!)
    fireEvent.click(screen.getByRole('button', { name: 'Turn off' }))
    expect(onBayLed).toHaveBeenCalledWith('locate', false)
    fireEvent.click(screen.getByRole('button', { name: 'Turn on' }))
    expect(onBayLed).toHaveBeenCalledWith('fault', true)
  })

  it('a fault LED shows amber; without permission the popover says how to allow it', () => {
    const { container } = render(<DriveCard
      drive={makeDrive({ bay_leds: { locate: false, fault: true, writable: false, status: 'ok' } })}
      selected={false} onSelect={vi.fn()} onSelectToggle={vi.fn()} queuedJobs={[]} onBayLed={vi.fn()} />)
    expect(container.querySelector('.dc-sel-locate .loc-led')).toHaveClass('loc-fault')
    fireEvent.click(container.querySelector('.dc-sel-locate')!)
    expect(screen.getByText(/install-bay-leds\.sh/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Turn (on|off)/ })).toBeNull()
  })

  it('bay LEDs off: no light on the card', () => {
    const { container } = render(<DriveCard drive={makeDrive({ bay_leds: { locate: false, fault: false, writable: true, status: 'ok' } })}
      selected={false} onSelect={vi.fn()} onSelectToggle={vi.fn()} queuedJobs={[]} />)
    expect(container.querySelector('.dc-sel-locate')).toBeNull()
  })
})

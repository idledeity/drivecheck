import type { Drive, Job } from '../types'

// Minimal stand-in for the Response shape the components actually call:
// r.status, r.ok, and r.json(). Not a full Response — just enough surface area.
export function fetchJsonResponse(data: unknown, status = 200) {
  return { status, ok: status >= 200 && status < 300, json: () => Promise.resolve(data) } as Response
}

/** A fetch mock answering by URL: the first route whose key the URL starts
 *  with, else 404. Body is a value, or a function of the request's init. */
export function routeFetch(routes: Record<string, unknown>) {
  return (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const key = Object.keys(routes).find(k => url.startsWith(k))
    if (key === undefined) return Promise.resolve(fetchJsonResponse({ error: 'not found' }, 404))
    const route = routes[key]
    const body = typeof route === 'function' ? route(init) : route
    return Promise.resolve(body instanceof Object && 'ok' in body ? body as Response : fetchJsonResponse(body))
  }
}

export function makeDrive(overrides: Partial<Drive> = {}): Drive {
  return {
    guid: 'guid-1',
    device: '/dev/sda',
    info_name: '/dev/sda',
    block_device: '/dev/sda',
    serial: 'SN123',
    manufacturer: 'Acme',
    manufacturer_short: 'Acme',
    white_label: null,
    model: 'ModelX',
    capacity_bytes: 1_000_000_000_000,
    drive_type: 'HDD',
    form_factor: '3.5 inches',
    rpm: 7200,
    bus: 'SATA III',
    power_on_hours: 1000,
    reset_hours: 0,
    temp: 35,
    reallocated: 0,
    pending: 0,
    load_unload_cycles: null,
    uncorrected: 0,
    crc_errors: null,
    smart_passed: true,
    link_errors: null,
    data_written: null,
    data_read: null,
    health_pct: 100,
    health_status: 'Healthy',
    health_factors: [],
    health_floor: null,
    signal_flags: {},
    last_polled_at: null,
    last_full_read_at: null,
    stale_after_s: { vitals: 60, smart: 43200 },
    self_test_coverage: { latest: { short: null, conveyance: null, long: null }, hours_reset: false, log_seen_at: null, log_missing: false },
    is_mounted: false,
    vitals: {
      temp: null,
      temp_source: null,
      captured_at: null,
      io: { read_iops: null, write_iops: null, read_bytes_per_sec: null, write_bytes_per_sec: null, busy_pct: null },
    },
    label: null,
    locked: false,
    first_seen: "2026-01-01T00:00:00",
    bay: null,
    locate: null,
    bay_leds: null,
    storage: null,
    ...overrides,
  }
}

export function makeJob(overrides: Partial<Job> = {}): Job {
  return {
    id: 'job-1',
    drive_guid: 'guid-1',
    operation: 'dd_read_test',
    operation_name: 'Full Read Test',
    category: 'Test',
    params: {},
    status: 'queued',
    progress: { percent: null, message: null, eta_seconds: null },
    result: null,
    summary: null,
    settings: [],
    error: null,
    created_at: '2026-01-01T00:00:00Z',
    started_at: null,
    finished_at: null,
    smart: { before: null, after: null, comparison: null },
    logs: { raw: null, summary: null },
    queue_position: null,
    estimated_start: null,
    batch: null,
    step_check: null,
    ...overrides,
  }
}

import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import RemovedDrives from './RemovedDrives'
import { fetchJsonResponse } from './test/fixtures'
import type { RemovedDrive } from './types'

const IDLE = { pending: [], failures: [] }
const DRIVE: RemovedDrive = {
  guid: 'g1', name: 'ST6000NM0034', model: 'ST6000NM0034', serial: 'S1', device: 'sdo',
  location: 'EMC ESES Enclosure slot 14', at: '2026-12-10T00:00:00+00:00', stopped: true, problems: [],
}

let drives: RemovedDrive[]
let restoreError: string | null
const fetchMock = vi.fn((url: string, init?: RequestInit) => {
  if (init?.method === 'POST' && restoreError) return Promise.resolve(fetchJsonResponse({ error: restoreError }, 409))
  if (init?.method) drives = []
  return Promise.resolve(fetchJsonResponse(url === '/api/removed-drives' ? { drives } : {}))
})

beforeEach(() => {
  drives = [DRIVE]
  restoreError = null
  fetchMock.mockClear()
  vi.stubGlobal('fetch', fetchMock)
})

describe('RemovedDrives', () => {
  it('shows nothing with nothing removed', async () => {
    drives = []
    const { container } = render(<RemovedDrives spinDown={IDLE} onClearFailures={vi.fn()} />)
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    expect(container).toBeEmptyDOMElement()
  })

  it('says which bay is safe to pull', async () => {
    render(<RemovedDrives spinDown={IDLE} onClearFailures={vi.fn()} />)
    expect(await screen.findByText('Safe to remove')).toBeInTheDocument()
    expect(screen.getByRole('listitem')).toHaveTextContent('EMC ESES Enclosure slot 14 · ST6000NM0034 · S1 · sdo')
  })

  it("doesn't call it safe when the stop wasn't confirmed", async () => {
    drives = [{ ...DRIVE, stopped: false, problems: ['Start/Stop Unit failed'] }]
    render(<RemovedDrives spinDown={IDLE} onClearFailures={vi.fn()} />)
    expect(await screen.findByText(/wasn't confirmed/)).toBeInTheDocument()
    expect(screen.queryByText('Safe to remove')).not.toBeInTheDocument()
    expect(screen.getByText('Start/Stop Unit failed')).toBeInTheDocument()
  })

  it.each([
    ['Bring back', '/api/removed-drives/g1/restore', 'POST'],
    ['Dismiss', '/api/removed-drives/g1', 'DELETE'],
  ])('%s', async (name, url, method) => {
    render(<RemovedDrives spinDown={IDLE} onClearFailures={vi.fn()} />)
    await userEvent.click(await screen.findByRole('button', { name }))
    expect(fetchMock).toHaveBeenCalledWith(url, { method })
    await waitFor(() => expect(screen.queryByText('Safe to remove')).not.toBeInTheDocument())
  })

  it('keeps the drive and says why when it does not come back', async () => {
    restoreError = "It hasn't come back yet."
    render(<RemovedDrives spinDown={IDLE} onClearFailures={vi.fn()} />)
    await userEvent.click(await screen.findByRole('button', { name: 'Bring back' }))
    expect(await screen.findByText("It hasn't come back yet.")).toBeInTheDocument()
    expect(screen.getByText('Safe to remove')).toBeInTheDocument()
  })

  it('shows spin-downs under way and refused', () => {
    drives = []
    render(<RemovedDrives spinDown={{ pending: ['A'], failures: [{ name: 'B', error: 'The drive is in use' }] }} onClearFailures={vi.fn()} />)
    expect(screen.getByRole('status')).toHaveTextContent("Spinning down A… don't pull it yet.")
    expect(screen.getByText("Couldn't spin down B: The drive is in use")).toBeInTheDocument()
  })
})

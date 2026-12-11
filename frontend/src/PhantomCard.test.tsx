import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import PhantomCard from './PhantomCard'
import { fetchJsonResponse, makeDrive } from './test/fixtures'
import type { RemovedInfo } from './types'

const fetchMock = vi.fn()
const onChanged = vi.fn(() => Promise.resolve())

beforeEach(() => {
  fetchMock.mockReset().mockResolvedValue(fetchJsonResponse({}))
  onChanged.mockClear()
  vi.stubGlobal('fetch', fetchMock)
})

function show(removed: Partial<RemovedInfo> | undefined) {
  render(<PhantomCard onChanged={onChanged} drive={makeDrive({
    serial: 'S1', bay: '3',
    removed: removed && { at: new Date().toISOString(), spun_down: true, stopped: true, problems: [], location: 'EMC slot 14', returning: false, ...removed },
  })} />)
}

describe('PhantomCard', () => {
  it('says a spun-down drive is safe to remove, and where it is', () => {
    show({})
    expect(screen.getByRole('status')).toHaveTextContent('Safe to remove')
    expect(screen.getByText('bay 3 · EMC slot 14')).toBeInTheDocument()
    expect(screen.getByText('S1')).toBeInTheDocument()
  })

  it.each([
    ['still spinning down', undefined, "Spinning down…"],
    ['without a confirmed stop', { stopped: false }, 'Detached'],
    ['that vanished', { spun_down: false, stopped: false }, 'Disconnected'],
    ['attached again', { returning: true }, 'Reconnected'],
  ])('never calls a drive %s safe', (_name, removed, title) => {
    show(removed)
    expect(screen.getByRole('status')).toHaveTextContent(title)
    expect(screen.queryByText('Safe to remove')).toBeNull()
  })

  it('offers Bring back only for a drive spun down here', () => {
    show({ spun_down: false, stopped: false })
    expect(screen.queryByRole('button', { name: 'Bring back' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Dismiss' })).toBeInTheDocument()
  })

  it('has no buttons while it is spinning down', () => {
    show(undefined)
    expect(screen.queryByRole('button')).toBeNull()
  })

  it.each([
    ['Bring back', '/api/removed-drives/guid-1/restore', 'POST'],
    ['Dismiss', '/api/removed-drives/guid-1', 'DELETE'],
  ])('%s', async (name, url, method) => {
    show({})
    await userEvent.click(screen.getByRole('button', { name }))
    expect(fetchMock).toHaveBeenCalledWith(url, { method })
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
  })

  it('says why a drive did not come back', async () => {
    fetchMock.mockResolvedValue(fetchJsonResponse({ error: "It hasn't come back yet." }, 409))
    show({})
    await userEvent.click(screen.getByRole('button', { name: 'Bring back' }))
    expect(await screen.findByRole('alert')).toHaveTextContent("It hasn't come back yet.")
  })
})

import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import LitBays from './LitBays'
import { fetchJsonResponse, makeDrive } from './test/fixtures'
import type { BayEnclosure, BaySlot } from './types'

function slot(over: Partial<BaySlot>): BaySlot {
  return { element: 'ArrayElement0000', slot: '1', device: null, locate: false, fault: false, writable: true, status: 'ok', ...over }
}

function enclosure(slots: BaySlot[], over: Partial<BayEnclosure> = {}): BayEnclosure {
  return { name: '0:0:19:0', label: 'EMC ESES Enclosure', status: 'ok', error: null, slots, ...over }
}

let enclosures: BayEnclosure[]
const fetchMock = vi.fn((url: string, init?: RequestInit) => {
  if (url === '/api/bay-leds') return Promise.resolve(fetchJsonResponse({ enclosures }))
  if (init?.method === 'POST') {
    // Turning a light off: the next GET shows it off.
    const [, , , enc, element] = url.split('/').map(decodeURIComponent)
    enclosures = enclosures.map(e => e.name !== enc ? e : {
      ...e, slots: e.slots.map(s => s.element !== element ? s : { ...s, [JSON.parse(String(init.body)).led]: false }),
    })
    return Promise.resolve(fetchJsonResponse({ slot: {} }))
  }
  return Promise.resolve(fetchJsonResponse({}, 404))
})

beforeEach(() => {
  fetchMock.mockClear()
  vi.stubGlobal('fetch', fetchMock)
})

describe('LitBays', () => {
  it('shows nothing while no bay is lit and every enclosure answers', async () => {
    enclosures = [enclosure([slot({}), slot({ element: 'ArrayElement0001', slot: '2' })])]
    const { container } = render(<LitBays drives={[]} />)
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/bay-leds'))
    expect(container).toBeEmptyDOMElement()
  })

  it('lists each lit bay with what is in it, empty bays included', async () => {
    enclosures = [enclosure([
      slot({ element: 'ArrayElement0006', slot: '6', device: 'sdu', locate: true }),
      slot({ element: 'ArrayElement0012', slot: '12', locate: true }),
      slot({ element: 'ArrayElement0013', slot: '13', device: 'sdx', fault: true }),
    ])]
    render(<LitBays drives={[makeDrive({ block_device: '/dev/sdu', serial: 'ZAD1VA42' })]} />)
    expect(await screen.findByText('EMC ESES Enclosure · slot 6 · sdu · ZAD1VA42')).toBeInTheDocument()
    expect(screen.getByText('EMC ESES Enclosure · slot 12 · empty')).toBeInTheDocument()
    expect(screen.getByText('EMC ESES Enclosure · slot 13 · sdx')).toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: 'Turn off' })).toHaveLength(3)
  })

  it("turns off an empty bay's light by its enclosure and element", async () => {
    enclosures = [enclosure([slot({ element: 'SLOT 12', slot: '12', locate: true })])]
    render(<LitBays drives={[]} />)
    await userEvent.click(await screen.findByRole('button', { name: 'Turn off' }))
    expect(fetchMock).toHaveBeenCalledWith('/api/bay-leds/0%3A0%3A19%3A0/SLOT%2012', expect.objectContaining({
      method: 'POST', body: JSON.stringify({ led: 'locate', on: false }),
    }))
    await waitFor(() => expect(screen.queryByText(/slot 12/)).toBeNull())
  })

  it('turns off every locate light at once, leaving fault lights alone', async () => {
    enclosures = [enclosure([
      slot({ element: 'A', slot: '1', locate: true }),
      slot({ element: 'B', slot: '2', locate: true }),
      slot({ element: 'C', slot: '3', fault: true }),
    ])]
    render(<LitBays drives={[]} />)
    await userEvent.click(await screen.findByRole('button', { name: 'Turn off all locate lights' }))
    await waitFor(() => expect(screen.queryByText(/slot 1 /)).toBeNull())
    const posts = fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST').map(([url]) => url)
    expect(posts).toEqual(['/api/bay-leds/0%3A0%3A19%3A0/A', '/api/bay-leds/0%3A0%3A19%3A0/B'])
    expect(screen.getByText(/slot 3/)).toBeInTheDocument()
  })

  it("says when an enclosure isn't answering", async () => {
    enclosures = [enclosure([slot({ status: 'unresponsive', locate: null, fault: null })],
      { status: 'unresponsive', error: 'no answer after 5s' })]
    render(<LitBays drives={[]} />)
    expect(await screen.findByText(/EMC ESES Enclosure isn't answering \(no answer after 5s\)/)).toBeInTheDocument()
  })

  it('shows the refusal when a light cannot be turned off', async () => {
    enclosures = [enclosure([slot({ element: 'A', locate: true })])]
    fetchMock.mockImplementationOnce(() => Promise.resolve(fetchJsonResponse({ enclosures })))
      .mockImplementationOnce(() => Promise.resolve(fetchJsonResponse({ error: "The enclosure isn't answering" }, 409)))
    render(<LitBays drives={[]} />)
    await userEvent.click(await screen.findByRole('button', { name: 'Turn off' }))
    expect(await screen.findByText("The enclosure isn't answering")).toBeInTheDocument()
  })

  it('hides Turn off where DriveCheck may not set the LEDs', async () => {
    enclosures = [enclosure([slot({ locate: true, writable: false })])]
    render(<LitBays drives={[]} />)
    expect(await screen.findByText(/slot 1/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Turn off' })).toBeNull()
  })
})

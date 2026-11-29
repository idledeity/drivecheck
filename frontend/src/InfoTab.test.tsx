import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import InfoTab from './InfoTab'
import { fetchJsonResponse, makeDrive } from './test/fixtures'

const info = (serial: string) => ({ groups: [{ id: 'identity', title: 'Identity', as_of: null,
  rows: [{ key: 'serial', label: 'Serial number', value: serial, format: 'text' }] }] })

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(fetchJsonResponse({ a: info('SA'), b: info('SB') })))
})
afterEach(() => vi.unstubAllGlobals())

const drives = [makeDrive({ guid: 'a' }), makeDrive({ guid: 'b' })]

describe('InfoTab', () => {
  it('stacks each drive by default, with a Compare sub-tab for a table', async () => {
    const { container } = render(<InfoTab drives={drives} selectedGuids={['a', 'b']} />)
    await screen.findByText('SA')
    expect(container.querySelectorAll('.info-drive')).toHaveLength(2)
    expect(container.querySelector('.info-table')).toBeNull()

    await userEvent.click(screen.getByRole('button', { name: 'Compare' }))
    expect(container.querySelector('.info-table')).not.toBeNull()
    expect(screen.getByRole('button', { name: 'Compare' })).toHaveClass('active')
    expect(screen.getByRole('button', { name: 'By drive' })).not.toHaveClass('active')
  })
})

describe('InfoTab bay', () => {
  const withLocation = { groups: [{ id: 'location', title: 'Location', as_of: null,
    rows: [{ key: 'bay', label: 'Bay', value: null, format: 'text', source: 'user' }] }] }

  it('edits the bay in place: Enter saves, empty clears', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(fetchJsonResponse({ a: withLocation })))
    const onSetBay = vi.fn()
    const { rerender } = render(<InfoTab drives={[makeDrive({ guid: 'a' })]} selectedGuids={['a']} onSetBay={onSetBay} />)
    expect(await screen.findByText('Not set')).toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: 'Set bay' }))
    await userEvent.type(screen.getByRole('textbox', { name: 'Bay' }), ' 6 {Enter}')
    expect(onSetBay).toHaveBeenCalledWith('a', '6')

    // Shown from the live drive list, so a save shows at once.
    rerender(<InfoTab drives={[makeDrive({ guid: 'a', bay: '6' })]} selectedGuids={['a']} onSetBay={onSetBay} />)
    expect(screen.getByText('6')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Edit bay' }))
    await userEvent.clear(screen.getByRole('textbox', { name: 'Bay' }))
    await userEvent.click(screen.getByRole('button', { name: 'Save' }))
    expect(onSetBay).toHaveBeenLastCalledWith('a', null)
  })

  it('Escape cancels', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(fetchJsonResponse({ a: withLocation })))
    const onSetBay = vi.fn()
    render(<InfoTab drives={[makeDrive({ guid: 'a' })]} selectedGuids={['a']} onSetBay={onSetBay} />)
    await userEvent.click(await screen.findByRole('button', { name: 'Set bay' }))
    await userEvent.type(screen.getByRole('textbox', { name: 'Bay' }), '3{Escape}')
    expect(onSetBay).not.toHaveBeenCalled()
    expect(screen.getByText('Not set')).toBeInTheDocument()
  })
})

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

describe('InfoTab storage', () => {
  const READ_AT = '2026-12-01T00:00:00+00:00'

  it("lists what's on each drive under its groups", async () => {
    const drive = makeDrive({ guid: 'a', storage: { tier: 'in_use', read_at: READ_AT, findings: [
      { tier: 'in_use', device: 'sda1', kind: 'Mounted filesystem', name: null, detail: 'ext4 mounted at /', key: 'k1' },
      { tier: 'data', device: 'sda5', kind: 'Swap signature', name: null, detail: 'not active', key: 'k2' },
    ] } })
    render(<InfoTab drives={[drive]} selectedGuids={['a']} />)
    const section = await screen.findByRole('region', { name: 'Storage' })
    expect(section).toHaveTextContent('In useMounted filesystem on sda1 — ext4 mounted at /')
    expect(section).toHaveTextContent('Has dataSwap signature on sda5 — not active')
  })

  it('shows the partition layout when there is one', async () => {
    const drive = makeDrive({ guid: 'a', storage: { tier: 'data', read_at: READ_AT,
      findings: [{ tier: 'data', device: 'sde1', kind: 'Filesystem', name: null, detail: 'ntfs, not mounted', key: 'k' }],
      layout: { size_bytes: 14e12, table: 'dos', entries: [{
        kind: 'partition', device: 'sde1', number: 1, start_bytes: 1048576, size_bytes: 14e12, type: 'NTFS / exFAT',
        type_code: '0x07', name: null, fs_type: 'ntfs', label: null, mountpoints: [], holders: [], swap: false, tier: 'data', extended: false,
      }] } } })
    render(<InfoTab drives={[drive]} selectedGuids={['a']} />)
    const section = await screen.findByRole('region', { name: 'Storage' })
    expect(section).toHaveTextContent('MBR partition table · 14 TB')
    expect(section).toHaveTextContent('sde114.0 TBNTFS / exFATHas dataFilesystem — ntfs, not mounted')
  })

  it('says so when the drive is empty, or not read yet', async () => {
    const { rerender } = render(<InfoTab drives={[makeDrive({ guid: 'a', storage: { tier: null, read_at: READ_AT, findings: [] } })]} selectedGuids={['a']} />)
    expect(await screen.findByRole('region', { name: 'Storage' })).toHaveTextContent('No partitions, filesystems or array signatures')
    rerender(<InfoTab drives={[makeDrive({ guid: 'a' })]} selectedGuids={['a']} />)
    expect(screen.getByRole('region', { name: 'Storage' })).toHaveTextContent('Not read yet.')
  })
})

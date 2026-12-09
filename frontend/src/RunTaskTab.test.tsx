import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import RunTaskTab from './RunTaskTab'
import { makeDrive, routeFetch } from './test/fixtures'
import type { OperationInfo, StorageCheck, StorageFinding } from './types'

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn())
})

afterEach(() => {
  vi.unstubAllGlobals()
})

const READ_TEST: OperationInfo = {
  key: 'dd_read_test',
  name: 'Full Read Test',
  category: 'Scan',
  tool: 'dd',
  destructive: false,
  params: [{ name: 'blocksize', label: 'Block size', type: 'number', default: 4096, min: 512, max: 65536 }],
}

const SLEEP_DEBUG: OperationInfo = {
  key: 'debug_sleep',
  name: 'Sleep (debug)',
  category: 'Debug',
  tool: 'none',
  destructive: false,
  params: [{ name: 'fail', label: 'Fail partway through', type: 'boolean', default: false, min: null, max: null }],
}

const SECURE_ERASE: OperationInfo = {
  key: 'secure_erase',
  name: 'Secure Erase (shred)',
  category: 'Maintenance',
  tool: 'shred',
  destructive: true,
  params: [{ name: 'passes', label: 'Passes', type: 'number', default: 1, min: 1, max: 10 }],
}

describe('RunTaskTab', () => {
  it('prompts for a selection when no drive is selected', () => {
    render(<RunTaskTab drives={[]} selected={[]} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
    expect(screen.getByText(/Select one or more drives/)).toBeInTheDocument()
  })

  it('does not fetch operations when nothing is selected', () => {
    render(<RunTaskTab drives={[]} selected={[]} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
    expect(fetch).not.toHaveBeenCalled()
  })

  it('fetches operations for the selected drives and shows a stub when none are available', async () => {
    vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [], '/api/recipes': [] }))
    render(<RunTaskTab drives={[makeDrive({ guid: 'd1' })]} selected={['d1']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
    expect(fetch).toHaveBeenCalledWith('/api/operations?guids=d1')
    await waitFor(() => expect(screen.getByText(/No operations available/)).toBeInTheDocument())
  })

  it('renders categories and operations, defaulting to the first operation', async () => {
    vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [READ_TEST], '/api/recipes': [] }))
    render(<RunTaskTab drives={[makeDrive({ guid: 'd1' })]} selected={['d1']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
    await waitFor(() => expect(screen.getByText('Scan')).toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'Full Read Test' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Full Read Test' })).toBeInTheDocument()
  })

  it('renders a number param input seeded with its default', async () => {
    vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [READ_TEST], '/api/recipes': [] }))
    render(<RunTaskTab drives={[makeDrive({ guid: 'd1' })]} selected={['d1']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
    await waitFor(() => expect(screen.getByText('Block size')).toBeInTheDocument())
    expect(screen.getByRole('spinbutton')).toHaveValue(4096)
  })

  it('renders a boolean param input seeded with its default', async () => {
    vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [SLEEP_DEBUG], '/api/recipes': [] }))
    render(<RunTaskTab drives={[makeDrive({ guid: 'd1' })]} selected={['d1']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
    await waitFor(() => expect(screen.getByText('Fail partway through')).toBeInTheDocument())
    expect(screen.getByRole('checkbox')).not.toBeChecked()
  })

  it('shows the target drive as a chip with its name and serial tail', async () => {
    vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [READ_TEST], '/api/recipes': [] }))
    render(<RunTaskTab drives={[makeDrive({ guid: 'd1', model: 'ModelX', serial: 'ZTM0FF02' })]} selected={['d1']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
    const list = await screen.findByLabelText('Target drives')
    expect(within(list).getByText('Acme')).toBeInTheDocument()
    expect(within(list).getByText('ModelX')).toBeInTheDocument()
    expect(within(list).getByText('1 TB')).toBeInTheDocument()
    // Both forms render; a container query picks one by the space available.
    expect(within(list).getByText('ZTM0FF02')).toHaveClass('drive-chip-serial-full')
    expect(within(list).getByText('FF02')).toHaveClass('drive-chip-serial-tail')
    expect(within(list).getByRole('img', { name: 'Healthy 100' })).toHaveClass('ok')
  })

  it('shows one chip per selected drive, preferring the label over the model', async () => {
    vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [READ_TEST], '/api/recipes': [] }))
    render(<RunTaskTab
      drives={[makeDrive({ guid: 'd1', label: 'booop' }), makeDrive({ guid: 'd2', model: 'Exos X16' }), makeDrive({ guid: 'd3' })]}
      selected={['d1', 'd2']}
      onRun={vi.fn()} onRunRecipe={vi.fn()}
    />)
    const list = await screen.findByLabelText('Target drives')
    expect(within(list).getAllByText(/booop|Exos X16|ModelX/).map(e => e.textContent)).toEqual(['booop', 'Exos X16'])
  })

  it('marks a locked target as blocking a destructive operation', async () => {
    vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [{ ...READ_TEST, key: 'shred', name: 'Secure Erase', destructive: true }], '/api/recipes': [] }))
    render(<RunTaskTab
      drives={[makeDrive({ guid: 'd1', model: 'Locked One', locked: true }), makeDrive({ guid: 'd2', model: 'Free One' })]}
      selected={['d1', 'd2']}
      onRun={vi.fn()} onRunRecipe={vi.fn()}
    />)
    const list = await screen.findByLabelText('Target drives')
    expect(within(list).getByText('Locked One').closest('.drive-chip')).toHaveClass('blocked')
    expect(within(list).getByText('Free One').closest('.drive-chip')).not.toHaveClass('blocked')
    expect(within(list).getByLabelText('locked')).toBeInTheDocument()
  })

  it('switches the active operation when another sidebar entry is clicked', async () => {
    vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [READ_TEST, SLEEP_DEBUG], '/api/recipes': [] }))
    render(<RunTaskTab drives={[makeDrive({ guid: 'd1' })]} selected={['d1']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('button', { name: 'Sleep (debug)' })).toBeInTheDocument())

    await userEvent.click(screen.getByRole('button', { name: 'Sleep (debug)' }))
    expect(screen.getByRole('heading', { name: 'Sleep (debug)' })).toBeInTheDocument()
  })

  it('switches the active operation from the phone task select', async () => {
    vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [READ_TEST, SLEEP_DEBUG], '/api/recipes': [] }))
    render(<RunTaskTab drives={[makeDrive({ guid: 'd1' })]} selected={['d1']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Full Read Test' })).toBeInTheDocument())

    const select = screen.getByRole('combobox', { name: 'Task' })
    expect(select).toHaveValue('operation:dd_read_test')
    await userEvent.selectOptions(select, 'Sleep (debug)')
    expect(screen.getByRole('heading', { name: 'Sleep (debug)' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Sleep (debug)' })).toHaveClass('active')
  })

  it('calls onRun with the selected drives, operation key, and current params', async () => {
    const onRun = vi.fn().mockResolvedValue(undefined)
    vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [READ_TEST], '/api/recipes': [] }))
    render(<RunTaskTab drives={[makeDrive({ guid: 'd1' })]} selected={['d1']} onRun={onRun} onRunRecipe={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Full Read Test' })).toBeInTheDocument())

    await userEvent.click(screen.getByRole('button', { name: /Run/ }))
    expect(onRun).toHaveBeenCalledWith(['d1'], 'dd_read_test', { blocksize: 4096 })
  })

  describe('number param limits', () => {
    async function renderReadTest(onRun = vi.fn().mockResolvedValue(null)) {
      vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [READ_TEST], '/api/recipes': [] }))
      render(<RunTaskTab drives={[makeDrive({ guid: 'd1' })]} selected={['d1']} onRun={onRun} onRunRecipe={vi.fn()} />)
      await waitFor(() => expect(screen.getByRole('heading', { name: 'Full Read Test' })).toBeInTheDocument())
      return { onRun, input: screen.getByRole('spinbutton') }
    }

    it.each([
      ['100000', 'Must be at most 65536'],
      ['100', 'Must be at least 512'],
      ['1024.5', 'Enter a whole number'],
      ['', 'Enter a whole number'],
    ])('flags %j at the field and holds Run', async (typed, message) => {
      const { onRun, input } = await renderReadTest()
      fireEvent.change(input, { target: { value: typed } })
      expect(screen.getByText(message)).toBeInTheDocument()
      expect(input).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByRole('button', { name: /Run/ })).toBeDisabled()
      expect(onRun).not.toHaveBeenCalled()
    })

    it('runs again once the value is back in range', async () => {
      const { onRun, input } = await renderReadTest()
      fireEvent.change(input, { target: { value: '100000' } })
      fireEvent.change(input, { target: { value: '8192' } })
      expect(screen.queryByText(/Must be/)).not.toBeInTheDocument()
      await userEvent.click(screen.getByRole('button', { name: /Run/ }))
      expect(onRun).toHaveBeenCalledWith(['d1'], 'dd_read_test', { blocksize: 8192 })
    })
  })

  it('shows the reason a run was refused, and clears it on the next run', async () => {
    const onRun = vi.fn().mockResolvedValueOnce('one or more drives are locked').mockResolvedValueOnce(null)
    vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [READ_TEST], '/api/recipes': [] }))
    render(<RunTaskTab drives={[makeDrive({ guid: 'd1' })]} selected={['d1']} onRun={onRun} onRunRecipe={vi.fn()} />)
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Full Read Test' })).toBeInTheDocument())

    await userEvent.click(screen.getByRole('button', { name: /Run/ }))
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('one or more drives are locked'))
    await userEvent.click(screen.getByRole('button', { name: /Run/ }))
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument())
  })

  describe('destructive operations', () => {
    const DRIVES = [
      makeDrive({ guid: 'd1', label: 'Bay 3', model: 'Exos X16', serial: 'ZL2ABC01', block_device: '/dev/sdb', capacity_bytes: 16e12 }),
      makeDrive({ guid: 'd2', model: 'Ultrastar', serial: 'ZL2ABC02', block_device: '/dev/sdc', capacity_bytes: 6e12 }),
    ]

    async function renderErase(selected: string[], onRun = vi.fn().mockResolvedValue(undefined)) {
      vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [SECURE_ERASE], '/api/recipes': [] }))
      render(<RunTaskTab drives={DRIVES} selected={selected} onRun={onRun} onRunRecipe={vi.fn()} />)
      await waitFor(() => expect(screen.getByRole('heading', { name: 'Secure Erase (shred)' })).toBeInTheDocument())
      await userEvent.click(screen.getByRole('button', { name: /^Run$/ }))
      return onRun
    }

    it('asks for confirmation instead of dispatching on Run', async () => {
      const onRun = await renderErase(['d1'])
      expect(onRun).not.toHaveBeenCalled()
      const dialog = screen.getByRole('alertdialog')
      expect(dialog).toHaveTextContent('Secure Erase (shred) destroys all data on this drive')
      for (const text of ['Bay 3', 'ZL2ABC01', '/dev/sdb', '16 TB']) {
        expect(dialog).toHaveTextContent(text)
      }
      // The standard chip: a label stands in for the model, which stays in its title.
      expect(within(dialog).getByTitle(/^Bay 3 \(Exos X16\)/)).toBeInTheDocument()
    })

    it('dispatches once confirmed, naming the operation on the button', async () => {
      const onRun = await renderErase(['d1'])
      await userEvent.click(screen.getByRole('button', { name: 'Run Secure Erase (shred)' }))
      expect(onRun).toHaveBeenCalledWith(['d1'], 'secure_erase', { passes: 1 })
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
    })

    it('does nothing when cancelled, by button or Escape', async () => {
      const onRun = await renderErase(['d1'])
      await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()

      await userEvent.click(screen.getByRole('button', { name: /^Run$/ }))
      await userEvent.keyboard('{Escape}')
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      expect(onRun).not.toHaveBeenCalled()
    })

    it('lists every target and requires the drive count to be typed for several drives (no storage check)', async () => {
      const onRun = await renderErase(['d1', 'd2'])
      const dialog = screen.getByRole('alertdialog')
      expect(dialog).toHaveTextContent('these 2 drives')
      expect(dialog).toHaveTextContent('/dev/sdb')
      expect(dialog).toHaveTextContent('/dev/sdc')
      expect(dialog).toHaveTextContent('Erases 2 drives.')
      expect(dialog).toHaveTextContent('Confirm count to continueDrives')
      expect(within(dialog).queryByLabelText('Partitions')).not.toBeInTheDocument()

      const confirm = screen.getByRole('button', { name: 'Run Secure Erase (shred)' })
      expect(confirm).toBeDisabled()
      await userEvent.type(screen.getByLabelText('Drives'), '3')
      expect(confirm).toBeDisabled()
      await userEvent.clear(screen.getByLabelText('Drives'))
      await userEvent.type(screen.getByLabelText('Drives'), '2')
      expect(confirm).toBeEnabled()
      await userEvent.click(confirm)
      expect(onRun).toHaveBeenCalledWith(['d1', 'd2'], 'secure_erase', { passes: 1 })
    })

    it('runs non-destructive operations without a dialog', async () => {
      const onRun = vi.fn().mockResolvedValue(undefined)
      vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [READ_TEST], '/api/recipes': [] }))
      render(<RunTaskTab drives={DRIVES} selected={['d1']} onRun={onRun} onRunRecipe={vi.fn()} />)
      await waitFor(() => expect(screen.getByRole('heading', { name: 'Full Read Test' })).toBeInTheDocument())
      await userEvent.click(screen.getByRole('button', { name: /^Run$/ }))
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      expect(onRun).toHaveBeenCalled()
    })

    describe("what's on the drives", () => {
      // As the lab's dormant sdb reads (tests/analysis/test_storage_lab.py).
      const MD: StorageFinding = { tier: 'member', device: 'sdb1', kind: 'md RAID array', name: 'hdd-diag:dclab',
        detail: 'array not assembled on this host', key: 'sdb1:linux_raid_member:md-uuid' }
      const LUKS: StorageFinding = { tier: 'member', device: 'sdb3', kind: 'LUKS encrypted volume', name: 'dclab_luks',
        detail: 'not unlocked on this host', key: 'sdb3:crypto_LUKS:luks-uuid' }
      const XFS: StorageFinding = { tier: 'data', device: 'sdb5', kind: 'Filesystem', name: 'dclab_xfs',
        detail: 'xfs, not mounted', key: 'sdb5:xfs:xfs-uuid' }
      const MOUNTED: StorageFinding = { tier: 'in_use', device: 'sdb4', kind: 'Mounted filesystem', name: 'dclab_btrfs',
        detail: 'btrfs mounted at /mnt/dclab_btrfs', key: 'sdb4:btrfs:b' }

      const check = (...findings: StorageFinding[]): StorageCheck => ({
        tier: findings[0]?.tier ?? null, findings, refusal: null,
        in_use: findings.some(f => f.tier === 'in_use'), members_protected: false,
        unacknowledged: findings.filter(f => f.tier === 'member').map(f => f.key),
        read_at: '2026-12-01T00:00:00+00:00',
      })

      async function renderWith(checks: Record<string, StorageCheck>, selected = ['d1']) {
        const onRun = vi.fn().mockResolvedValue(null)
        vi.mocked(fetch).mockImplementation(routeFetch({
          '/api/operations': [SECURE_ERASE], '/api/recipes': [], '/api/drives/storage-check': checks,
        }))
        render(<RunTaskTab drives={DRIVES} selected={selected} onRun={onRun} onRunRecipe={vi.fn()} />)
        await screen.findByRole('heading', { name: 'Secure Erase (shred)' })
        await userEvent.click(screen.getByRole('button', { name: /^Run$/ }))
        await screen.findByLabelText('On /dev/sdb')
        return onRun
      }

      it('lists the findings under the drive and runs straight away when there is only data', async () => {
        const onRun = await renderWith({ d1: check(XFS) })
        const dialog = screen.getByRole('alertdialog')
        expect(within(dialog).getByRole('list', { name: 'On /dev/sdb' })).toHaveTextContent('Has dataFilesystem dclab_xfs on sdb5 — xfs, not mounted')
        await userEvent.click(within(dialog).getByRole('button', { name: 'Run Secure Erase (shred)' }))
        expect(onRun).toHaveBeenCalledWith(['d1'], 'secure_erase', { passes: 1 })
      })

      it("shows the drive's partitions with what's on each, and the free space", async () => {
        const GB = 1e9
        const part = (device: string, n: number, type: string, fs_type: string | null, label: string | null, tier: StorageCheck['tier']) => ({
          kind: 'partition' as const, device, number: n, start_bytes: n * GB, size_bytes: GB, type, type_code: null, name: null,
          fs_type, label, mountpoints: [], holders: [], swap: false, tier, extended: false,
        })
        await renderWith({ d1: { ...check(MD, XFS), layout: { size_bytes: 6e12, table: 'gpt', entries: [
          part('sdb1', 1, 'Linux RAID', 'linux_raid_member', 'hdd-diag:dclab', 'member'),
          part('sdb5', 5, 'Linux filesystem', 'xfs', 'dclab_xfs', 'data'),
          part('sdb7', 7, 'EFI system', null, null, null),
          { kind: 'free', start_bytes: 8 * GB, size_bytes: 5e12 },
        ] } } })
        const layout = screen.getByLabelText('On /dev/sdb')
        expect(layout).toHaveTextContent('GPT partition table · 6 TB')
        const rows = within(layout).getAllByRole('row').slice(1).map(r => r.textContent)
        expect(rows).toEqual([
          'sdb1Arrayhdd-diag:dclabLinux RAID1.0 GBmd RAID array — array not assembled on this host',
          'sdb5Datadclab_xfsLinux filesystem1.0 GBFilesystem — xfs, not mounted',
          'sdb7—EFI system1.0 GBNo recognised filesystem',
          '—Unallocated5.0 TB',
        ])
      })

      it('names the arrays and asks for the partition count before erasing members', async () => {
        const onRun = await renderWith({ d1: check(MD, LUKS, XFS) })
        const dialog = screen.getByRole('alertdialog')
        expect(dialog).toHaveTextContent('Array membermd RAID array hdd-diag:dclab on sdb1')
        expect(dialog).toHaveTextContent(
          'Erases 3 partitions on 1 drive, including members of md RAID array hdd-diag:dclab and LUKS encrypted volume dclab_luks.')
        expect(dialog).toHaveTextContent('Confirm count to continuePartitions')
        expect(within(dialog).queryByLabelText('Drives')).not.toBeInTheDocument()

        const run = within(dialog).getByRole('button', { name: 'Run Secure Erase (shred)' })
        expect(run).toBeDisabled()
        await userEvent.type(within(dialog).getByLabelText('Partitions'), '1')
        expect(run).toBeDisabled()
        await userEvent.type(within(dialog).getByLabelText('Partitions'), '{backspace}3{enter}')
        expect(onRun).toHaveBeenCalledWith(['d1'], 'secure_erase', { passes: 1 }, { d1: [MD.key, LUKS.key] })
      })

      it('counts partitions from the layout, leaving out free space, the extended container and stale ones', async () => {
        const GB = 1e9
        const part = (device: string, n: number, extra: object = {}) => ({
          kind: 'partition' as const, device, number: n, start_bytes: n * GB, size_bytes: GB, type: 'Linux RAID', type_code: null, name: null,
          fs_type: 'linux_raid_member', label: null, mountpoints: [], holders: [], swap: false, tier: 'member' as const, extended: false, ...extra,
        })
        await renderWith({ d1: { ...check(MD), layout: { size_bytes: 6e12, table: 'dos', entries: [
          part('sdb1', 1), part('sdb2', 2, { extended: true, tier: null, fs_type: null }), part('sdb5', 5, { tier: null, fs_type: null }),
          part('sdb6', 6, { tier: null, fs_type: null, stale: true }),
          { kind: 'free', start_bytes: 8 * GB, size_bytes: 5e12 },
        ] } } })
        const dialog = screen.getByRole('alertdialog')
        expect(dialog).toHaveTextContent('Erases 2 partitions on 1 drive, including members of md RAID array hdd-diag:dclab.')
        expect(dialog).toHaveTextContent('Confirm count to continuePartitions')
        expect(screen.getByLabelText('Partitions')).toHaveAttribute('placeholder', '2')
      })

      it('asks for both counts across several drives', async () => {
        const onRun = await renderWith({ d1: check(XFS), d2: check() }, ['d1', 'd2'])
        const dialog = screen.getByRole('alertdialog')
        expect(dialog).toHaveTextContent('Erases 1 partition across 2 drives.')
        expect(dialog).toHaveTextContent('Confirm counts to continueDrivesPartitions')
        const run = within(dialog).getByRole('button', { name: 'Run Secure Erase (shred)' })
        await userEvent.type(within(dialog).getByLabelText('Drives'), '2')
        expect(run).toBeDisabled()
        await userEvent.type(within(dialog).getByLabelText('Partitions'), '1')
        await userEvent.click(run)
        expect(onRun).toHaveBeenCalledWith(['d1', 'd2'], 'secure_erase', { passes: 1 })
      })

      it('warns on the form and marks the chip before Run, from the latest storage read', async () => {
        const drives = [
          makeDrive({ guid: 'd1', block_device: '/dev/sdb', storage: { tier: 'member', findings: [MD], read_at: '2026-12-01T00:00:00+00:00' } }),
          makeDrive({ guid: 'd2', block_device: '/dev/sda', storage: { tier: 'in_use', findings: [MOUNTED], read_at: '2026-12-01T00:00:00+00:00' } }),
        ]
        vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [SECURE_ERASE], '/api/recipes': [] }))
        render(<RunTaskTab drives={drives} selected={['d1', 'd2']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
        await screen.findByRole('heading', { name: 'Secure Erase (shred)' })
        expect(screen.getByText(/\/dev\/sda is in use — a destructive task will be refused/)).toBeInTheDocument()
        expect(screen.getByText(/\/dev\/sdb belongs to an array, pool or encrypted volume/)).toBeInTheDocument()
        expect(screen.getByLabelText('array member')).toBeInTheDocument()
        expect(screen.getByLabelText('in use')).toBeInTheDocument()
      })

      it("refuses a drive that's in use", async () => {
        const onRun = await renderWith({ d1: check(MOUNTED, MD) })
        const dialog = screen.getByRole('alertdialog')
        expect(within(dialog).getByRole('alert')).toHaveTextContent('/dev/sdb is in use and can\'t be erased')
        expect(within(dialog).getByRole('button', { name: 'Run Secure Erase (shred)' })).toBeDisabled()
        expect(within(dialog).queryByLabelText('Partitions')).not.toBeInTheDocument()
        expect(onRun).not.toHaveBeenCalled()
      })

      it('refuses an array member when the host protects them, with nothing to acknowledge', async () => {
        const onRun = await renderWith({ d1: { ...check(MD, XFS), members_protected: true, unacknowledged: [] } })
        const dialog = screen.getByRole('alertdialog')
        expect(within(dialog).getByRole('alert')).toHaveTextContent(
          '/dev/sdb belongs to an array, pool or encrypted volume, and this host protects array members')
        expect(within(dialog).getByRole('button', { name: 'Run Secure Erase (shred)' })).toBeDisabled()
        expect(within(dialog).queryByLabelText('Partitions')).not.toBeInTheDocument()
        expect(onRun).not.toHaveBeenCalled()
      })

      it('warns on the form that a protected member will be refused', async () => {
        const drives = [makeDrive({ guid: 'd1', block_device: '/dev/sdb',
          storage: { tier: 'member', findings: [MD], read_at: '2026-12-01T00:00:00+00:00', members_protected: true } })]
        vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [SECURE_ERASE], '/api/recipes': [] }))
        render(<RunTaskTab drives={drives} selected={['d1']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
        await screen.findByRole('heading', { name: 'Secure Erase (shred)' })
        expect(screen.getByText(/\/dev\/sdb belongs to an array, pool or encrypted volume, which this host protects — a destructive task will be refused/)).toBeInTheDocument()
        expect(screen.queryByText(/you'll be asked to confirm/)).not.toBeInTheDocument()
      })
    })
  })

  describe('param tooltips', () => {
    const WITH_TIPS: OperationInfo = {
      ...SLEEP_DEBUG,
      params: [
        { name: 'duration', label: 'Duration (seconds)', type: 'number', default: 10, min: 1, max: 120, tooltip: 'How long the job runs.' },
        { name: 'fail', label: 'Fail partway through', type: 'boolean', default: false, min: null, max: null, tooltip: 'Fail halfway.' },
      ],
    }

    async function renderTips() {
      vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [WITH_TIPS], '/api/recipes': [] }))
      render(<RunTaskTab drives={[makeDrive({ guid: 'd1' })]} selected={['d1']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
      await waitFor(() => expect(screen.getByText('Duration (seconds)')).toBeInTheDocument())
    }

    it('shows a param tooltip on hover', async () => {
      await renderTips()
      expect(screen.queryByText('How long the job runs.')).not.toBeInTheDocument()
      await userEvent.hover(screen.getByLabelText('About Duration (seconds)'))
      expect(screen.getByText('How long the job runs.')).toBeInTheDocument()
      await userEvent.unhover(screen.getByLabelText('About Duration (seconds)'))
      expect(screen.queryByText('How long the job runs.')).not.toBeInTheDocument()
    })

    it("tapping a boolean param's tooltip doesn't toggle its checkbox", async () => {
      await renderTips()
      await userEvent.click(screen.getByLabelText('About Fail partway through'))
      expect(screen.getByText('Fail halfway.')).toBeInTheDocument()
      expect(screen.getByRole('checkbox')).not.toBeChecked()
    })

    it('shows no icon for a param without a tooltip', async () => {
      vi.mocked(fetch).mockImplementation(routeFetch({ '/api/operations': [READ_TEST], '/api/recipes': [] }))
      render(<RunTaskTab drives={[makeDrive({ guid: 'd1' })]} selected={['d1']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)
      await waitFor(() => expect(screen.getByText('Block size')).toBeInTheDocument())
      expect(screen.queryByLabelText(/^About /)).not.toBeInTheDocument()
    })
  })
})

describe('Run Task time estimate', () => {
  it('shows each drive\'s estimate above Run, and asks again when the params change', async () => {
    const asked: Record<string, unknown>[] = []
    vi.mocked(fetch).mockImplementation(routeFetch({
      '/api/operations/estimate': (init: RequestInit) => {
        const body = JSON.parse(String(init.body))
        asked.push(body)
        const scale = body.params.blocksize / 4096
        return { drives: [
          { guid: 'd1', estimate: { seconds: 3600 * scale, basis: '6.0 TB at 150 MB/s.' } },
          { guid: 'd2', estimate: null },
        ] }
      },
      '/api/operations': [READ_TEST],
      '/api/recipes': [],
    }))
    render(<RunTaskTab drives={[makeDrive({ guid: 'd1', device: '/dev/sdb' }), makeDrive({ guid: 'd2', device: '/dev/sdc' })]}
      selected={['d1', 'd2']} onRun={vi.fn()} onRunRecipe={vi.fn()} />)

    const line = await screen.findByLabelText('Time estimate')
    await waitFor(() => expect(line).toHaveTextContent(/^Takes about 1h 0m · done around .+ · no estimate for 1 drive$/))
    expect(asked[0]).toEqual({ guids: ['d1', 'd2'], operation: 'dd_read_test', params: { blocksize: 4096 } })

    fireEvent.change(screen.getByRole('spinbutton'), { target: { value: '8192' } })
    expect(screen.getByLabelText('Time estimate')).toHaveAttribute('aria-busy', 'true')
    await waitFor(() => expect(screen.getByLabelText('Time estimate')).toHaveTextContent(/^Takes about 2h 0m/))
    expect(screen.getByLabelText('Time estimate')).toHaveAttribute('aria-busy', 'false')
  })
})

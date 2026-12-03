import { describe, expect, it } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { PartitionBar, PartitionTable } from './StorageFindings'
import type { LayoutEntry, StorageLayout } from './types'

const GB = 1e9
const part = (device: string, n: number, extra: Partial<Exclude<LayoutEntry, { kind: 'free' }>> = {}): LayoutEntry => ({
  kind: 'partition', device, number: n, start_bytes: n * GB, size_bytes: GB, type: 'Linux RAID', type_code: null, name: null,
  fs_type: 'linux_raid_member', label: null, mountpoints: [], holders: [], swap: false, tier: 'member', extended: false, ...extra,
})
const LAYOUT: StorageLayout = { size_bytes: 6e12, table: 'dos', entries: [
  part('sdb1', 1, { label: 'hdd-diag:dclab' }),
  part('sdb2', 2, { extended: true, tier: null, fs_type: null }),
  part('sdb5', 5, { tier: 'data', fs_type: 'xfs', type: 'Linux' }),
  { kind: 'free', start_bytes: 8 * GB, size_bytes: 5e12 },
] }

describe('PartitionBar', () => {
  it('draws a segment per partition and free gap, without the extended container, and says what it shows', () => {
    const { container } = render(<PartitionBar layout={LAYOUT} />)
    expect(screen.getByRole('img', { name: '2 partitions, 5.0 TB unallocated' })).toBeInTheDocument()
    const segs = [...container.querySelectorAll('.sf-seg')]
    expect(segs.map(s => s.getAttribute('title'))).toEqual([
      'sdb1 · 1.0 GB · Linux RAID · Array member · hdd-diag:dclab',
      'sdb5 · 1.0 GB · Linux · Has data',
      'Unallocated · 5.0 TB',
    ])
    // Colour by what's on it; the risk class only draws where warn is set.
    expect(segs.map(s => s.className)).toEqual(['sf-seg sf-fam-volume sf-risk-member', 'sf-seg sf-fam-linux', 'sf-seg sf-seg-free'])
  })

  it('raises the alarm only where the drive is about to be erased', () => {
    const { container, rerender } = render(<PartitionBar layout={LAYOUT} />)
    expect(container.querySelector('.sf-bar')?.className).toBe('sf-bar')
    rerender(<PartitionBar layout={LAYOUT} warn />)
    expect(container.querySelector('.sf-bar')?.className).toBe('sf-bar sf-bar-warn sf-bar-member')
  })

  it('is hidden from screen readers beside the partition table, and marks the row under the pointer', () => {
    const { container } = render(<PartitionTable layout={LAYOUT} findings={[]} />)
    expect(screen.queryByRole('img')).not.toBeInTheDocument()
    const [seg1] = container.querySelectorAll('.sf-seg')
    fireEvent.mouseEnter(seg1)
    expect(screen.getByRole('row', { name: /^sdb1/ })).toHaveClass('sf-hot')
    fireEvent.mouseLeave(seg1)
    expect(screen.getByRole('row', { name: /^sdb1/ })).not.toHaveClass('sf-hot')
    fireEvent.mouseEnter(screen.getByRole('row', { name: /^sdb5/ }))
    expect(container.querySelectorAll('.sf-seg')[1]).toHaveClass('sf-hot')
  })
})

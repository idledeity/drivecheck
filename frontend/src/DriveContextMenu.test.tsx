import { fireEvent, render, screen, within } from '@testing-library/react'
import { act } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import DriveContextMenu from './DriveContextMenu'
import ConfirmProvider from './ConfirmProvider'
import { JobsContext } from './jobsContext'
import { SmartReadContext } from './smartReadContext'
import type { Job } from './types'
import { makeDrive, makeJob } from './test/fixtures'
import { copyText } from './clipboard'

vi.mock('./clipboard', () => ({ copyText: vi.fn().mockResolvedValue(true) }))

function renderMenu(activeJobs: Job[], guids = ['guid-1'], drives = guids.map(guid => makeDrive({ guid })), reading: ReadonlySet<string> = new Set()) {
  const readSmart = vi.fn().mockResolvedValue(true)
  const cancelJob = vi.fn()
  const onClose = vi.fn()
  const onRunTask = vi.fn()
  const onLocate = vi.fn()
  const onBayLed = vi.fn()
  const onSpinDown = vi.fn()
  render(
    <JobsContext.Provider value={{ jobs: [], unseen: [], lastTasks: new Map(), cancelJob, moveJob: vi.fn(), cancelBatch: vi.fn(), moveBatch: vi.fn(), runOperation: vi.fn(), runRecipe: vi.fn(), markJobsSeen: vi.fn() }}>
      <SmartReadContext.Provider value={{ reading, readSmart }}>
      <ConfirmProvider>
        <DriveContextMenu
          pos={{ x: 10, y: 10 }}
          guids={guids}
          drives={drives}
          onClose={onClose}
          onSetLocked={vi.fn()}
          onLocate={onLocate}
          onBayLed={onBayLed}
          onSpinDown={onSpinDown}
          onRunTask={onRunTask}
          activeJobs={activeJobs}
        />
      </ConfirmProvider>
      </SmartReadContext.Provider>
    </JobsContext.Provider>,
  )
  return { cancelJob, onClose, onRunTask, readSmart, onLocate, onBayLed, onSpinDown }
}

describe('tasks group', () => {
  it('puts Run task and Cancel task first, under a Tasks label', () => {
    renderMenu([makeJob({ id: 'j1', status: 'running' })])
    const group = screen.getByRole('group', { name: 'Tasks' })
    expect(within(group).getAllByRole('button').map(b => b.textContent)).toEqual(['Run task…', 'Cancel task'])
    expect(group.compareDocumentPosition(screen.getByText('Rename drive')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it("closes the menu and opens Run task for the menu's drives", () => {
    const { onClose, onRunTask } = renderMenu([], ['guid-1', 'guid-2'])
    fireEvent.click(screen.getByRole('button', { name: 'Run task…' }))
    expect(onClose).toHaveBeenCalled()
    expect(onRunTask).toHaveBeenCalledWith(['guid-1', 'guid-2'])
  })
})

describe('cancel task', () => {
  it('is absent when no drive has an active task', () => {
    renderMenu([])
    expect(screen.queryByText(/Cancel/)).not.toBeInTheDocument()
  })

  it('closes the menu and asks in the pop-up before ending a running task', async () => {
    const { cancelJob, onClose } = renderMenu([makeJob({ id: 'j1', status: 'running', operation_name: 'Badblocks' })])
    fireEvent.click(screen.getByText('Cancel task'))
    expect(onClose).toHaveBeenCalled()
    expect(cancelJob).not.toHaveBeenCalled()
    expect(screen.getByRole('alertdialog')).toHaveTextContent('Cancel Badblocks?')

    // The mock onClose leaves the menu up, so look in the pop-up only.
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Cancel task' }))
    await vi.waitFor(() => expect(cancelJob).toHaveBeenCalledWith('j1'))
  })

  it('keeps the task on Keep running', async () => {
    const { cancelJob } = renderMenu([makeJob({ id: 'j1', status: 'running' })])
    fireEvent.click(screen.getByText('Cancel task'))
    fireEvent.click(screen.getByRole('button', { name: 'Keep running' }))
    await Promise.resolve()
    expect(cancelJob).not.toHaveBeenCalled()
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
  })

  it('cancels a task that has not started without asking', () => {
    const { cancelJob } = renderMenu([makeJob({ id: 'j1', status: 'queued' })])
    fireEvent.click(screen.getByText('Cancel task'))
    expect(cancelJob).toHaveBeenCalledWith('j1')
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
  })

  it("cancels every selected drive's active task once confirmed", async () => {
    const { cancelJob } = renderMenu(
      [makeJob({ id: 'j1', status: 'running' }), makeJob({ id: 'j2', drive_guid: 'guid-2', status: 'queued' })],
      ['guid-1', 'guid-2', 'guid-3'],
    )
    fireEvent.click(screen.getByText('Cancel 2 tasks'))
    expect(screen.getByRole('alertdialog')).toHaveTextContent('Cancel 2 tasks?')
    fireEvent.click(screen.getByRole('button', { name: 'Cancel tasks' }))
    await vi.waitFor(() => expect(cancelJob.mock.calls).toEqual([['j1'], ['j2']]))
  })
})

describe('read SMART now', () => {
  it("closes the menu and reads the menu's drives", () => {
    const { onClose, readSmart } = renderMenu([], ['guid-1', 'guid-2'])
    fireEvent.click(screen.getByRole('button', { name: 'Read SMART now' }))
    expect(onClose).toHaveBeenCalled()
    expect(readSmart).toHaveBeenCalledWith(['guid-1', 'guid-2'])
  })

  it('skips drives already being read', () => {
    const { readSmart } = renderMenu([], ['guid-1', 'guid-2'], undefined, new Set(['guid-1']))
    fireEvent.click(screen.getByRole('button', { name: 'Read SMART now' }))
    expect(readSmart).toHaveBeenCalledWith(['guid-2'])
  })

  it('is disabled while every drive is being read', () => {
    renderMenu([], ['guid-1'], undefined, new Set(['guid-1']))
    expect(screen.getByRole('button', { name: 'Reading SMART…' })).toBeDisabled()
  })
})

describe('copy', () => {
  afterEach(() => { vi.useRealTimers(); vi.mocked(copyText).mockClear() })

  const drive = (guid: string, serial: string | null) => makeDrive({ guid, serial, device: `/dev/${guid}`, label: null })

  const openCopy = () => fireEvent.click(screen.getByRole('button', { name: 'Copy' }))

  it('offers name, serial, device path and summary in a Copy submenu', () => {
    renderMenu([], ['a'], [drive('a', 'SER1')])
    expect(screen.queryByRole('button', { name: 'Serial' })).not.toBeInTheDocument()
    openCopy()
    for (const label of ['Name', 'Serial', 'Device path', 'Summary']) {
      expect(screen.getByRole('button', { name: label })).toBeInTheDocument()
    }
  })

  it('copies, says so, then closes the menu', async () => {
    vi.useFakeTimers()
    const { onClose } = renderMenu([], ['a'], [drive('a', 'SER1')])
    openCopy()
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Serial' })) })
    expect(copyText).toHaveBeenCalledWith('SER1')
    expect(screen.getByRole('button', { name: 'Copied' })).toBeInTheDocument()
    expect(onClose).not.toHaveBeenCalled()
    act(() => { vi.advanceTimersByTime(600) })
    expect(onClose).toHaveBeenCalled()
  })

  it('says when the copy failed', async () => {
    vi.mocked(copyText).mockResolvedValueOnce(false)
    renderMenu([], ['a'], [drive('a', 'SER1')])
    openCopy()
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Serial' })) })
    expect(screen.getByRole('button', { name: "Couldn't copy" })).toBeInTheDocument()
  })

  it('copies one line per selected drive', async () => {
    renderMenu([], ['a', 'b'], [drive('a', 'SER1'), drive('b', 'SER2')])
    openCopy()
    expect(screen.getByText('One line per drive')).toBeInTheDocument()
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Device path' })) })
    expect(copyText).toHaveBeenCalledWith('/dev/a\n/dev/b')
  })

  it('leaves out Serial when no selected drive has one', () => {
    renderMenu([], ['a'], [drive('a', null)])
    openCopy()
    expect(screen.queryByRole('button', { name: 'Serial' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Name' })).toBeInTheDocument()
  })
})

describe('closing', () => {
  it('closes on a page scroll but not on a scroll inside the menu', () => {
    const { onClose } = renderMenu([])
    fireEvent.scroll(document.querySelector('.dc-ctx-menu')!)
    expect(onClose).not.toHaveBeenCalled()
    fireEvent.scroll(window)
    expect(onClose).toHaveBeenCalled()
  })
})

const openLocate = () => fireEvent.click(screen.getByRole('button', { name: 'Locate' }))

describe('locate', () => {
  it('starts locating the menu\'s drives', () => {
    const { onLocate, onClose } = renderMenu([], ['guid-1', 'guid-2'])
    openLocate()
    fireEvent.click(screen.getByRole('button', { name: 'Blink activity light' }))
    expect(onClose).toHaveBeenCalled()
    expect(onLocate).toHaveBeenCalledWith(['guid-1', 'guid-2'], 'start')
  })

  it('stops when one of them is locating', () => {
    const locate = { active: true as const, started_at: '2026-11-26T12:00:00+00:00', ends_at: '2026-11-26T12:01:00+00:00', pattern: 'SSL', pulses: [[0, 0.3], [0.7, 0.3], [1.4, 0.9]] as [number, number][], cycle_s: 3.9, now: '2026-11-26T12:00:00+00:00' }
    const { onLocate } = renderMenu([], ['guid-1'], [makeDrive({ guid: 'guid-1', locate })])
    openLocate()
    fireEvent.click(screen.getByRole('button', { name: 'Stop blinking' }))
    expect(onLocate).toHaveBeenCalledWith(['guid-1'], 'stop')
  })
})

describe('bay LEDs', () => {
  const leds = (locate: boolean | null, fault: boolean | null, writable = true) => ({ locate, fault, writable, status: 'ok' as const })

  it('lights the bay locate LED of the drives that have one', () => {
    const { onBayLed, onClose } = renderMenu([], ['guid-1', 'guid-2', 'guid-3'], [
      makeDrive({ guid: 'guid-1', bay_leds: leds(false, false) }),
      makeDrive({ guid: 'guid-2', bay_leds: leds(false, false) }),
      makeDrive({ guid: 'guid-3' }),
    ])
    openLocate()
    fireEvent.click(screen.getByRole('button', { name: 'Light bay locate LED' }))
    expect(onClose).toHaveBeenCalled()
    expect(onBayLed).toHaveBeenCalledWith(['guid-1', 'guid-2'], 'locate', true)
  })

  it('turns them off when any is on', () => {
    const { onBayLed } = renderMenu([], ['guid-1', 'guid-2'], [
      makeDrive({ guid: 'guid-1', bay_leds: leds(false, true) }),
      makeDrive({ guid: 'guid-2', bay_leds: leds(false, false) }),
    ])
    openLocate()
    fireEvent.click(screen.getByRole('button', { name: 'Turn off bay fault LED' }))
    expect(onBayLed).toHaveBeenCalledWith(['guid-1', 'guid-2'], 'fault', false)
  })

  it('no items without an enclosure slot', () => {
    renderMenu([], ['guid-1'])
    openLocate()
    expect(screen.queryByRole('button', { name: /bay .* LED/ })).toBeNull()
    expect(screen.queryByText(/install-bay-leds/)).toBeNull()
  })

  it('disabled until DriveCheck may set them', () => {
    renderMenu([], ['guid-1'], [makeDrive({ guid: 'guid-1', bay_leds: leds(false, null, false) })])
    openLocate()
    expect(screen.getByText(/install-bay-leds\.sh/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Light bay locate LED' })).toBeDisabled()
    expect(screen.queryByRole('button', { name: /bay fault LED/ })).toBeNull()
  })
})

describe('spin down', () => {
  const item = () => screen.queryByRole('button', { name: 'Spin down to remove…' })

  it('names the drive and asks before doing it', async () => {
    const { onSpinDown } = renderMenu([], ['guid-1'], [makeDrive({ guid: 'guid-1', serial: 'SER9', block_device: '/dev/sdq' })])
    fireEvent.click(item()!)
    expect(onSpinDown).not.toHaveBeenCalled()
    const dialog = screen.getByRole('alertdialog')
    expect(dialog).toHaveTextContent('/dev/sdq')
    expect(dialog).toHaveTextContent('SER9')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Spin down' }))
    await vi.waitFor(() => expect(onSpinDown).toHaveBeenCalledWith(['guid-1']))
  })

  it('does nothing on Cancel', async () => {
    const { onSpinDown } = renderMenu([])
    fireEvent.click(item()!)
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Cancel' }))
    await Promise.resolve()
    expect(onSpinDown).not.toHaveBeenCalled()
  })

  it('is disabled while a drive has a task', () => {
    renderMenu([makeJob({ status: 'queued' })])
    expect(item()).toBeDisabled()
    expect(screen.getByText('It has a running or queued task')).toBeInTheDocument()
  })

  it('is disabled while a drive is in use', () => {
    renderMenu([], ['guid-1'], [makeDrive({ storage: {
      tier: 'in_use', read_at: '',
      findings: [{ tier: 'in_use', device: 'sda1', kind: 'ZFS pool', name: 'basin', detail: 'imported on this host', key: 'k' }],
    } })])
    expect(item()).toBeDisabled()
    expect(screen.getByText("In use: ZFS pool 'basin' (imported on this host)")).toBeInTheDocument()
  })

  it('is absent for a drive it cannot stop', () => {
    renderMenu([], ['guid-1'], [makeDrive({ block_device: '/dev/nvme0n1' })])
    expect(item()).toBeNull()
  })
})

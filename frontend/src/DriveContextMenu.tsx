import { useEffect, useRef, useState } from "react"
import { createPortal } from "react-dom"
import type { BayLed, Drive, Job } from "./types"
import { BAY_LED_SETUP_HINT } from "./bayLeds"
import { useJobs } from "./jobsContext"
import { useConfirm } from "./confirmContext"
import { jobCancelConfirmation } from "./jobCancelConfirmation"
import { DRIVE_COPY_FIELDS, driveCopyText, type DriveCopyField } from "./driveCopyText"
import { copyText } from "./clipboard"
import ContextSubmenu from "./ContextSubmenu"
import { useSmartRead } from "./smartReadContext"
import { canSpinDown, spinDownBlocked, spinDownConfirmation } from "./spinDown"
import { READ_SMART_TITLE } from "./ReadSmartButton"

interface Props {
  pos: { x: number; y: number }
  guids: string[]
  drives: Drive[]
  onClose: () => void
  onSetLocked: (guids: string[], locked: boolean) => void
  onRename?: (guids: string[], label: string | null) => void
  /** Start or stop blinking these drives' activity lights (Locate). */
  onLocate?: (guids: string[], action: "start" | "stop") => void
  /** Turn these drives' bay locate or fault LED on or off. */
  onBayLed?: (guids: string[], led: BayLed, on: boolean) => void
  /** Spin these drives down and detach them, so they can be pulled. Called once confirmed. */
  onSpinDown?: (guids: string[]) => void
  /** Opens the Run Task form for these drives; the menu closes first. */
  onRunTask?: (guids: string[]) => void
  /** The running (or next queued) job on each of the menu's drives that has one. */
  activeJobs?: Job[]
}

const MENU_W = 180
// A rough height for keeping it off the bottom edge.
const MENU_H = 180
// How long a copy item says "Copied" before the menu closes itself.
const COPIED_MS = 600

export default function DriveContextMenu({ pos, guids, drives, onClose, onSetLocked, onRename, onLocate, onBayLed, onSpinDown, onRunTask, activeJobs = [] }: Props) {
  const { cancelJob } = useJobs()
  const confirm = useConfirm()
  const { reading, readSmart } = useSmartRead()
  const [confirmingUnlock, setConfirmingUnlock] = useState(false)
  const [renamingInMenu, setRenamingInMenu] = useState(false)
  const [renameInput, setRenameInput] = useState("")
  const renameInputRef = useRef<HTMLInputElement>(null)
  const [copyResult, setCopyResult] = useState<{ key: DriveCopyField["key"]; ok: boolean } | null>(null)
  const closeTimerRef = useRef<number | null>(null)
  useEffect(() => () => { if (closeTimerRef.current !== null) clearTimeout(closeTimerRef.current) }, [])

  // A page scroll closes it (it's position:fixed and would drift from the
  // card), but not a scroll of the menu itself on a very short screen.
  const menuRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const onScroll = (e: Event) => {
      if (e.target instanceof Node && menuRef.current?.contains(e.target)) return
      onClose()
    }
    document.addEventListener("click", onClose)
    window.addEventListener("scroll", onScroll, true)
    return () => {
      document.removeEventListener("click", onClose)
      window.removeEventListener("scroll", onScroll, true)
    }
  }, [onClose])

  useEffect(() => {
    if (renamingInMenu) renameInputRef.current?.focus()
  }, [renamingInMenu])

  const style = {
    top: Math.min(pos.y + 4, window.innerHeight - MENU_H - 8),
    left: Math.max(8, Math.min(pos.x, window.innerWidth - MENU_W - 8)),
  }

  const selectedDrives = drives.filter(d => guids.includes(d.guid))
  const anyUnlocked = selectedDrives.some(d => !d.locked)
  const anyLocked   = selectedDrives.some(d => d.locked)

  const handleLock = (e: React.MouseEvent) => {
    e.stopPropagation()
    onSetLocked(guids.filter(g => !drives.find(d => d.guid === g)?.locked), true)
    onClose()
  }

  const handleUnlockRequest = (e: React.MouseEvent) => {
    e.stopPropagation()
    setConfirmingUnlock(true)
  }

  const handleUnlockConfirm = (e: React.MouseEvent) => {
    e.stopPropagation()
    onSetLocked(guids.filter(g => drives.find(d => d.guid === g)?.locked), false)
    onClose()
  }

  const handleUnlockCancel = (e: React.MouseEvent) => {
    e.stopPropagation()
    setConfirmingUnlock(false)
  }

  // Only the job each drive is on now; anything queued behind it stays.
  // The menu closes first: the question is the confirm pop-up's, not ours.
  const handleCancel = (e: React.MouseEvent) => {
    e.stopPropagation()
    onClose()
    const jobs = activeJobs
    const cancelAll = () => jobs.forEach(j => cancelJob(j.id))
    const request = jobCancelConfirmation(jobs, drives)
    if (!request) { cancelAll(); return }
    void confirm(request).then(ok => { if (ok) cancelAll() })
  }

  const handleRunTask = (e: React.MouseEvent) => {
    e.stopPropagation()
    onClose()
    onRunTask?.(guids)
  }

  // Runs on after the menu closes; the cards say "Reading…" meanwhile.
  const toRead = guids.filter(g => !reading.has(g))
  const handleReadSmart = (e: React.MouseEvent) => {
    e.stopPropagation()
    onClose()
    void readSmart(toRead)
  }

  // Stops when any of them is blinking, else starts them all.
  const anyLocating = selectedDrives.some(d => d.locate?.active)
  const handleLocate = (e: React.MouseEvent) => {
    e.stopPropagation()
    onClose()
    onLocate?.(guids, anyLocating ? "stop" : "start")
  }

  // Bay LEDs: only drives in an enclosure slot with that LED. Turns them
  // off when any is on, else on; disabled until DriveCheck may set them.
  const bayItems = (["locate", "fault"] as const).map(led => {
    const withLed = selectedDrives.filter(d => d.bay_leds && d.bay_leds[led] !== null)
    const anyOn = withLed.some(d => d.bay_leds?.[led])
    const writable = withLed.filter(d => d.bay_leds?.writable)
    return { led, guids: writable.map(d => d.guid), shown: withLed.length > 0, anyOn, disabled: writable.length === 0 }
  }).filter(item => item.shown)
  const handleBayLed = (led: BayLed, targets: string[], on: boolean) => (e: React.MouseEvent) => {
    e.stopPropagation()
    onClose()
    onBayLed?.(targets, led, on)
  }

  // All or nothing: the confirmation names every drive it stops.
  const spinDownOffered = onSpinDown && selectedDrives.length > 0 && selectedDrives.every(canSpinDown)
  const spinDownReason = spinDownBlocked(selectedDrives, activeJobs)
  const handleSpinDown = (e: React.MouseEvent) => {
    e.stopPropagation()
    onClose()
    const targets = selectedDrives.map(d => d.guid)
    void confirm(spinDownConfirmation(selectedDrives)).then(ok => { if (ok) onSpinDown?.(targets) })
  }

  // Says whether it worked in place of the item's text, then closes.
  const handleCopy = (field: DriveCopyField, text: string) => async (e: React.MouseEvent) => {
    e.stopPropagation()
    const ok = await copyText(text)
    setCopyResult({ key: field.key, ok })
    closeTimerRef.current = window.setTimeout(onClose, COPIED_MS)
  }

  const copyItems = DRIVE_COPY_FIELDS
    .map(field => ({ field, text: driveCopyText(field, selectedDrives) }))
    .filter((item): item is { field: DriveCopyField; text: string } => item.text !== null)

  const handleRenameClick = (e: React.MouseEvent) => {
    e.stopPropagation()
    setRenameInput(guids.length === 1 ? (selectedDrives[0]?.label ?? "") : "")
    setRenamingInMenu(true)
  }

  const commitRename = () => {
    const next = renameInput.trim() || null
    onRename?.(guids, next)
    onClose()
  }

  return createPortal(
    <div ref={menuRef} className="dc-popover dc-ctx-menu" style={style} onClick={e => e.stopPropagation()}>
      {renamingInMenu ? (
        <div className="dc-ctx-confirm">
          <span className="dc-ctx-confirm-msg">
            Rename {guids.length === 1 ? "drive" : `${guids.length} drives`}
          </span>
          <input
            ref={renameInputRef}
            className="dc-ctx-rename-input"
            value={renameInput}
            placeholder="Label…"
            onChange={e => setRenameInput(e.target.value)}
            onClick={e => e.stopPropagation()}
            onKeyDown={e => {
              e.stopPropagation()
              if (e.key === "Enter") commitRename()
              else if (e.key === "Escape") setRenamingInMenu(false)
            }}
          />
          <div className="dc-ctx-confirm-btns">
            <button className="dc-ctx-btn" onClick={e => { e.stopPropagation(); setRenamingInMenu(false) }}>Cancel</button>
            <button className="dc-ctx-btn dc-ctx-btn-primary" onClick={e => { e.stopPropagation(); commitRename() }}>Rename</button>
          </div>
        </div>
      ) : confirmingUnlock ? (
        <div className="dc-ctx-confirm">
          <span className="dc-ctx-confirm-msg">Unlock {guids.length === 1 ? "this drive" : "these drives"}?</span>
          <div className="dc-ctx-confirm-btns">
            <button className="dc-ctx-btn dc-ctx-btn-cancel" onClick={handleUnlockCancel}>Cancel</button>
            <button className="dc-ctx-btn dc-ctx-btn-confirm" onClick={handleUnlockConfirm}>Unlock</button>
          </div>
        </div>
      ) : (
        <>
          {guids.length > 1 && (
            <span className="dc-ctx-count">{guids.length} drives selected</span>
          )}
          {/* The most used: first, and at the top level rather than in a submenu. */}
          {(onRunTask || activeJobs.length > 0) && (
            <div className="dc-ctx-group" role="group" aria-labelledby="dc-ctx-tasks">
              <span className="dc-ctx-group-label" id="dc-ctx-tasks">Tasks</span>
              {onRunTask && (
                <button className="dc-ctx-item" onClick={handleRunTask}>Run task…</button>
              )}
              {activeJobs.length > 0 && (
                <button className="dc-ctx-item dc-ctx-item-danger" onClick={handleCancel}>
                  {activeJobs.length === 1 ? "Cancel task" : `Cancel ${activeJobs.length} tasks`}
                </button>
              )}
            </div>
          )}
          <button className="dc-ctx-item" onClick={handleReadSmart} disabled={toRead.length === 0} title={READ_SMART_TITLE}>
            {toRead.length === 0 ? "Reading SMART…" : "Read SMART now"}
          </button>
          {(onLocate || (onBayLed && bayItems.length > 0)) && (
            <ContextSubmenu label="Locate">
              {onBayLed && bayItems.some(item => item.disabled) && (
                <span className="ctx-sub-note">{BAY_LED_SETUP_HINT}</span>
              )}
              {onLocate && (
                <button className="dc-ctx-item" onClick={handleLocate}
                  title={anyLocating ? undefined : "Blink the activity light for a minute in a short/long pattern, by reading the drive in bursts"}>
                  {anyLocating ? "Stop blinking" : "Blink activity light"}
                </button>
              )}
              {onBayLed && bayItems.map(({ led, guids: targets, anyOn, disabled }) => (
                <button key={led} className="dc-ctx-item"
                  onClick={handleBayLed(led, targets, !anyOn)}
                  disabled={disabled}
                  title={disabled ? undefined
                    : led === "locate" ? "The bay's own identify light; stays on until turned off"
                    : anyOn ? undefined : "The bay's \"replace this drive\" light; stays on, even for the next drive in the bay, until turned off"}>
                  {`${anyOn ? "Turn off" : "Light"} bay ${led} LED`}
                </button>
              ))}
            </ContextSubmenu>
          )}
          <button className="dc-ctx-item" onClick={handleRenameClick}>
            Rename drive{guids.length > 1 ? "s" : ""}
          </button>
          {anyUnlocked && (
            <button className="dc-ctx-item" onClick={handleLock}>
              Lock drive{guids.length > 1 ? "s" : ""}
            </button>
          )}
          {anyLocked && (
            <button className="dc-ctx-item dc-ctx-item-warn" onClick={handleUnlockRequest}>
              Unlock drive{guids.length > 1 ? "s" : ""}
            </button>
          )}
          {copyItems.length > 0 && (
            <ContextSubmenu label="Copy">
              {guids.length > 1 && <span className="ctx-sub-note">One line per drive</span>}
              {copyItems.map(({ field, text }) => (
                <button key={field.key} className="dc-ctx-item" onClick={handleCopy(field, text)} title={text}>
                  {copyResult?.key === field.key ? (copyResult.ok ? "Copied" : "Couldn't copy") : field.label}
                </button>
              ))}
            </ContextSubmenu>
          )}
          {spinDownOffered && (
            <button className="dc-ctx-item dc-ctx-item-danger" onClick={handleSpinDown} disabled={spinDownReason !== null}
              title={spinDownReason ?? "Stop the drive and detach it, so it's safe to pull"}>
              Spin down to remove…
            </button>
          )}
          {spinDownOffered && spinDownReason && <span className="dc-ctx-reason">{spinDownReason}</span>}
        </>
      )}
    </div>,
    document.body,
  )
}

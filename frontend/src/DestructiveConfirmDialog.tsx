import { Fragment, useEffect, useState } from "react"
import { createPortal } from "react-dom"
import { IconAlertTriangle } from "@tabler/icons-react"
import DriveChip from "./DriveChip"
import type { Drive, StorageAck, StorageCheck, StorageFinding } from "./types"
import { FindingList, PartitionTable } from "./StorageFindings"
import "./DestructiveConfirmDialog.css"

interface Props {
  /** What runs: an operation's name or a recipe's. */
  name: string
  targets: Drive[]
  /** Confirmed; carries the array members being erased anyway, per drive. */
  onConfirm: (storageAck: StorageAck) => void
  onCancel: () => void
}

// Last stop before a destructive operation (or recipe) is dispatched: names every target
// by what identifies it physically (the drive chip: model, serial, capacity;
// and its device path),
// since a label or "3 drives" is easy to misread. With more than one target
// the drive count has to be typed, so a stray Enter can't confirm a mass erase.
//
// It also checks what's on each drive (POST /api/drives/storage-check) and
// lists it under the drive. A drive in use can't be erased at all, nor can an
// array member on a host that protects them (jobs.protect_array_members). A drive
// that belongs to an array, pool or encrypted volume is erased only when the
// user goes ahead anyway: its members are sent as storage_ack (the server
// refuses without).
//
// Several drives, or any array member, need the counts typed (drives, and
// partitions), next to Run, as the summary line states them; a stray Enter
// can't confirm.
// Uses the shared confirm-scrim / confirm-card styles (SettingsOverlay.css).
export default function DestructiveConfirmDialog({ name, targets, onConfirm, onCancel }: Props) {
  const [typedDrives, setTypedDrives] = useState("")
  const [typedParts, setTypedParts] = useState("")
  const storage = useStorageCheck(targets.map(d => d.guid))

  const checks = storage.status === "done" ? storage.checks : {}
  const inUse = targets.filter(d => checks[d.guid]?.in_use)
  const protectedMembers = targets.filter(d => checks[d.guid]?.members_protected)
  const blocked = inUse.length + protectedMembers.length > 0
  // The array members each drive needs acknowledged. None on a blocked drive:
  // it can't be erased either way.
  const memberFindings = (d: Drive): StorageFinding[] => {
    const c = checks[d.guid]
    if (!c || c.in_use || c.members_protected) return []
    return c.findings.filter(f => f.tier === "member" && c.unacknowledged.includes(f.key))
  }
  const members = targets.flatMap(memberFindings)
  const partitions = targets.reduce((n, d) => n + partitionCount(checks[d.guid]), 0)
  // Which counts have to be typed: the drives when there are several, the
  // partitions when there are any and either several drives or an array member.
  const checked = storage.status !== "checking"
  const askDrives = checked && targets.length > 1
  const askParts = checked && partitions > 0 && (targets.length > 1 || members.length > 0)
  const needsTyped = askDrives || askParts
  const drivesOk = typedDrives.trim() === String(targets.length)
  const partsOk = typedParts.trim() === String(partitions)
  const canRun = checked && !blocked && (!askDrives || drivesOk) && (!askParts || partsOk)

  const run = () => {
    if (!canRun) return
    const ack: StorageAck = {}
    for (const d of targets) {
      const keys = memberFindings(d).map(f => f.key)
      if (keys.length > 0) ack[d.guid] = keys
    }
    onConfirm(ack)
  }

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onCancel() }
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [onCancel])

  const drivePath = (d: Drive) => d.block_device ?? d.device

  return createPortal(
    <div className="confirm-scrim" onClick={e => e.target === e.currentTarget && onCancel()}>
      <div className="confirm-card dcf-card" role="alertdialog" aria-modal="true" aria-labelledby="dcf-title">
        <p id="dcf-title" className="dcf-title">
          <IconAlertTriangle size={15} className="dcf-icon" />
          {name} destroys all data on {targets.length === 1 ? "this drive" : `these ${targets.length} drives`}
        </p>
        <ul className="dcf-targets">
          {targets.map(d => {
            const c = checks[d.guid]
            return (
              <li key={d.guid} className="dcf-target">
                {/* The path after the chip, or under it when the line is too narrow. */}
                <div className="drive-chip-list dcf-chip">
                  <DriveChip drive={d} />
                  <span className="dcf-device">{drivePath(d)}</span>
                </div>
                {c?.layout
                  ? <PartitionTable layout={c.layout} findings={c.findings} label={`On ${drivePath(d)}`} warn />
                  : c && c.findings.length > 0 && <FindingList findings={c.findings} label={`On ${drivePath(d)}`} />}
              </li>
            )
          })}
        </ul>
        {storage.status === "checking" && <p className="dcf-note">Checking what's on {targets.length === 1 ? "the drive" : "the drives"}…</p>}
        {storage.status === "failed" && (
          <p className="dcf-note">Couldn't check the drives for arrays and filesystems; they're checked again when the task is queued.</p>
        )}
        {inUse.length > 0 && (
          <p className="dcf-blocked" role="alert">
            {inUse.map(drivePath).join(", ")} {inUse.length === 1 ? "is" : "are"} in use and can't be erased.
            Unmount, stop or close what's listed first.
          </p>
        )}
        {protectedMembers.length > 0 && (
          <p className="dcf-blocked" role="alert">
            {protectedMembers.map(drivePath).join(", ")} {protectedMembers.length === 1 ? "belongs" : "belong"} to an
            array, pool or encrypted volume, and this host protects array members
            (<code>jobs.protect_array_members</code> in the config file).
          </p>
        )}
        {needsTyped && !blocked && (
          <div className="dcf-summary">
            {members.length > 0 && (
              <p className="dcf-explain">
                Nothing on this host is using the {members.length === 1 ? "array" : "arrays"} named below, but erasing
                a member can destroy the whole array, pool or volume, including the data on its other drives.
              </p>
            )}
            <p>
              Erases <EraseCount partitions={partitions} drives={targets.length} />
              {members.length > 0 && <>, including members of <ArrayNames findings={members} /></>}.
            </p>
          </div>
        )}
        <div className="restart-confirm-actions dcf-actions">
          {needsTyped && !blocked && (
            <div className="dcf-typed">
              <div className="dcf-typed-line">
                <span className="dcf-typed-text">Confirm {askDrives && askParts ? "counts" : "count"} to continue</span>
                {askDrives && (
                  <CountInput label="Drives" expected={targets.length} value={typedDrives} ok={drivesOk}
                    onChange={setTypedDrives} onEnter={run} autoFocus />
                )}
                {askParts && (
                  <CountInput label="Partitions" expected={partitions} value={typedParts} ok={partsOk}
                    onChange={setTypedParts} onEnter={run} autoFocus={!askDrives} />
                )}
              </div>
            </div>
          )}
          <div className="dcf-buttons">
            <button className="text-link-btn" onClick={onCancel} autoFocus={!needsTyped}>Cancel</button>
            <button className="tinted-btn tint-re" onClick={run} disabled={!canRun}>Run {name}</button>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  )
}

const plural = (n: number, word: string) => `${word}${n === 1 ? "" : "s"}`

/** "**10** partitions across **2** drives": the counts to type, in bold. */
function EraseCount({ partitions, drives }: { partitions: number; drives: number }) {
  const driveText = <><b>{drives}</b> {plural(drives, "drive")}</>
  if (partitions === 0) return driveText
  return <><b>{partitions}</b> {plural(partitions, "partition")} {drives === 1 ? "on" : "across"} {driveText}</>
}

/** One count to type, after the "Confirm counts to continue" text, with the
 *  number to enter as its placeholder. */
function CountInput({ label, expected, value, ok, onChange, onEnter, autoFocus }: {
  label: string; expected: number; value: string; ok: boolean
  onChange: (v: string) => void; onEnter: () => void; autoFocus?: boolean
}) {
  return (
    <label className="dcf-count">
      {label}
      <input
        className={ok ? "ok" : undefined}
        autoFocus={autoFocus}
        inputMode="numeric"
        value={value}
        onChange={e => onChange(e.target.value)}
        onKeyDown={e => { if (e.key === "Enter") onEnter() }}
        placeholder={String(expected)}
        autoComplete="off"
        aria-label={label}
      />
    </label>
  )
}

/** "md RAID array **hdd-diag:dclab** and LUKS encrypted volume **dclab_luks**",
 *  each array once even when several targets hold a member of it. */
function ArrayNames({ findings }: { findings: StorageFinding[] }) {
  const seen = new Map<string, StorageFinding>()
  for (const f of findings) {
    const id = `${f.kind}\u0000${f.name ?? f.device}`
    if (!seen.has(id)) seen.set(id, f)
  }
  const names = [...seen.values()]
  return (
    <>
      {names.map((f, i) => (
        <Fragment key={f.key}>
          {i > 0 && (i === names.length - 1 ? " and " : ", ")}
          {f.kind} {f.name ? <b>{f.name}</b> : <>on {f.device}</>}
        </Fragment>
      ))}
    </>
  )
}

/** What a drive holds that erasing destroys, counted as partitions: real
 *  partitions (not free space, not the MBR extended container), or 1 for a
 *  filesystem or array written on the disk itself; not stale ones the disk no
 *  longer has (LayoutEntry.stale). Without a layout, the
 *  devices its findings sit on. */
function partitionCount(check: StorageCheck | undefined): number {
  if (!check) return 0
  if (check.layout) return check.layout.entries.filter(e => e.kind !== "free" && !e.extended && !e.stale).length
  return new Set(check.findings.map(f => f.device)).size
}

type StorageState =
  | { status: "checking" }
  | { status: "done"; checks: Record<string, StorageCheck> }
  | { status: "failed" }

/** A fresh storage check of each drive, fetched once when the dialog opens. */
function useStorageCheck(guids: string[]): StorageState {
  const request = JSON.stringify({ guids })
  const [state, setState] = useState<StorageState>({ status: "checking" })
  useEffect(() => {
    const abort = new AbortController()
    fetch("/api/drives/storage-check", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: request,
      signal: abort.signal,
    })
      .then(async r => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`)
        setState({ status: "done", checks: await r.json() as Record<string, StorageCheck> })
      })
      .catch(() => { if (!abort.signal.aborted) setState({ status: "failed" }) })
    return () => abort.abort()
  }, [request])
  return state
}

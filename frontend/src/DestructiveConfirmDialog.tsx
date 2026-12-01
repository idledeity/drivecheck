import { Fragment, useEffect, useState } from "react"
import { createPortal } from "react-dom"
import { IconAlertTriangle } from "@tabler/icons-react"
import { formatCapacity } from "./format"
import Serial from "./Serial"
import type { Drive, StorageAck, StorageCheck, StorageFinding } from "./types"
import "./DestructiveConfirmDialog.css"

interface Props {
  /** What runs: an operation's name or a recipe's. */
  name: string
  targets: Drive[]
  /** Confirmed; carries the array findings the user ticked, per drive. */
  onConfirm: (storageAck: StorageAck) => void
  onCancel: () => void
}

const TIER_LABEL: Record<StorageFinding["tier"], string> = {
  in_use: "In use",
  member: "Array member",
  data: "Has data",
}

// Last stop before a destructive operation (or recipe) is dispatched: names every target
// by what identifies it physically (model, serial, device path, capacity),
// since a label or "3 drives" is easy to misread. With more than one target
// the drive count has to be typed, so a stray Enter can't confirm a mass erase.
//
// It also checks what's on each drive (POST /api/drives/storage-check) and
// lists it under the drive. A drive in use can't be erased at all. A drive
// that belongs to an array, pool or encrypted volume needs a second step:
// a tick for each one, sent as storage_ack (the server refuses without).
// Uses the shared confirm-scrim / confirm-card styles (SettingsOverlay.css).
export default function DestructiveConfirmDialog({ name, targets, onConfirm, onCancel }: Props) {
  const needsTypedCount = targets.length > 1
  const [typed, setTyped] = useState("")
  const countTyped = !needsTypedCount || typed.trim() === String(targets.length)
  const storage = useStorageCheck(targets.map(d => d.guid))
  const [step, setStep] = useState<"erase" | "arrays">("erase")
  const [ticked, setTicked] = useState<Set<string>>(new Set())

  const checks = storage.status === "done" ? storage.checks : {}
  const inUse = targets.filter(d => checks[d.guid]?.in_use)
  const members = targets.flatMap(d =>
    (checks[d.guid]?.findings ?? [])
      .filter(f => f.tier === "member" && checks[d.guid].unacknowledged.includes(f.key))
      .map(f => ({ drive: d, finding: f })))
  const tickId = (guid: string, key: string) => `${guid} ${key}`
  const allTicked = members.every(m => ticked.has(tickId(m.drive.guid, m.finding.key)))
  const canContinue = countTyped && storage.status !== "checking" && inUse.length === 0

  const confirm = () => {
    const ack: StorageAck = {}
    for (const m of members) (ack[m.drive.guid] ??= []).push(m.finding.key)
    onConfirm(ack)
  }
  const next = () => {
    if (!canContinue) return
    if (members.length > 0) setStep("arrays")
    else confirm()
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
        {step === "erase" ? (
          <>
            <p id="dcf-title" className="dcf-title">
              <IconAlertTriangle size={15} className="dcf-icon" />
              {name} destroys all data on {targets.length === 1 ? "this drive" : `these ${targets.length} drives`}
            </p>
            <table className="dcf-targets">
              <thead>
                <tr><th>Drive</th><th>Serial</th><th>Device</th><th>Capacity</th></tr>
              </thead>
              <tbody>
                {targets.map(d => (
                  <Fragment key={d.guid}>
                    <tr>
                      <td>
                        {d.label && <span className="dcf-label">{d.label}</span>}
                        <span className="dcf-model">{d.model ?? "Unknown model"}</span>
                      </td>
                      <td>{d.serial ? <Serial value={d.serial} /> : "—"}</td>
                      <td className="dcf-device">{drivePath(d)}</td>
                      <td>{formatCapacity(d.capacity_bytes)}</td>
                    </tr>
                    {checks[d.guid]?.findings.length > 0 && (
                      <tr className="dcf-findings-row">
                        <td colSpan={4}>
                          <ul className="dcf-findings" aria-label={`On ${drivePath(d)}`}>
                            {checks[d.guid].findings.map(f => (
                              <li key={f.key} className={`dcf-finding dcf-${f.tier}`}>
                                <span className="dcf-tier">{TIER_LABEL[f.tier]}</span>
                                <FindingText finding={f} />
                              </li>
                            ))}
                          </ul>
                        </td>
                      </tr>
                    )}
                  </Fragment>
                ))}
              </tbody>
            </table>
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
            {inUse.length === 0 && members.length > 0 && (
              <p className="dcf-note">Next: confirm the {members.length === 1 ? "array" : "arrays"} this would break.</p>
            )}
            {needsTypedCount && (
              <label className="dcf-typed">
                Type <b>{targets.length}</b> to confirm the number of drives
                <input
                  autoFocus
                  inputMode="numeric"
                  value={typed}
                  onChange={e => setTyped(e.target.value)}
                  onKeyDown={e => { if (e.key === "Enter") next() }}
                  aria-label="Number of drives"
                />
              </label>
            )}
            <div className="restart-confirm-actions">
              <button className="text-link-btn" onClick={onCancel} autoFocus={!needsTypedCount}>Cancel</button>
              <button className="tinted-btn tint-re" onClick={next} disabled={!canContinue}>
                {members.length > 0 ? "Continue" : `Run ${name}`}
              </button>
            </div>
          </>
        ) : (
          <>
            <p id="dcf-title" className="dcf-title">
              <IconAlertTriangle size={15} className="dcf-icon" />
              {members.length === 1 ? "This partition belongs" : "These partitions belong"} to an array, pool or encrypted volume
            </p>
            <p className="dcf-explain">
              Nothing on this host is using {members.length === 1 ? "it" : "them"} now, but erasing a member can
              destroy the whole array, pool or volume, including the data on its other drives.
              Tick each one to erase it anyway.
            </p>
            <ul className="dcf-acks">
              {members.map(({ drive, finding }) => {
                const id = tickId(drive.guid, finding.key)
                return (
                  <li key={id}>
                    <label className="dcf-ack">
                      <input
                        type="checkbox"
                        checked={ticked.has(id)}
                        onChange={e => setTicked(prev => {
                          const nextSet = new Set(prev)
                          if (e.target.checked) nextSet.add(id)
                          else nextSet.delete(id)
                          return nextSet
                        })}
                      />
                      <span>
                        Erase <span className="dcf-device">{finding.device}</span>
                        {targets.length > 1 && <span className="dcf-ack-drive"> ({drive.model ?? drive.guid})</span>}
                        {", "}<FindingText finding={finding} showDevice={false} />
                      </span>
                    </label>
                  </li>
                )
              })}
            </ul>
            <div className="restart-confirm-actions">
              <button className="text-link-btn" onClick={onCancel}>Cancel</button>
              <button className="text-link-btn" onClick={() => setStep("erase")}>Back</button>
              <button className="tinted-btn tint-re" onClick={confirm} disabled={!allTicked}>
                Run {name}
              </button>
            </div>
          </>
        )}
      </div>
    </div>,
    document.body,
  )
}

// "md RAID array 'hdd-diag:dclab' on sdb1 — array not assembled on this host"
function FindingText({ finding: f, showDevice = true }: { finding: StorageFinding; showDevice?: boolean }) {
  return (
    <span className="dcf-finding-text">
      {f.kind}{f.name && <> <b>{f.name}</b></>}
      {showDevice && <span className="dcf-finding-on"> on {f.device}</span>}
      {f.detail && <span className="dcf-finding-detail"> — {f.detail}</span>}
    </span>
  )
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

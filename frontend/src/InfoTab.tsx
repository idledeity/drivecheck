import { useEffect, useRef, useState } from "react"
import type { ReactNode } from "react"
import { IconPencil } from "@tabler/icons-react"
import type { Drive } from "./types"
import AsOf from "./AsOf"
import { FindingList, PartitionTable } from "./StorageFindings"
import { storageSummary } from "./storageSummary"
import { DriveChipHeader } from "./DriveChip"
import { formatInfoValue, unionLayout, useDriveInfo } from "./driveInfo"
import type { DriveInfo, DriveInfoRow } from "./driveInfo"
import "./HealthTab.css"   // .health-subtabs: the same sub-tab bar as Health
import "./InfoTab.css"

type View = "drives" | "table"

const VIEWS: { id: View; label: string }[] = [
  { id: "drives", label: "By drive" },
  { id: "table",  label: "Compare"  },
]

/* Workspace → Info: what the selected drives are and how they're connected —
   identity, media, interface, controller. Not health. Each drive's grouped
   boxes, stacked; the Compare sub-tab shows them as one table instead, a
   column per drive. */
export default function InfoTab({ drives, selectedGuids, onSetBay }: {
  drives: Drive[]
  selectedGuids: string[]
  /** Saves the bay the user typed for a drive (null clears it). */
  onSetBay?: (guid: string, bay: string | null) => void
}) {
  const loaded = useDriveInfo(selectedGuids)
  const [view, setView] = useState<View>("drives")

  if (selectedGuids.length === 0) {
    return <p className="info-empty">Select one or more drives to see their details.</p>
  }
  if (loaded.state === "loading") return <p className="info-empty">Loading drive details…</p>
  if (loaded.state === "error") return <p className="info-empty">Couldn't load drive details.</p>

  const shown = selectedGuids
    .map(guid => ({ guid, drive: drives.find(d => d.guid === guid), info: loaded.data[guid] }))
    .filter((d): d is { guid: string; drive: Drive | undefined; info: DriveInfo } => !!d.info)
  if (shown.length === 0) return <p className="info-empty">Loading drive details…</p>

  return (
    <div className="info-tab">
      <nav className="health-subtabs">
        {VIEWS.map(v => (
          <button key={v.id} className={`health-subtab${view === v.id ? " active" : ""}`} onClick={() => setView(v.id)}>
            {v.label}
          </button>
        ))}
      </nav>
      {view === "table" ? <DriveInfoTable shown={shown} onSetBay={onSetBay} /> : shown.map(s => (
        <section key={s.guid} className="info-drive">
          <DriveChipHeader drive={s.drive} className="info-drive-header" />
          {/* What's on it first: the hardware facts below rarely change. */}
          {s.drive && <StorageInfo drive={s.drive} />}
          <DriveInfoGroups info={s.info} renderValue={bayRenderer(s.drive, onSetBay)} />
        </section>
      ))}
    </div>
  )
}

/** What's on the drive, from the live drive list (the vitals poll reads it):
    every finding with its tier, or that there's nothing. */
function StorageInfo({ drive }: { drive: Drive }) {
  const storage = drive.storage
  return (
    <section className="info-group info-storage" aria-label="Storage">
      <h3 className="info-group-title">
        Storage
        {storage && <AsOf at={storage.read_at} className="info-asof" staleAfterS={drive.stale_after_s.vitals} />}
      </h3>
      <div className="info-storage-body">
        {!storage
          ? <span className="info-storage-note">Not read yet.</span>
          : storage.layout && (storage.layout.entries.length > 0 || storage.findings.length > 0)
            ? <PartitionTable layout={storage.layout} findings={storage.findings} />
            : storage.findings.length === 0
              ? <span className="info-storage-note">No partitions, filesystems or array signatures — {storageSummary(storage, drive.is_mounted).label}.</span>
              : <FindingList findings={storage.findings} />}
      </div>
    </section>
  )
}

/** The Bay row's value, editable: from the live drive list (so a save shows
    at once), not the info fetched when the selection changed. */
function bayRenderer(drive: Drive | undefined, onSetBay?: (guid: string, bay: string | null) => void) {
  return (row: DriveInfoRow): ReactNode | undefined =>
    row.key === "bay" && drive
      ? <BayValue value={drive.bay} onSave={onSetBay && (bay => onSetBay(drive.guid, bay))} />
      : undefined
}

/** One drive's groups as boxes; also the Report's drive section (pass it
    filledInfo: no empty rows there). renderValue replaces a row's value. */
export function DriveInfoGroups({ info, compact, renderValue }: {
  info: DriveInfo
  compact?: boolean
  renderValue?: (row: DriveInfoRow) => ReactNode | undefined
}) {
  return (
    <div className={`info-groups${compact ? " info-groups-compact" : ""}`}>
      {info.groups.map(group => (
        <section key={group.id} className="info-group">
          <h3 className="info-group-title">
            {group.title}
            {group.as_of && <AsOf at={group.as_of} className="info-asof" />}
          </h3>
          {group.rows.map(row => (
            <div key={row.key} className="info-row">
              <span className="info-row-label">{row.label}</span>
              {renderValue?.(row) ?? <InfoValue row={row} />}
            </div>
          ))}
        </section>
      ))}
    </div>
  )
}

function InfoValue({ row }: { row: DriveInfoRow }) {
  return (
    <span className="info-row-value">
      {formatInfoValue(row)}
      {row.as_of && <AsOf at={row.as_of} className="info-asof info-row-asof" />}
    </span>
  )
}

function DriveInfoTable({ shown, onSetBay }: {
  shown: { guid: string; drive: Drive | undefined; info: DriveInfo }[]
  onSetBay?: (guid: string, bay: string | null) => void
}) {
  const layout = unionLayout(shown.map(s => s.info))
  return (
    <div className="info-table-wrap">
      <table className="info-table">
        <thead>
          <tr>
            <th className="info-table-corner" />
            {shown.map(s => (
              <th key={s.guid} scope="col"><DriveChipHeader drive={s.drive} /></th>
            ))}
          </tr>
        </thead>
        {layout.map(group => (
          <tbody key={group.id}>
            <tr className="info-table-group">
              <th scope="rowgroup">{group.title}</th>
              {shown.map(s => {
                const at = s.info.groups.find(g => g.id === group.id)?.as_of
                return <td key={s.guid}>{at && <AsOf at={at} className="info-asof" />}</td>
              })}
            </tr>
            {group.rows.map(({ key, label }) => (
              <tr key={key}>
                <th scope="row" className="info-row-label">{label}</th>
                {shown.map(s => {
                  const row = s.info.groups.find(g => g.id === group.id)?.rows.find(r => r.key === key)
                  const custom = row && bayRenderer(s.drive, onSetBay)(row)
                  return <td key={s.guid}>{custom ?? (row ? <InfoValue row={row} /> : <span className="info-missing">—</span>)}</td>
                })}
              </tr>
            ))}
          </tbody>
        ))}
      </table>
    </div>
  )
}

/** The bay the user says the drive is in: their own words ("3", "Top row,
    4"), since only they can see the chassis. Pencil to edit; Enter saves,
    Escape cancels, saving it empty clears it. */
function BayValue({ value, onSave }: { value: string | null; onSave?: (bay: string | null) => void }) {
  const [editing, setEditing] = useState(false)
  const [text, setText] = useState("")
  const inputRef = useRef<HTMLInputElement>(null)
  useEffect(() => { if (editing) inputRef.current?.select() }, [editing])

  const save = () => {
    onSave?.(text.trim() || null)
    setEditing(false)
  }
  if (editing) {
    return (
      <span className="info-row-value info-bay-edit">
        <input
          ref={inputRef}
          className="info-bay-input"
          value={text}
          maxLength={64}
          placeholder="e.g. 3, or Top row 4"
          aria-label="Bay"
          onChange={e => setText(e.target.value)}
          onKeyDown={e => {
            if (e.key === "Enter") save()
            else if (e.key === "Escape") setEditing(false)
          }}
        />
        <button className="tinted-btn tinted-btn-sm tint-cy" onClick={save}>Save</button>
        <button className="text-link-btn info-bay-cancel" onClick={() => setEditing(false)}>Cancel</button>
      </span>
    )
  }
  return (
    <span className="info-row-value info-bay">
      {value ?? <span className="info-missing">Not set</span>}
      {onSave && (
        <button
          className="icon-btn info-bay-btn"
          aria-label={value ? "Edit bay" : "Set bay"}
          title={value ? "Edit bay" : "Set bay: where this drive sits in the chassis"}
          onClick={() => { setText(value ?? ""); setEditing(true) }}
        >
          <IconPencil size={12} />
        </button>
      )}
    </span>
  )
}

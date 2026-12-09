import { IconInfoCircle } from "@tabler/icons-react"
import type { Drive, ParamSpec } from "./types"
import HoverReveal from "./HoverReveal"

// Param inputs for the Run Task form: an operation's params or a recipe's.
// Styles are RunTaskForm.css's (.rt-param*).

export function ParamInput({ spec, value, error, onChange }: { spec: ParamSpec; value: unknown; error: string | null; onChange: (value: unknown) => void }) {
  if (spec.type === "boolean") {
    return (
      <label className="rt-param rt-param-bool">
        <input
          type="checkbox"
          checked={Boolean(value)}
          onChange={e => onChange(e.target.checked)}
        />
        {spec.label}
        <ParamTooltip spec={spec} />
      </label>
    )
  }

  if (spec.type === "number") {
    return (
      <label className="rt-param">
        <span className="rt-param-label">{spec.label}<ParamTooltip spec={spec} /></span>
        <input
          type="number"
          step={1}
          value={value === null ? "" : value as number}
          min={spec.min ?? undefined}
          max={spec.max ?? undefined}
          aria-invalid={error !== null}
          aria-describedby={error ? `rt-param-error-${spec.name}` : undefined}
          onChange={e => onChange(e.target.value === "" ? null : Number(e.target.value))}
        />
        {error && <span className="rt-param-error" id={`rt-param-error-${spec.name}`}>{error}</span>}
      </label>
    )
  }

  if (spec.type === "choice") {
    return (
      <label className="rt-param">
        <span className="rt-param-label">{spec.label}<ParamTooltip spec={spec} /></span>
        <select value={String(value)} onChange={e => onChange(e.target.value)}>
          {(spec.options ?? []).map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
        </select>
      </label>
    )
  }

  return (
    <label className="rt-param">
      <span className="rt-param-label">{spec.label}<ParamTooltip spec={spec} /></span>
      <input
        type="text"
        value={value as string}
        onChange={e => onChange(e.target.value)}
      />
    </label>
  )
}

export function ParamTooltip({ spec }: { spec: ParamSpec }) {
  if (!spec.tooltip) return null
  return (
    <HoverReveal text={spec.tooltip}>
      <IconInfoCircle size={12} className="cfg-tooltip-icon" aria-label={`About ${spec.label}`} />
    </HoverReveal>
  )
}

/** Shown when a destructive run is blocked by locked drives. */
export function LockWarning({ count }: { count: number }) {
  return (
    <div className="rt-lock-warning">
      {count === 1 ? "1 drive is" : `${count} drives are`} locked — unlock before running a destructive operation.
    </div>
  )
}

/** Destructive targets that are in use (refused) or belong to an array (an
 *  extra confirmation per array, or refused when the host protects array
 *  members), from each drive's latest storage read. The
 *  confirm pop-up reads them again, fresh. */
export function StorageWarning({ targets }: { targets: Drive[] }) {
  const path = (d: Drive) => d.block_device ?? d.device
  const inUse = targets.filter(d => d.storage?.tier === "in_use").map(path)
  const isMember = (d: Drive) => d.storage?.tier === "member"
  const guarded = targets.filter(d => isMember(d) && d.storage?.members_protected).map(path)
  const members = targets.filter(d => isMember(d) && !d.storage?.members_protected).map(path)
  if (inUse.length === 0 && guarded.length === 0 && members.length === 0) return null
  return (
    <div className="rt-lock-warning">
      {inUse.length > 0 && <div>{inUse.join(", ")} {inUse.length === 1 ? "is" : "are"} in use — a destructive task will be refused.</div>}
      {guarded.length > 0 && (
        <div>
          {guarded.join(", ")} {guarded.length === 1 ? "belongs" : "belong"} to an array, pool or encrypted volume, which this host protects — a destructive task will be refused.
        </div>
      )}
      {members.length > 0 && (
        <div>
          {members.join(", ")} {members.length === 1 ? "belongs" : "belong"} to an array, pool or encrypted volume — you'll be asked to confirm each one.
        </div>
      )}
    </div>
  )
}

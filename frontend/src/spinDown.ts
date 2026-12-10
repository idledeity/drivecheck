import type { ConfirmRequest } from "./confirmContext"
import type { Drive, Job } from "./types"

/** A drive's name for spin-down messages: enough to tell it from its neighbors. */
export function spinDownName(d: Drive): string {
  return `${d.label ?? d.model ?? "drive"} (${[d.block_device ?? d.device, d.serial].filter(Boolean).join(", ")})`
}

/** Whether the menu offers it: the backend spins down only SATA and SAS disks. */
export function canSpinDown(d: Drive): boolean {
  return /^\/dev\/sd[a-z]+$/.test(d.block_device ?? "")
}

/** Why these drives can't be spun down now, or null. The backend checks again. */
export function spinDownBlocked(drives: Drive[], activeJobs: Job[]): string | null {
  const one = drives.length === 1
  if (activeJobs.length > 0) return one ? "It has a running or queued task" : "Some of them have running or queued tasks"
  const inUse = drives.filter(d => d.storage?.tier === "in_use")
  if (inUse.length > 0) {
    if (!one) return `${inUse.length} of them ${inUse.length === 1 ? "is" : "are"} in use on this system`
    const f = inUse[0].storage!.findings.find(f => f.tier === "in_use")
    return f ? `In use: ${f.kind}${f.name ? ` '${f.name}'` : ""} (${f.detail})` : "It's in use on this system"
  }
  return null
}

export function spinDownConfirmation(drives: Drive[]): ConfirmRequest {
  const one = drives.length === 1
  const members = drives.filter(d => d.storage?.tier === "member").length
  const array = members === 0 ? ""
    : one ? " It belongs to an array, pool or encrypted volume that isn't active here."
    : ` ${members} of them belong${members === 1 ? "s" : ""} to an array, pool or encrypted volume that isn't active here.`
  return {
    title: one ? "Spin down this drive for removal?" : `Spin down ${drives.length} drives for removal?`,
    detail: `${drives.map(spinDownName).join("; ")}. ${one ? "It stops and disappears" : "They stop and disappear"} `
      + `from the system until plugged back in or brought back here.${array}`,
    confirmLabel: "Spin down",
  }
}

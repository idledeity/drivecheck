import type { DriveStorage, StorageTier } from "./types"

export const TIER_LABEL: Record<StorageTier, string> = {
  in_use: "In use",
  member: "Array member",
  data: "Has data",
}

/** The card's one-word state: what the worst finding means for this drive.
    Without a storage read yet, the mount flag says what it can. */
export function storageSummary(storage: DriveStorage | null, isMounted: boolean): { tone: StorageTier | "none"; label: string } {
  if (!storage) return isMounted ? { tone: "in_use", label: "mounted" } : { tone: "none", label: "unmounted" }
  switch (storage.tier) {
    case "in_use": {
      const kinds = storage.findings.filter(f => f.tier === "in_use").map(f => f.kind)
      return { tone: "in_use", label: kinds.includes("Mounted filesystem") ? "mounted" : kinds.every(k => k === "Active swap") ? "swap" : "in use" }
    }
    case "member": return { tone: "member", label: "array member" }
    case "data":   return { tone: "data", label: "has data" }
    default:       return { tone: "none", label: "empty" }
  }
}

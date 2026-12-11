import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import DriveCard from "./DriveCard"
import DriveContextMenu from "./DriveContextMenu"
import RunTaskDialog from "./RunTaskDialog"
import GridControls from "./GridControls"
import SettingsOverlay from "./SettingsOverlay"
import WorkspacePanel from "./WorkspacePanel"
import { useAuth } from "./authContext"
import { toServerIso } from "./format"
import { useUnseenResults } from "./jobHistory"
import { JobsContext, type JobsContextValue } from "./jobsContext"
import ConfirmProvider from "./ConfirmProvider"
import { SmartReadContext, type SmartReadContextValue } from "./smartReadContext"
import { NotificationsContext, type NotificationsContextValue } from "./notificationsContext"
import LitBays from "./LitBays"
import PhantomCard from "./PhantomCard"
import { spinDownName } from "./spinDown"
import type { BayLed, BayLeds, Drive, Job, LocateStatus, NotificationAlerts, Settings, SortState, SpinDownState, StorageAck, StorageCheck } from "./types"
import { driveColorOrder, driveStyles } from "./charts/drivePalette"
import "./App.css"

const EMPTY_JOBS: Job[] = []
const NO_ALERTS: NotificationAlerts = { unacked: {}, drives: {} }
// Notifications change on SMART reads and task ends, not by the second.
const ALERTS_POLL_MS = 10_000

// A refused run's reason for the form. A storage refusal (409 with each
// drive's fresh check) names what it found: the confirm pop-up checked
// before, so the drive changed since, or its member wasn't ticked.
function refusalText(body: unknown): string | null {
  const b = body as { error?: string; storage?: Record<string, StorageCheck>; refused_guids?: string[] } | null
  if (!b?.error) return null
  const reasons = (b.refused_guids ?? []).map(g => b.storage?.[g]?.refusal).filter((r): r is string => !!r)
  return reasons.length > 0 ? `${b.error}. ${reasons.join("; ")}. Press Run to check again.` : b.error
}

function cmpStr(a: string | null | undefined, b: string | null | undefined) {
  if (a == null && b == null) return 0
  if (a == null) return 1
  if (b == null) return -1
  return a.localeCompare(b)
}

function cmpNum(a: number | null, b: number | null) {
  if (a === null && b === null) return 0
  if (a === null) return 1
  if (b === null) return -1
  return a - b
}

const HEALTH_RANK: Record<string, number> = { Healthy: 0, Aging: 1, Unrated: 2, Degraded: 3, Failing: 4, Critical: 5 }

function sortDrives(drives: Drive[], sort: SortState, jobs: Job[]): Drive[] {
  const taskRank = (guid: string) =>
    jobs.some(j => j.drive_guid === guid && j.status === "running") ? 0
    : jobs.some(j => j.drive_guid === guid && j.status === "queued") ? 1
    : 2

  return [...drives].sort((a, b) => {
    let cmp = 0
    switch (sort.key) {
      case "label":        cmp = cmpStr(a.label, b.label); break
      case "manufacturer": cmp = cmpStr(a.white_label ?? a.manufacturer_short, b.white_label ?? b.manufacturer_short); break
      case "model":        cmp = cmpStr(a.model, b.model); break
      case "capacity":     cmp = cmpNum(a.capacity_bytes, b.capacity_bytes); break
      case "health":       cmp = (HEALTH_RANK[a.health_status ?? ""] ?? 2) - (HEALTH_RANK[b.health_status ?? ""] ?? 2); break
      case "active_task":  cmp = taskRank(a.guid) - taskRank(b.guid); break
      case "first_seen":   cmp = cmpStr(a.first_seen, b.first_seen); break
      case "locked":       cmp = (a.locked ? 0 : 1) - (b.locked ? 0 : 1); break
      case "device":       cmp = cmpStr(a.device, b.device); break
      case "serial":       cmp = cmpStr(a.serial, b.serial); break
    }
    return sort.dir === "asc" ? cmp : -cmp
  })
}

/** How long a drive-list request may take before the page says the backend isn't responding. */
const DRIVES_TIMEOUT_MS = 10_000

export default function App() {
  const auth = useAuth()
  const [drives, setDrives] = useState<Drive[]>([])
  // Recently removed: shown as phantom cards, and left out of everything else.
  const [phantoms, setPhantoms] = useState<Drive[]>([])
  const [jobs, setJobs] = useState<Job[]>([])
  // Each drive's last finished task (a job, or a batch's steps), for idle cards.
  const [latestTasks, setLatestTasks] = useState<Record<string, Job[]>>({})
  const [selected, setSelected] = useState<string[]>([])
  const anchorRef = useRef<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [settings, setSettings] = useState<Settings | null>(null)
  const [contextMenu, setContextMenu] = useState<{ pos: { x: number; y: number }; guids: string[] } | null>(null)
  const [sort, setSort] = useState<SortState>({ key: "device", dir: "asc" })

  const closeContextMenu = useCallback(() => setContextMenu(null), [])
  const [runTaskGuids, setRunTaskGuids] = useState<string[] | null>(null)

  const handleDriveContextMenu = (guid: string, pos: { x: number; y: number }) => {
    if (selected.includes(guid) && selected.length > 1) {
      setContextMenu({ pos, guids: selected })
    } else {
      setSelected([guid])
      anchorRef.current = guid
      setContextMenu({ pos, guids: [guid] })
    }
  }
  // Persisted to sessionStorage so a refresh while Settings is open doesn't
  // silently drop back to the main view.
  const [settingsOpen, setSettingsOpen] = useState(() => sessionStorage.getItem("drivecheck.settingsOpen") === "1")

  useEffect(() => {
    fetch("/api/settings").then(r => r.json()).then(setSettings).catch(() => {})
  }, [])

  useEffect(() => {
    if (settingsOpen) sessionStorage.setItem("drivecheck.settingsOpen", "1")
    else sessionStorage.removeItem("drivecheck.settingsOpen")
  }, [settingsOpen])

  // The 2s polls double as the session check: a 401 (session expired, or the
  // password was changed) hands control back to AuthGate's login screen.
  // One request at a time, given up after DRIVES_TIMEOUT_MS: a backend stuck
  // on something gets a banner, not a pile of hung requests and a page that
  // says "Scanning…" forever.
  const [drivesLoaded, setDrivesLoaded] = useState(false)
  const drivesInFlight = useRef<Promise<void> | null>(null)
  // fresh: the caller just changed something, so a request already under
  // way (sent before the change) won't do; wait for it, then ask again.
  const loadDrives = (fresh = false): Promise<void> => {
    const pending = drivesInFlight.current
    if (pending) return fresh ? pending.then(() => loadDrives()) : pending
    const abort = new AbortController()
    const timer = setTimeout(() => abort.abort(), DRIVES_TIMEOUT_MS)
    const request = fetch("/api/drives", { signal: abort.signal })
      .then(r => {
        if (r.status === 401) { auth.expire(); return }
        if (!r.ok) throw new Error(`HTTP ${r.status}`)
        return r.json().then((data: Drive[]) => {
          setDrives(data.filter(d => !d.removed))
          setPhantoms(data.filter(d => d.removed))
          setDrivesLoaded(true)
          setError(null)
        })
      })
      .catch(() => setError(abort.signal.aborted ? "Backend not responding — retrying…" : "Backend unavailable — retrying…"))
      .finally(() => { clearTimeout(timer); drivesInFlight.current = null })
    drivesInFlight.current = request
    return request
  }

  const loadJobs = () =>
    fetch("/api/jobs")
      .then(r => {
        if (r.status === 401) { auth.expire(); return }
        if (!r.ok) throw new Error(`HTTP ${r.status}`)
        return r.json().then((polled: Job[]) => {
          const at = Date.now()
          setJobs(polled.map(j => ({ ...j, progress: { ...j.progress, received_at: at } })))
        })
      })
      .catch(() => {})

  useEffect(() => {
    loadDrives()
    loadJobs()
    // /api/drives is an in-memory read (no subprocess calls), so poll it
    // faster than the collector's 10s vitals cadence to keep the live
    // temp/IO readings on each DriveCard feeling current. /api/jobs is
    // likewise an in-memory read, polled on the same cadence for live
    // progress in the Queue tab and DriveCard task zones.
    const id = setInterval(() => { loadDrives(); loadJobs() }, 2_000)
    return () => clearInterval(id)
  }, [])

  // Unread counts for the bell and each drive card's alerts.
  const [alerts, setAlerts] = useState<NotificationAlerts>(NO_ALERTS)
  const loadAlerts = useCallback(() => {
    fetch("/api/notifications/alerts")
      .then(r => r.ok ? r.json() : null)
      // Only a reply of the right shape: anything else keeps the last one.
      .then(data => {
        if (data && typeof data.unacked === "object" && data.unacked !== null && typeof data.drives === "object" && data.drives !== null) setAlerts(data)
      })
      .catch(() => {})
  }, [])
  useEffect(() => {
    loadAlerts()
    const id = setInterval(loadAlerts, ALERTS_POLL_MS)
    return () => clearInterval(id)
  }, [loadAlerts])
  const notificationsContext: NotificationsContextValue = useMemo(() => ({
    alerts,
    refresh: loadAlerts,
    ack: (ids?: number[]) =>
      fetch("/api/notifications/ack", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(ids === undefined ? {} : { ids }),
      }).then(() => loadAlerts()).catch(() => {}),
  }), [alerts, loadAlerts])

  // Fetched at load and again whenever another job finishes.
  const finishedKey = useMemo(() => {
    const done = jobs.filter(j => j.finished_at)
    return `${done.length}|${done.map(j => j.finished_at!).sort().at(-1) ?? ""}`
  }, [jobs])
  useEffect(() => {
    fetch("/api/jobs/latest")
      .then(r => (r.ok ? r.json() : null))
      .then(data => { if (data) setLatestTasks(data) })
      .catch(() => {})
  }, [finishedKey])

  // The fetched last tasks, brought up to date with the live list: its copy
  // of a job wins (a fetch can catch a step's row before it is saved as
  // finished), and a job it has finished since counts too.
  const lastTaskByDrive = useMemo(() => {
    const byDrive = new Map<string, Map<string, Job>>()
    const add = (j: Job) => {
      const pool = byDrive.get(j.drive_guid) ?? new Map<string, Job>()
      pool.set(j.id, j)
      byDrive.set(j.drive_guid, pool)
    }
    Object.values(latestTasks).flat().forEach(add)
    jobs.forEach(add)
    const out = new Map<string, Job[]>()
    for (const [guid, pool] of byDrive) {
      const jobsHere = [...pool.values()]
      const last = jobsHere.filter(j => j.finished_at).sort((a, b) => a.finished_at!.localeCompare(b.finished_at!)).at(-1)
      if (!last) continue
      out.set(guid, last.batch ? jobsHere.filter(j => j.batch?.id === last.batch!.id) : [last])
    }
    return out
  }, [latestTasks, jobs])

  const cancelJob = (jobId: string) =>
    fetch(`/api/jobs/${jobId}/cancel`, { method: "POST" })
      .then(r => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`)
        return loadJobs()
      })
      .catch(() => setError("Backend unavailable — retrying…"))

  // Moves a queued job one place earlier or later among its drive's queued
  // jobs. A 409 (already first/last) just leaves the order as it is.
  const moveJob = (jobId: string, direction: "up" | "down") =>
    fetch(`/api/jobs/${jobId}/move`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ direction }),
    })
      .then(r => {
        if (!r.ok && r.status !== 409) throw new Error(`HTTP ${r.status}`)
        return loadJobs()
      })
      .catch(() => setError("Backend unavailable — retrying…"))

  // A batch moves and cancels as one unit; same handling as the single-job calls.
  const cancelBatch = (batchId: string) =>
    fetch(`/api/batches/${batchId}/cancel`, { method: "POST" })
      .then(r => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`)
        return loadJobs()
      })
      .catch(() => setError("Backend unavailable — retrying…"))

  const moveBatch = (batchId: string, direction: "up" | "down") =>
    fetch(`/api/batches/${batchId}/move`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ direction }),
    })
      .then(r => {
        if (!r.ok && r.status !== 409) throw new Error(`HTTP ${r.status}`)
        return loadJobs()
      })
      .catch(() => setError("Backend unavailable — retrying…"))

  const patchSettings = (updates: Partial<Settings>) =>
    fetch("/api/settings", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(updates),
    })
      .then(r => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`)
        return r.json().then(setSettings)
      })
      .catch(() => setError("Backend unavailable — retrying…"))

  // Finished jobs after this time are new results. On first use there's no
  // value yet: start from now rather than calling the whole history new.
  const jobsSeenAt = settings?.jobs_seen_at ?? null
  const needsSeenAt = settings !== null && !settings.jobs_seen_at
  useEffect(() => {
    if (needsSeenAt) patchSettings({ jobs_seen_at: toServerIso(Date.now()) })
  }, [needsSeenAt])
  const markJobsSeen = () => patchSettings({ jobs_seen_at: toServerIso(Date.now()) })
  const unseen = useUnseenResults(jobsSeenAt, jobs)

  const runOperation = (guids: string[], operation: string, params: Record<string, unknown>, storageAck?: StorageAck) =>
    postRun("/api/jobs", { guids, operation, params, ...(storageAck && { storage_ack: storageAck }) },
      "None of the selected drives can run this operation")

  const runRecipe = (guids: string[], recipe: string, params: Record<string, unknown>, stopOnFailure: boolean,
    storageAck?: StorageAck) =>
    postRun("/api/batches", { guids, recipe, params, stop_on_failure: stopOnFailure, ...(storageAck && { storage_ack: storageAck }) },
      "None of the selected drives can run this recipe")

  // Starts jobs (or batches); resolves to the reason the server refused, else null.
  const postRun = (url: string, body: object, noneCreated: string) =>
    fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    })
      .then(async r => {
        // A refusal (bad param, locked drive) is the server answering: report
        // its reason to the form. Only a failed request means it's unreachable.
        if (!r.ok) {
          const body = await r.json().catch(() => null)
          return refusalText(body) ?? `Request failed (HTTP ${r.status})`
        }
        const created: unknown = await r.json().catch(() => null)
        loadJobs()
        return Array.isArray(created) && created.length === 0 ? noneCreated : null
      })
      .catch(() => {
        setError("Backend unavailable — retrying…")
        return null
      })

  const handleSelect = (guid: string, e: React.MouseEvent) => {
    if (e.ctrlKey || e.metaKey) {
      setSelected(prev => prev.includes(guid) ? prev.filter(g => g !== guid) : [...prev, guid])
    } else if (e.shiftKey && anchorRef.current) {
      const guids = sortedDrives.map(d => d.guid)
      const anchorIdx = guids.indexOf(anchorRef.current)
      const clickIdx = guids.indexOf(guid)
      if (anchorIdx === -1) {
        setSelected([guid])
        anchorRef.current = guid
      } else {
        const lo = Math.min(anchorIdx, clickIdx)
        const hi = Math.max(anchorIdx, clickIdx)
        setSelected(guids.slice(lo, hi + 1))
      }
    } else {
      setSelected([guid])
      anchorRef.current = guid
    }
  }

  const handleSelectToggle = (guid: string) => {
    setSelected(prev => prev.includes(guid) ? prev.filter(g => g !== guid) : [...prev, guid])
  }

  const handleSelectAll = () => setSelected(drives.map(d => d.guid))

  const handleUnselectAll = () => setSelected([])

  // Full SMART reads asked for by hand, by drive, while they run. A drive
  // already being read isn't asked again; the ref sees a double click.
  const [smartReading, setSmartReading] = useState<ReadonlySet<string>>(new Set())
  const smartReadingRef = useRef<Set<string>>(new Set())
  const setReading = (guids: string[], on: boolean) => {
    const next = new Set(smartReadingRef.current)
    guids.forEach(g => (on ? next.add(g) : next.delete(g)))
    smartReadingRef.current = next
    setSmartReading(next)
  }
  const readSmart = (guids: string[]): Promise<boolean> => {
    const todo = guids.filter(g => !smartReadingRef.current.has(g))
    if (todo.length === 0) return Promise.resolve(false)
    setReading(todo, true)
    return fetch("/api/drives/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ guids: todo }),
    })
      .then(r => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`)
        return loadDrives(true)
      })
      .then(() => true)
      .catch(() => { setError("Backend unavailable — retrying…"); return false })
      .finally(() => setReading(todo, false))
  }
  const smartReadContext: SmartReadContextValue = { reading: smartReading, readSmart }

  const handleProbe = () => readSmart(selected.length > 0 ? selected : drives.map(d => d.guid))

  const handleScan = () =>
    fetch("/api/drives/scan", { method: "POST" })
      .then(r => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`)
        return loadDrives(true)
      })
      .catch(() => setError("Backend unavailable — retrying…"))

  const handleRename = (guids: string[], label: string | null) => {
    setDrives(prev => prev.map(d => guids.includes(d.guid) ? { ...d, label } : d))
    guids.forEach(guid =>
      fetch(`/api/drives/${guid}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label }),
      }).catch(() => setError("Backend unavailable — retrying…"))
    )
  }

  const handleSetBay = (guid: string, bay: string | null) => {
    setDrives(prev => prev.map(d => d.guid === guid ? { ...d, bay } : d))
    fetch(`/api/drives/${guid}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ bay }),
    }).catch(() => setError("Backend unavailable — retrying…"))
  }

  // Locate: the response carries the drive's new locate status (or, on a
  // 409, why it couldn't start, which the backend also keeps for the polls).
  const handleLocate = (guids: string[], action: "start" | "stop") => {
    guids.forEach(guid =>
      fetch(`/api/drives/${guid}/locate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action }),
      })
        .then(r => r.json().then((body: { locate?: LocateStatus | null; error?: string }) => {
          const now = new Date().toISOString()
          const locate: LocateStatus | null = r.ok
            ? body.locate ?? null
            : { active: false, ended_at: now, error: body.error ?? `HTTP ${r.status}`, now }
          setDrives(prev => prev.map(d => d.guid === guid ? { ...d, locate } : d))
        }))
        .catch(() => setError("Backend unavailable — retrying…"))
    )
  }

  // Bay LEDs: the response carries the bay's LEDs after; a refusal (no
  // permission, the enclosure said no) shows in the banner.
  const handleBayLed = (guids: string[], led: BayLed, on: boolean) => {
    guids.forEach(guid =>
      fetch(`/api/drives/${guid}/bay-led`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ led, on }),
      })
        .then(r => r.json().then((body: { bay_leds?: BayLeds; error?: string }) => {
          if (!r.ok) { setError(body.error ?? `Couldn't set the bay LED (HTTP ${r.status})`); return }
          setDrives(prev => prev.map(d => d.guid === guid ? { ...d, bay_leds: body.bay_leds ?? null } : d))
        }))
        .catch(() => setError("Backend unavailable — retrying…"))
    )
  }

  // One at a time: each takes seconds, and drives on one enclosure shouldn't
  // all change at once. A refusal stays up until dismissed.
  const [spinDown, setSpinDown] = useState<SpinDownState>({ pending: [], failures: [] })
  const handleSpinDown = async (guids: string[]) => {
    const targets = drives.filter(d => guids.includes(d.guid)).map(d => ({ guid: d.guid, name: spinDownName(d) }))
    const names = targets.map(t => t.name)
    setSelected(prev => prev.filter(g => !guids.includes(g)))
    setSpinDown(prev => ({
      pending: [...prev.pending, ...guids],
      failures: prev.failures.filter(f => !names.includes(f.name)),
    }))
    for (const { guid, name } of targets) {
      const error = await fetch(`/api/drives/${guid}/spin-down`, { method: "POST" })
        .then(async r => r.ok ? null : ((await r.json().catch(() => null))?.error ?? `HTTP ${r.status}`) as string)
        .catch(() => "No answer from the backend, so its state is unknown. Don't pull it yet.")
      await loadDrives(true)   // its phantom, before the pending state goes
      setSpinDown(prev => ({
        pending: prev.pending.filter(g => g !== guid),
        failures: error === null ? prev.failures : [...prev.failures, { name, error }],
      }))
    }
  }
  const clearSpinDownFailures = () => setSpinDown(prev => ({ ...prev, failures: [] }))

  const handleSetLocked = (guids: string[], locked: boolean) => {
    setDrives(prev => prev.map(d => guids.includes(d.guid) ? { ...d, locked } : d))
    guids.forEach(guid =>
      fetch(`/api/drives/${guid}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ locked }),
      }).catch(() => setError("Backend unavailable — retrying…"))
    )
  }

  // Pre-computed once per jobs change: avoids O(drives × jobs) scans in the
  // render and gives DriveCard stable array references for queuedJobs.
  const { activeJobMap, queuedJobsMap } = useMemo(() => {
    const running = new Map<string, Job>()
    const queued  = new Map<string, Job[]>()
    for (const j of jobs) {
      if (j.status === "running") {
        if (!running.has(j.drive_guid)) running.set(j.drive_guid, j)
      } else if (j.status === "queued") {
        const arr = queued.get(j.drive_guid)
        if (arr) arr.push(j)
        else queued.set(j.drive_guid, [j])
      }
    }
    // Queued jobs in run order; the list itself comes back in creation order.
    for (const arr of queued.values()) arr.sort((a, b) => (a.queue_position ?? 0) - (b.queue_position ?? 0))
    // Active = running job if present, else the next queued one
    const active = new Map<string, Job>(running)
    for (const [guid, arr] of queued) {
      if (!active.has(guid)) active.set(guid, arr[0])
    }
    return { activeJobMap: active, queuedJobsMap: queued }
  }, [jobs])

  // Unseen finished jobs per drive, newest first, for the drive cards' new-result dot.
  const unseenByDrive = useMemo(() => {
    const m = new Map<string, Job[]>()
    for (const j of unseen) {
      const arr = m.get(j.drive_guid)
      if (arr) arr.push(j)
      else m.set(j.drive_guid, [j])
    }
    return m
  }, [unseen])

  const sortedDrives = useMemo(
    () => sortDrives(drives, sort, jobs),
    [drives, sort, jobs],
  )

  // Phantoms keep their place among the live cards.
  const cards = useMemo(() => sortDrives([...drives, ...phantoms], sort, jobs), [drives, phantoms, sort, jobs])

  // Each drive's history-chart color, as Health > Trends assigns it, for the
  // trend popovers on its card. Keyed on the order so the styles (and the
  // memoized charts in an open popover) survive the 2s poll.
  const colorKey = driveColorOrder(drives).join(",")
  const trendStyles = useMemo(() => driveStyles(colorKey ? colorKey.split(",") : []), [colorKey])

  const jobsContext: JobsContextValue = { jobs, unseen, lastTasks: lastTaskByDrive, cancelJob, moveJob, cancelBatch, moveBatch, runOperation, runRecipe, markJobsSeen }

  return (
    <JobsContext.Provider value={jobsContext}>
    <NotificationsContext.Provider value={notificationsContext}>
    <SmartReadContext.Provider value={smartReadContext}>
    <ConfirmProvider>
    <div>
      {error && <div className="status-error">{error}</div>}
      <div className="page-label">
        drivecheck
        <GridControls
          drives={drives}
          selected={selected}
          onSelectAll={handleSelectAll}
          onUnselectAll={handleUnselectAll}
          onProbe={handleProbe}
          onScan={handleScan}
          onOpenSettings={() => setSettingsOpen(true)}
          username={auth.username}
          onSignOut={auth.signOut}
          sort={sort}
          onSortChange={setSort}
        />
      </div>
      {spinDown.failures.length > 0 && (
        <div className="status-error" role="alert">
          {spinDown.failures.map(f => <div key={f.name}>Couldn't spin down {f.name}: {f.error}</div>)}
          <button className="text-link-btn" onClick={clearSpinDownFailures}>Dismiss</button>
        </div>
      )}
      <LitBays drives={drives} />
      {cards.length === 0
        ? <p className="status-scanning">{drivesLoaded ? "No drives found." : "Scanning…"}</p>
        : <div className="card-grid">
            {cards.map(d => d.removed || spinDown.pending.includes(d.guid) ? (
              <PhantomCard key={d.guid} drive={d} onChanged={() => loadDrives(true)} />
            ) : (
              <DriveCard
                key={d.guid}
                drive={d}
                selected={selected.includes(d.guid)}
                onSelect={(e) => handleSelect(d.guid, e)}
                onContextMenu={handleDriveContextMenu}
                onSelectToggle={() => handleSelectToggle(d.guid)}
                footerSignals={settings?.footer_signals}
                job={activeJobMap.get(d.guid)}
                queuedJobs={queuedJobsMap.get(d.guid) ?? EMPTY_JOBS}
                newResults={unseenByDrive.get(d.guid) ?? EMPTY_JOBS}
                lastTask={lastTaskByDrive.get(d.guid) ?? EMPTY_JOBS}
                menuOpen={contextMenu !== null}
                trendStyle={trendStyles[d.guid]}
                onLocate={action => handleLocate([d.guid], action)}
                onBayLed={(led, on) => handleBayLed([d.guid], led, on)}
              />
            ))}
          </div>
      }
      {settingsOpen && <SettingsOverlay onClose={() => setSettingsOpen(false)} />}
      {contextMenu && (
        <DriveContextMenu
          pos={contextMenu.pos}
          guids={contextMenu.guids}
          drives={drives}
          onClose={closeContextMenu}
          onSetLocked={handleSetLocked}
          onRename={handleRename}
          onLocate={handleLocate}
          onBayLed={handleBayLed}
          onSpinDown={guids => void handleSpinDown(guids)}
          onRunTask={setRunTaskGuids}
          activeJobs={contextMenu.guids.map(g => activeJobMap.get(g)).filter((j): j is Job => j !== undefined)}
        />
      )}
      {runTaskGuids && (
        <RunTaskDialog drives={drives} guids={runTaskGuids} onClose={() => setRunTaskGuids(null)} />
      )}
      <WorkspacePanel drives={drives} selected={selected} onSetBay={handleSetBay} />
    </div>
    </ConfirmProvider>
    </SmartReadContext.Provider>
    </NotificationsContext.Provider>
    </JobsContext.Provider>
  )
}

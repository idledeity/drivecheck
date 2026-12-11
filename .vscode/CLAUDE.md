# CLAUDE.md — drivecheck

Project context for AI-assisted development. Paste this at the start of each session.

---

## Project Summary

A browser-based drive health evaluation and monitoring tool for Linux. The core use
case is vetting used hard drives before trusting them with data — running SMART tests,
collecting SMART attributes, optionally running badblocks, and producing a report.
Distinct from passive monitoring tools like Scrutiny in emphasis: drivecheck is
task-first. History and monitoring are supported but not the lead.

The name works on both levels: "check a drive" for active evaluation, "check in on
drives" for ongoing monitoring.

---

## What This Is Not

- Not a replacement for Scrutiny (drivecheck is task-first; monitoring is secondary)
- Not a user-facing SaaS product
- Not a complex multi-user system
- A personal/homelab tool intended for eventual public release on GitHub

---

## Terminology

| Term | Definition |
|---|---|
| **DriveDescriptor** | Minimal scan output — device path, access type, info name. Produced by scan probes. No GUID, no traits. |
| **DriveContext** | Collector-assembled identity object — GUID + DriveDescriptor + DriveTraits. Passed to traits probes, telemetry probes, operations, and jobs. |
| **DriveSnapshot** | Point-in-time capture of a single collector poll — telemetry + health + extras + probe log. Persisted to SQLite. |
| **DriveState** | Live in-memory view of a drive — DriveContext + DriveTraits + DriveAttachment + current DriveSnapshot. Lives in the registry. |
| **DCSignals** | Drivecheck-normalized health signals mapped from raw protocol data. Protocol-agnostic. |
| **Scan probe** | A configurable script that discovers attached drives and returns DriveDescriptors. |
| **Traits probe** | A configurable script that receives a DriveContext and returns DriveTraits. Run on drive discovery and at a reduced interval. |
| **Telemetry probe** | A configurable script that receives a DriveContext + DriveSnapshot, enriches the snapshot, and returns it. Run every collector cycle. |
| **Probe chain** | Ordered list of telemetry probes run per drive per collector cycle. Last probe has final authority over any field. |
| **Operation** | A user-initiated task performed on a drive (SMART test, badblocks scan, etc.). Distinct from probes. |
| **Job** | A running or completed instance of an operation against a specific drive. |
| **Drive Record** | The persistent SQLite entry for a known drive, keyed by GUID. |
| **Registry** | Module-level dict in collector.py holding the current DriveState for every attached drive. Source of truth for all live API responses. |

---

## Stack

### Backend
- **Language:** Python 3.x
- **Framework:** Flask (minimal, no async, no ORM)
- **Concurrency:** Python `threading` module (standard library)
  - Collector runs as a daemon thread; due channels are submitted to a
    `ThreadPoolExecutor` (`collector.max_workers`) for per-drive polling
  - The Operations/Jobs threading model is target design, not yet implemented
    (see Project Status)
- **Subprocess:** Standard `subprocess` module wraps all CLI tools
- **No external job queue** (no Celery, no Redis) — threading is sufficient for
  a handful of concurrent drive tests
- **No ORM** — raw `sqlite3` from the standard library

### Frontend
- **Language:** TypeScript
- **Framework:** React + Vite
- **Styling:** Minimal — hand-rolled CSS or single-file classless library (e.g. Pico.css)
- **No component library** (no MUI, no Chakra, etc.)
- **No state management library** (React built-in useState/useContext only)
- **HTTP:** Native `fetch` API only (no Axios)
- **Live updates:** Polling only — no SSE, no WebSockets
  - Currently a flat 30s interval in `App.tsx`. Adaptive interval (2s active / 10s idle)
    is target design, depends on Jobs (see Project Status)
  - Multiple concurrent fetches fired in useEffect; page sections update independently as they resolve
  - A page refresh always produces correct state — no reconnect or session-tracking logic needed

### Communication
- **REST only:** Flask serves JSON API endpoints for drive listing, job control, reports, and collector state
- No push mechanism of any kind — polling is the single update model throughout the UI

### Auth
- Single username/password configured in a config file (YAML)
- Flask session cookie after successful login — no re-entry per page
- Protects all routes; no roles, no registration, no password reset
- Pattern consistent with Transmission, OctoPrint, Jellyfin

### Storage
- **SQLite** is the primary persistent store (`data/drivecheck.db`)
  - Drive records, jobs, operation results, and all time-series data persist across restarts
  - Raw `sqlite3` module only — no ORM
  - **WAL mode is required** (`PRAGMA journal_mode=WAL`) — enables concurrent readers alongside
    the collector writer; set once at DB initialization
  - **All times are UTC** — aware datetimes in memory, ISO strings with a `+00:00` offset in the
    DB and API, via `system_utils/clock.py` (`clock.now()`, `clock.iso()`, `clock.parse()`).
    Never `datetime.now()` / `.isoformat()` / `fromisoformat()` directly: naive local times jump
    an hour at DST. One string format, so stored times sort as text in time order (SQL range
    filters rely on it). Local time is the browser's job, for display; it sends times as UTC
    (`format.toServerIso`). Pre-2026-11-22 values inside JSON blobs are naive local —
    `clock.parse` reads those as local
- **JSON/HTML report files** written to `data/reports/` on job completion
  - Byproduct of completion, not the source of truth
  - Self-contained HTML report is available as a download link from the UI
  ```
  data/
    drivecheck.db
    reports/
      <drive-guid>/
        <timestamp>.json
        <timestamp>.html
  ```

### Collector
A background thread that runs continuously alongside Flask, independent of any user
activity or job execution.

**Responsibilities:**
- Run the scan probe to discover attached drives, on the `scan` timer
- Deduplicate discovered drives by serial number, scoring candidate descriptors to
  pick the best access path (see Deduplication)
- For each newly discovered drive, assign a GUID (uuid5 of serial or device name),
  build a DriveContext, and upsert the Drive Record in SQLite
- Run the traits probe chain on discovery to populate DriveTraits, and again on a
  reduced interval (`traits` channel) to refresh identity fields for known drives
- Run the telemetry probe chain for each drive on its `telemetry` channel; update the
  in-memory DriveState registry and write drive_signals + drive_heartbeats to SQLite
- Persist the most recent telemetry run's raw probe output (`snapshot.extras`) to
  drive_raw_snapshots for each drive on its `snapshot` channel
- Read cheap temperature + disk IO activity on each drive's `vitals` channel; update
  `DriveState.vitals` and write a drive_vitals row

**Threading:**
- Collector loop runs as a daemon thread started at Flask startup, ticking every
  `_TICK_INTERVAL` (1s) to check which drives/channels are due
- WAL mode ensures collector writes don't block API request threads (implemented in `db.py`)
- Each tick *submits* due channels to a `ThreadPoolExecutor`
  (`collector.max_workers`, default 4, `thread_name_prefix="collector-poll"`)
  rather than running them inline — a slow probe for one drive can't delay
  polling for others. `_inflight: dict[(guid, channel) -> Future]` (guarded by
  `self._lock`) prevents double-submission if a channel's previous run hasn't
  finished by its next due time; if still in flight, `_maybe_run_channel`
  returns the existing future instead of re-submitting, so callers that wait
  on a tick's futures (e.g. `trigger_poll`) still block on it.
- The next due time for a channel is computed and stored at submission time,
  not completion — so a slow probe doesn't skew that drive's stagger phase.
- `_run_channel_safe` wraps each probe run in `try/except`, logging
  `f"[collector] {channel} failed for {guid}: {e}"` to stderr — one drive's
  exception can't kill the collector loop or affect other drives.
- `_run_channel_safe` (and the scan path in `_do_tick`) wrap probe execution in
  `drive_tools.timeout.ProbeTimeout(collector.probe_timeout)`, an ambient
  per-thread timeout (default 30s). `drive_tools/smartctl.py` and
  `drive_collector/probes/vitals/block_device.py` read it via `get_timeout()` and pass it to
  `subprocess.run`, returning `{}`/`None` on `TimeoutExpired`. Probes
  themselves stay timeout-agnostic — they read fields via `.get()` with
  defaults, so a timed-out call degrades to "unknown" for that cycle rather
  than hanging the worker indefinitely.
- `stop()` sets `self._stop_event` and joins the collector thread (timeout 5s);
  `_loop` checks `_stop_event.is_set()` each iteration and uses
  `_stop_event.wait(_TICK_INTERVAL)` instead of `time.sleep`, so shutdown is
  immediate rather than waiting out the current tick interval.
  `_executor.shutdown(wait=False)` lets any in-flight probes finish on their
  own (bounded by `probe_timeout`) without blocking shutdown further. `app.py`
  registers `atexit.register(collector.stop)`.
- `_loop` wraps each `_tick()` call in `try/except Exception` (logging
  `f"[collector] tick failed: {e}"` to stderr) so an error outside
  `_run_channel_safe` (e.g. in `_run_scan` or pruning) can't silently kill the
  daemon thread.

**Polling intervals (per-channel, phase-staggered):**
- Configurable in `config.yaml` under `collector.poll_intervals` — currently
  `telemetry` (default 1800s: the attribute read, `smartctl -A -H`, via each
  probe's optional `run_attributes()`; busy-gated, see below), `snapshot`
  (default 21600s/6h: the full read, `smartctl -a`, saved as a raw snapshot,
  runs even when idle), `vitals` (default 10s: cheap temperature +
  disk IO activity, written to drive_vitals), and `traits` (default 86400s/24h:
  re-run traits probes for already-known drives). Drive discovery runs on its own
  `collector.scan_interval` (default 300s), unstaggered.
- Each drive is assigned a phase fraction from its position in the sorted GUID list
  (`index / drive_count`), so drives are spread evenly across each channel's interval
  instead of bursting all at once. Phase fractions are recomputed whenever the drive
  set changes.
- `next_due` is computed directly from the phase grid (`_compute_next_due` in
  `collector.py`) — no separate cooldown or `last_run_at` tracking. If the natural
  next slot would land less than half an interval away (e.g. right after a forced
  refresh), it's pushed out by one more interval — this is the only debounce.
- **SMART reads wear parked drives.** On a drive whose heads have parked (Exos
  parks after ~2 min idle) every smartctl command except `-i` loads them — one
  load/unload cycle per invocation, whatever it reads (measured 2026-11-13; the
  old 5-min `-a` cost ~288 cycles/day per Exos). So the `telemetry` read only
  runs when vitals saw I/O within `collector.smart_activity_window` (default
  60s; 0 = ungated); otherwise it stays due until the drive is busy. A drive
  vitals can't measure I/O on counts as busy. A full read (scheduled, a job's
  capture, the Probe button / `/api/drives/refresh`) pushes both channels out.
  On older kernels (bitbunker's 5.15) SMART passthrough *is* counted in
  `/sys/class/block/*/stat` (6.x stops counting it by default): vitals' own
  temperature reads showed every idle SAS drive ~5% busy and always "did I/O",
  so the gate never held a read back (found 2026-12-09). `sysfs_io` now runs
  first in the chain and its `after_chain` hook re-reads the counters after
  the other probes, so the next tick measures from past them. On restart each drive's latest raw
  snapshot is restored as its live state (`_restore_snapshot`), so a restart
  reads nothing until the full read falls due. Never add frequent smartctl
  polling of idle drives.
- `POST /api/drives/refresh` marks the `telemetry` channel as due now and ticks
  immediately; the normal due-check + debounce handles the rest, so a manual
  refresh can't destroy staggering or double-fire. An optional JSON body
  `{"guids": [...]}` targets just those drives (404 if any guid is unknown);
  omitting the body (or `guids`) refreshes every known drive. The frontend
  reaches it only through `readSmart` (`smartReadContext`, provided by App),
  which tracks which drives are mid-read: the Probe button, the drive menu's
  "Read SMART now", and `ReadSmartButton` ("Read now") on the SMART page /
  Report read line, their empty states and `DriveOverview` (Health > Overview
  and the card's health popover). The card's self-test popover says
  "reading…" in place of the SMART read's age meanwhile.
- `POST /api/drives/scan` forces an immediate drive scan — sets `_scan_due` to
  the epoch and ticks, so `_run_scan()` runs this tick regardless of
  `scan_interval`. Newly discovered drives get all channels due immediately
  (see below), so they're fully populated by the time this call returns.
- New drives have all channels due immediately on registration, so they get
  telemetry, a baseline raw snapshot, and a first vitals reading in the same tick
  they're discovered.

**Cold start:** `collector.start()` launches the background thread immediately —
Flask binds its port without delay. `GET /api/drives` calls
`collector.wait_for_scan()`, which blocks on a `threading.Event` set once the
first `_run_scan()` completes (bounded by `probe_timeout`; a no-op on later
ticks once set). This guarantees the registry has identity fields
(serial/model/capacity from discovery's traits probe) for every drive on the
first `/api/drives` response, without delaying server startup — telemetry/vitals
for that first response may still be default until their probes finish on the
executor.

### Deployment
- Runs directly on Linux (no Docker required)
- Flask serves both the API and the built React static files
- Docker Compose can be added later if useful for distribution

---

## Project Layout

```
drivecheck/
├── backend/
│   ├── .venv/
│   ├── app.py                  (Flask entry point + API routes)
│   ├── cfg.py                   (typed config registry — register()/get()/set(), backed by config.yaml)
│   ├── db.py                   (SQLite schema + access)
│   ├── settings.py             (user settings, persisted to data/settings.json)
│   ├── models.py                (DriveDescriptor, DriveContext, DriveState, DriveSnapshot, DCSignals, etc.)
│   ├── drive_collector/
│   │   ├── collector.py        (background polling thread + registry)
│   │   └── probes/
│   │       ├── scan/smartctl_scan.py             (default scan probe)
│   │       ├── traits/smartctl_traits.py         (default traits probe)
│   │       └── telemetry/smartctl_telemetry.py   (default telemetry probe)
│   ├── analysis/
│   │   ├── descriptor_rank.py  (scores DriveDescriptor candidates for dedup)
│   │   ├── severity.py         (shared ok/warn/crit threshold helper)
│   │   ├── health/             (scorer: factor tests + combiner -> DriveHealth; see Health score)
│   │   └── smart_attributes.py (judges stored AttributeFact rows -> AttributeRow statuses, when served)
│   └── drive_tools/
│       └── smartctl.py         (raw subprocess wrapper around smartctl -j)
├── frontend/
│   └── src/
│       ├── App.tsx, App.css
│       ├── DriveCard.tsx, DriveCard.css
│       ├── WorkspacePanel.tsx, WorkspacePanel.css  (tab shells — Health implemented, others stubs)
│       ├── HealthTab.tsx, HealthTab.css            (Health sub-tabs: Overview/Report/Trends)
│       ├── TrendsPanel.tsx                         (Health > Trends: filter row + history charts)
│       ├── SmartAttributesPanel.tsx                (SMART attributes sub-page)
│       ├── charts/             (history charts — see Charts below)
│       ├── signals.ts          (signal descriptors + footer signal defaults)
│       ├── format.ts
│       ├── types.ts
│       └── main.tsx
├── data/
│   ├── drivecheck.db
│   ├── settings.json
│   └── reports/
│       └── <drive-guid>/
│           ├── <timestamp>.json
│           └── <timestamp>.html
└── config.yaml
```

`drive_tools/base.py`, `drive_tools/badblocks.py`, and `job_registry.py` aren't shown
above — they're part of the not-yet-built Operations/Jobs system (see Operation
Architecture and Project Status).

---

## Probe System

### Overview
The collector delegates data collection to a probe system, organized as
`drive_collector/probes/scan/`, `drive_collector/probes/traits/`, `drive_collector/probes/telemetry/`, `drive_collector/probes/vitals/` subpackages.
Each stage's probe list (`scan_probes`, `traits_probes`, `telemetry_probes`,
`vitals_probes` in `config.yaml`) is loaded by dotted path via
`collector._load_probes` (see Probe config below), so users can write their
own probes and add them to the configured lists. Telemetry and vitals probes
are chained — each receives and returns the aggregate object (`DriveSnapshot` /
`DriveVitals`), enriching it before passing it to the next, with the last probe
having final authority over any field. Scan probes run independently and their
descriptor lists are concatenated; traits probes run independently per
descriptor and their results are merged field-by-field (last probe's non-None
value wins — `_merge_traits` in `collector.py`).

### Scan probes
Discover attached drives. Take no arguments. Return a list of `DriveDescriptor`s.
The default (`drive_collector/probes/scan/smartctl_scan.py`) runs `smartctl --scan -j` and parses
the result. Could be swapped for `lsblk`, a vendor tool, or any custom discovery
logic. If `scan_probes` lists more than one, each runs independently and their
descriptor lists are concatenated — the collector's existing dedup-by-serial
logic (see Deduplication) resolves any overlaps.

```python
def run() -> list[DriveDescriptor]:
    ...
```

### Traits probes
Populate `DriveTraits` for a specific drive. Receive a `DriveDescriptor` — at this
point no GUID has been assigned yet — and return a `DriveTraits`. Run by the
collector on first discovery of a drive (against a blank `DriveTraits`), and
again on a reduced interval (`poll_intervals.traits`, default 24h, on its own
`"traits"` channel) for already-known drives — that refresh merges onto the
drive's *existing* `state.traits` so a probe that transiently returns `None`
for a field doesn't wipe out previously known identity info. If `traits_probes`
lists more than one, each runs independently against the descriptor and results
are merged field-by-field — last probe's non-None value wins for each field
(`_merge_traits` in `collector.py`). A traits refresh also calls
`db.upsert_drive_record()` so `drive_records` identity fields stay current.

```python
def run(descriptor: DriveDescriptor) -> DriveTraits:
    ...
```

### Telemetry probes
Receive and return the full `DriveSnapshot`, chained in `telemetry_probes`
(config) order with the last probe having final authority over any field. Each
probe enriches:
- `snapshot.telemetry` — a fresh `DriveTelemetry(signals, last_polled_at)`
  (normalized DCSignals fields)
- `snapshot.extras` — free-form dict for anything without a first-class field
  (e.g. `extras["smartctl"]` holds the full raw `smartctl -a -j` output)
- `snapshot.probe_log` — append a `ProbeRecord` on completion

```python
def run(snapshot: DriveSnapshot, context: DriveContext) -> DriveSnapshot:
    ...
```

The collector starts each poll with a fresh `DriveSnapshot()` and threads it
through `telemetry_probes` (loaded from config) in order; the result becomes
`state.snapshot`.

### Vitals probes
Receive and return the full `DriveVitals`, chained in `vitals_probes` (config)
order. Each probe checks what's already filled in and fills in what it can.
A probe may also define `after_chain(vitals, state)`, which the collector
calls (in chain order) once every probe's `run` has finished.
- `drive_collector/probes/vitals/sysfs_io.py` — runs first; reads `/sys/class/block/<dev>/stat` and sets `io`
  from the delta against the previous tick's reading, carried on
  `state.vitals.io_raw` (collector-internal, not exposed via the API). First
  reading for a drive leaves `io` at its zero default since there's no previous
  sample yet. Its `after_chain` re-reads the counters after the temperature
  probes, so their commands (counted as I/O on 5.15) never reach the rates or
  the activity window. A probe placed ahead of it gets counted.
- `drive_collector/probes/vitals/hwmon_temp.py` — if `/sys/block/<dev>/device/hwmon*`
  exists (drivetemp bound), sets `temp`, `temp_source = "hwmon"`, and `extras`
  (other `temp1_*` thresholds). No-op (returns `vitals` unchanged) if hwmon is
  unavailable — true today for all native SAS drives (see Project Status).
- `drive_collector/probes/vitals/scsi_temp.py` — only acts if `vitals.temp is None`,
  for `-d scsi` drives at `/dev/sd*`: one LOG SENSE of the Temperature page
  (0x0D) through the root-owned helper `/usr/local/sbin/drivecheck-scsi-temp`
  (`scripts/install-scsi-temp.sh`; runs `sg_logs --page=0xd --maxlen=64 -xx
  --readonly --raw`), `temp_source = "scsi_log"`. `smartctl -A` sends a SAS
  drive ~14 commands for the same number (measured 2026-12-09). A helper sudo
  refuses is asked again every 10 min (installing needs no restart); a drive
  whose page gives no temperature is left to smartctl until restart. The
  helper exists because sudoers can't limit `sg_logs` to reads: its `*`
  matches spaces, so `/dev/sd*` would allow `--reset`.
- `drive_collector/probes/vitals/smartctl_vitals.py` — only acts if `vitals.temp is None`.
  ATA (`sat`/`ata`) drives: `smartctl -l scttempsts` (3 commands against
  `-A`'s 4-6); a drive whose reply has no temperature (no SCT) gets `-A` from
  then on. Others: `smartctl -A`. Sets `temp_source = "smartctl"`.
- `drive_collector/probes/vitals/mount_status.py` — reads `/proc/mounts` and sets
  `state.attachment.is_mounted` (true if `block_device` or any of its
  partitions appears as a mount source). Side-effect on `attachment`, not
  `vitals` — mount status isn't part of the persisted vitals history.

The first three are no-ops (return `vitals` unchanged) if
`state.attachment.block_device` is `None` (no resolved block device — see
DriveAttachment); `mount_status` instead sets `is_mounted = False` in that case.

```python
def run(vitals: DriveVitals, state: DriveState) -> DriveVitals:
    ...
```

The collector starts each vitals tick with a fresh `DriveVitals(captured_at=...)`
and threads it through `vitals_probes` (loaded from config) in order; the
result becomes `state.vitals` and is persisted via `db.record_vitals()`.

### Probe config
Each stage's probe list is configured in `config.yaml` as dotted import paths,
loaded via `collector._load_probes`:

```yaml
scan_probes:
  - drive_collector.probes.scan.smartctl_scan

traits_probes:
  - drive_collector.probes.traits.smartctl_traits

telemetry_probes:
  - drive_collector.probes.telemetry.smartctl_telemetry

vitals_probes:
  - drive_collector.probes.vitals.sysfs_io
  - drive_collector.probes.vitals.hwmon_temp
  - drive_collector.probes.vitals.scsi_temp
  - drive_collector.probes.vitals.smartctl_vitals
  - drive_collector.probes.vitals.mount_status
```

Users can write their own probe module (matching the `run()` signature for
that stage) and add it to the relevant list — no core code changes needed.

### Deduplication
Multiple scan probes or a single scan probe may return multiple descriptors for the
same physical drive (e.g. `/dev/sdb` and `/dev/bus/1 -d megaraid,0` for the same
drive behind a MegaRAID controller). The collector deduplicates by serial number
after the traits probe populates `DriveTraits`. All access paths are preserved
in `DriveState.attachment.descriptors`; the preferred path (first successful one)
is in `DriveState.attachment.device_path`.

If two access paths return different data for the same drive, both raw results are
stored in `extras` and merged at the dc_signals layer with defined precedence.

---

## Data Model

### Three-tier hierarchy

| Class | Created by | Contains | Passed to |
|---|---|---|---|
| `DriveDescriptor` | Scan probes | device path, access type, info name | Collector |
| `DriveContext` | Collector | GUID + DriveDescriptor + DriveTraits | Traits probes, Telemetry probes, Operations, Jobs |
| `DriveTraits` | Traits probes | serial, model, capacity, drive_type, etc. | DriveState, DriveContext, SQLite |
| `DriveSnapshot` | Telemetry probe chain | telemetry + health + extras + probe_log | SQLite (persisted per poll) |
| `DriveState` | Collector | DriveContext + DriveTraits + DriveAttachment + current DriveSnapshot | Registry, API |

### DriveDescriptor
Minimal scan output — just enough to identify and reach a drive.
- `device_name` — e.g. `/dev/sda` or `/dev/bus/1`
- `access_type` — e.g. `scsi`, `megaraid,0`, `ata` (passed as `-d` flag to smartctl)
- `info_name` — human-readable, e.g. `/dev/bus/1 [megaraid_disk_00]`

### DriveContext
Stable identity assembled by the collector after GUID lookup. Universal context
object passed to telemetry probes, operations, and jobs.
- `guid` — internal GUID (assigned on first detection, never changes)
- `descriptor` — the DriveDescriptor
- `traits` — DriveTraits (populated by traits probes)

### DriveTraits
Intrinsic physical characteristics. Stable across polls.
- `serial`, `model`, `capacity_bytes`
- `drive_type` — `"HDD"` | `"SSD"` | `"NVMe"` | `"SAS"` | `"Unknown"`
- `form_factor`, `rpm`, `bus`

### DriveAttachment
How the drive is attached right now — ephemeral.
- `device_path` — preferred access path
- `descriptors` — all DriveDescriptors that resolved to this serial
- `is_mounted` — whether `block_device` (or any of its partitions) is currently
  mounted, refreshed each vitals tick by `drive_collector/probes/vitals/mount_status.py`
- `block_device` — underlying block device name (e.g. `"sdb"`), resolved once at
  discovery time via `lsblk` by matching `traits.serial`; `None` if no match
  (e.g. drives with no serial). Used by the vitals probes for sysfs lookups.
- `storage` — `StorageFacts`: per node (disk + partitions) the udev blkid
  signature (`ID_FS_*`, `ID_PART_ENTRY_*`), holders (md / dm), mountpoints, swap;
  plus imported ZFS pools and SCSI vendor/model. Read by `drives/storage_stack.py`
  from sysfs, `/run/udev/data`, `/proc` — no subprocess, no root — each vitals
  tick, built into the collector (not a configurable probe: destructive-op
  safety depends on it). Facts only; `analysis/storage_membership.py` judges them
  when served into tiers: `in_use` (mounted, swap, assembled md/dm, imported ZFS,
  HW RAID virtual disk, O_EXCL busy) refuses destructive ops outright; `member`
  (array/pool/crypto signature or array partition type, nothing holding it —
  e.g. an exported ZFS pool) refuses unless the request acknowledges each
  finding's `key`; `data` (plain filesystem / partition table) only warns.
  Never periodically O_EXCL-open drives (`check_exclusive` is for the
  pre-destructive check only): it could make the user's own assemble fail.
  Two facts need the drive's own bytes — an LVM PV's VG (first 8 KiB) and a
  btrfs filesystem's device count (superblock at 64 KiB); those reads are
  cached per signature uuid so the vitals tick never re-reads a parked drive.
  Test fixtures are real host snapshots (`tests/drives/fixtures/storage/capture.py`).
  Enforcement (`drives/storage_guard.py` `check_destructive`, a fresh read with
  the O_EXCL test): destructive `POST /api/jobs` and destructive-recipe
  `POST /api/batches` answer 409 `{storage: {guid: check}, refused_guids,
  in_use_guids}` unless every drive passes, given the body's `storage_ack`
  (`{guid: [finding key]}`); the acknowledged keys are stored on each
  destructive job (`Job.storage_ack`, `jobs.storage_ack_json`) and
  `JobRegistry._execute` checks the drive again right before each destructive
  job runs — a drive that changed while queued fails the job. `POST
  /api/drives/storage-check {guids}` gives the same fresh check for the
  confirmation UI. The older mount/O_EXCL check in `LoggedProcessOperation`
  stays as a last line just before the process starts.
  Frontend: `DestructiveConfirmDialog` calls storage-check when it opens and
  lists findings under each drive; in-use disables it, and members add a
  second step with a tick per member that becomes `storage_ack`. Findings
  render through `StorageFindings` (`FindingList`) everywhere: the card's
  storage indicator (`storageSummary`, which replaced mounted/unmounted) and
  its popover, the Drive Info Storage section, and the Run Task
  `StorageWarning` with `DriveChip storageMark`.
  Partition layout: `StorageNode` also keeps sysfs `size`/`start` (512-byte
  units) and `partition`, `StorageFacts.part_table_type` the disk's udev
  `ID_PART_TABLE_TYPE`; `analysis/storage_layout.py` builds `layout`
  ({size_bytes, table, entries: partition | free | whole_disk}, each partition
  with its worst finding's tier) into both `storage` views. Type names come
  from util-linux (`analysis/partition_types.py` reads `sfdisk --label gpt|dos
  -T` once per run; `_MISSING` names what it lacks); udev's MBR codes are
  unpadded ("0x5"), so compare them as numbers. `PartitionTable`
  (StorageFindings) shows it in the destructive confirm and Drive Info.

### DCSignals
Drivecheck-normalized health signals. Protocol-agnostic. Mapped from raw data by
telemetry probes. These are what the card grid, overview tiles, and trend queries use.
Named without a `dc_` prefix — the `DCSignals` namespace makes them unambiguous.

| Signal | ATA source | SCSI/SAS source |
|---|---|---|
| `power_on_hours` | attr 09 raw | `power_on_time.hours` |
| `temp` | attr BE or C2 raw | `temperature.current` |
| `reallocated` | attr 05 raw | `scsi_grown_defect_list` |
| `pending` | attr C5 raw | read uncorrected errors (closest equivalent) |
| `uncorrected` | attr C6 raw | `scsi_error_counter_log` uncorrected |
| `reported_uncorrect` | attr BB raw | (ATA only; None for SAS) |
| `crc_errors` | attr C7 raw | non-medium error count |
| `reallocated_events` | attr C4 raw | (ATA only; None for SAS) |
| `smart_passed` | ATA overall status | `smart_status.passed` |

Note: `pending` is an imperfect mapping for SAS — the UI surfaces this distinction.

### DriveSnapshot
Point-in-time capture of one collector poll. Persisted to SQLite; one row per poll per drive.
- `telemetry` — DriveTelemetry (contains DCSignals + last_polled_at)
- `health` — DriveHealth (health_pct, health_status, signal_flags, factors,
  floor), scored by the collector after the whole telemetry chain — probes
  never set it. See **Health score** below.
- `extras` — free-form dict for arbitrary probe output; raw JSON blobs live here.
  Also holds `extras["smart_attributes"]` and `extras["self_test_log"]`
  (`AttributeFact[]`, parsed by `probes/telemetry/smartctl_attributes.py` and
  `smartctl_self_test_log.py`) — facts only, no ok/warn/crit. Only key/label/value
  are required; optional `signal` / `metric` / `drive_report` are the inputs
  `analysis/smart_attributes.py` judges each row by when it is served.
  Persisted to drive_raw_snapshots together with the snapshot's `signals`.
  A full read also adds `extras["self_tests"]` (`observed_self_tests()`: the
  log's finished entries as plain codes + power-on hours), which the collector
  records into `drive_self_tests` (see **Observed self-tests**).
- `probe_log` — list of ProbeRecord (one per probe that ran)

**Store facts, not judgements:** the DB holds raw values and tool output only.
Flags, health score/status and attribute statuses are derived at the API layer
(`app._with_judgements`, `analysis.smart_attributes.judge_report`), so old records
are always shown against current thresholds. Rows stored by older versions with a
`status` are served as stored.

### Health score
`analysis/health/`. Answers "how likely is this drive to fail, with data
loss, soon" — not a sum of penalties. Built to be swappable later (one
scorer today, no settings UI yet):
- `model.py`: `HealthFacts` (signals, attribute rows, self-test log, read
  time `at`, `history` of earlier signal values — all stored facts), `Factor`,
  and the two interfaces: `FactorTest.evaluate(facts) → [Factor]` (+
  `signal_curves()` for thresholds, optional `history_needs()` → {signal:
  how far back}) and `Combiner`
  (`combine`, `status_for`, `flag`, `bands`). Statuses are the fixed
  `STATUSES` list the UI knows.
- `scorer.py`: `Scorer(tests, combiner)` adds the shared rules (Unrated
  without a verdict, or with a passing one and nothing else read — no error
  count, limit attribute or reported failure; a signal's flag from the factor that judged it) and
  derives `signal_thresholds` from the curves + the combiner's flag rule,
  and `history_needs` (the union of its tests').
  `DEFAULT_SCORER` / `active_scorer()` / `health_thresholds()` in `__init__`.
  Future: pick the scorer in settings, extra tests (per-model AFR), custom
  files discovered like custom probes.
- Tests (`factors/`): `signal_curves` (log-scale for sector/error counts;
  cycle counts against the drive's own rating and NVMe wear), `drive_verdict`
  (one factor for everything the drive says about itself: overall FAILED,
  attribute at its own threshold, NVMe critical warning = 10; attribute failed
  in the past = 75), `self_test` (a failure no later test covering as
  much has passed = 30; a short pass doesn't clear a failed long test),
  `counts_growing`
  (every rise in the 30 days up to the read; gone once 30 days pass without
  one: `reallocated` +1 → 60 … +10,000 → 10; `uncorrected`, `reported_uncorrect`
  and `pending` +1 → 50 … +10,000 → 6, `pending` only while some still are; all
  weight 0.35 and flag their signal — a signal judged
  by several factors takes the worst flag). Standing `uncorrected` and
  `reported_uncorrect` are judged like `reallocated` (same curve, 0.3): on SAS/NVMe it's a lifetime count of
  failed reads, often long since dealt with; recency carries the weight.
- Combiner `combiners/worst_first.py`: worst factor is the start; each other
  multiplies what's left by `1 − weight × (100 − standalone)/100` (weights:
  verdict/self-test/pending/growing 0.35, reallocated/uncorrected 0.3, wear 0.2,
  environment 0.1). Floors: wear (+environment) alone ≥ 80, environment alone
  ≥ 95; an answering drive ≥ 1. Bands: Healthy ≥95 · Aging ≥80 · Degraded ≥40
  · Failing ≥15 · Critical below. Flag warn once a factor costs anything, crit
  below 40. Wear and environment are never crit; `link_errors` isn't scored.
- `scripts/score_backblaze.py` measures the score against Backblaze's drives
  (which later failed): run it before and after changing a curve or weight.
- Tests must stay pure and fast: the history chart rescores every point.
  Each history point (and a job's before/after summary) is scored with its
  signals plus the latest full read's extras at or before it
  (`analysis/stored_facts.py`, cached by snapshot id + captured_at), and
  `signal_history` (drive_signals changes from a window before the read; the
  test ignores changes after `at`, so one fetch per drive serves a whole job
  list or chart — `many_signal_histories`, `_job_histories`). The chart adds
  `_RESCORE` points where a change leaves a test's window.
- API: `/api/drives` `health_factors` / `health_floor`; snapshot `health`
  carries `factors` / `floor`.
- UI: `HealthFactors` (Overview, card health popover, Report + its copied
  text) lists them worst first — start score, then each one's points. The
  score bar's (i) gives the status's meaning and a rough failure-rate range
  (`healthBands.ts`, sourced: Backblaze 2025 / 2016, Google FAST 2007; ranges,
  not a calibrated prediction).

### DriveVitals
Cheap, high-rate readings (temperature + disk IO activity) collected on the
`vitals` channel — a separate live-readings bucket on its own ~10s cadence,
independent from the persisted-per-poll `DriveSnapshot`. Also written
periodically to `drive_vitals`.
- `temp` — best-available temperature in °C, or `None`
- `temp_source` — `"hwmon"` | `"scsi_log"` | `"smartctl"` | `None`, indicating which probe
  supplied `temp`
- `io` — `DriveIOActivity`: `read_iops`, `write_iops`, `read_bytes_per_sec`,
  `write_bytes_per_sec`, `busy_pct` — all rates computed from
  `/sys/class/block/<dev>/stat` deltas; `None` for drives with no resolved
  `block_device`
- `extras` — extra hwmon `temp1_*` thresholds (e.g. `max`, `crit`), if hwmon is
  available
- `captured_at` — timestamp of the last vitals reading
- `io_raw` — collector-internal: this tick's raw `/sys/class/block/<dev>/stat`
  reading (epoch seconds + 17-field list), replaced by `sysfs_io.after_chain`
  with one taken after the chain's other probes; read by `sysfs_io` on the
  *next* tick via `state.vitals.io_raw` to compute `io`'s deltas. Not exposed
  via the API.

### DriveState
Live in-memory view. Mutated by the collector across discovery and each poll
cycle as traits and telemetry probes return updated data. Lives in the
collector registry; read by API endpoints.
- `context` — DriveContext (stable identity)
- `traits` — DriveTraits (may be enriched by probes)
- `attachment` — DriveAttachment
- `snapshot` — current DriveSnapshot (replaced each poll)
- `vitals` — current DriveVitals (replaced each vitals tick)

---

## Drive Identity & SQLite Records

### GUID Assignment
A GUID is assigned the first time a drive is detected by the collector — on first
scan, not on first operation. Implemented as `uuid.uuid5(NAMESPACE, serial or
device_name)` in `collector.py`: deterministic and stable across restarts without
needing a SQLite lookup at assignment time. The collector then calls
`db.upsert_drive_record()`, which inserts the Drive Record on first sighting
(setting `first_seen`) or refreshes identity fields on later sightings while
preserving `first_seen`.

A DriveState in the registry always has a GUID by construction — it's assigned
before the DriveContext is created.

`conflict_flag` exists in the schema for the "multiple drives share a serial"
case from the original design, but no code path sets it yet (always 0).

### Drive Record fields
- `guid` TEXT PRIMARY KEY
- `serial` TEXT
- `model` TEXT
- `capacity_bytes` INTEGER
- `drive_type` TEXT
- `first_seen` TEXT (ISO timestamp)
- `conflict_flag` INTEGER (boolean)

---

## Operation Architecture

Distinct from probes. Operations are user-initiated tasks performed on a drive.
They are configured by the user in the Run Task tab and executed as Jobs.

### OperationBase
Each operation is a class inheriting from `OperationBase` (in `drive_tools/base.py`).

Every operation defines:
- `name` — human-readable string
- `category` — one of: Test, Scan, Maintenance
- `tool` — which CLI tool it uses
- `supports(context: DriveContext) -> bool` — can this operation run on this drive?
- `run(context: DriveContext, params: dict) -> dict` — execute and return result
- `get_progress() -> dict` — `{ percent, message, status }` for long-running ops

Optional, for the Run Task form's time estimate (`operations/estimate.py`,
`POST /api/operations/estimate`, and per step in `/api/batches/preview`):

- `estimate(context, params, facts)` — how long a run should take, plus a basis
  sentence shown in the (i). `facts` = the drive's latest smartctl report plus
  its completed runs. Worked out on request and never stored.
- Surface operations (dd, badblocks, shred) only define `surface_bytes()` (what
  this run will move) and `bytes_moved()` (what a past run moved). The default
  `estimate()` divides by the drive's speed, taken from (1) this operation's last
  run, (2) any other run covering ≥10% of the drive (a Long self-test counts),
  (3) capacity ÷ the drive's stated Long-test time.
- Self-tests use their last run on the drive, then the drive's stated time.

### Operation Registry
All operations collected into a single registry at startup (list of classes, not
instances). When a drive is selected, `supports(context)` is called on every
registered operation; those that pass are returned grouped by category. The UI
renders available operations from this list.

### Multiple tool implementations
If more than one tool implements the same operation (e.g. smartctl and nvme-cli both
implement a health read), both appear as options. The UI prompts the user to choose,
with notes surfacing constraints.

### Categories
- **Test** — drive-internal self-tests (SMART Short, SMART Long (Extended), SMART Conveyance)
- **Scan** — host-side scans (badblocks read-only, badblocks destructive)
- **Maintenance** — secure erase, etc. (v1 stretch)

---

## Job Lifecycle

```
Created → Running → Completed
                 ↘ Failed
                 ↘ Cancelled
```

- Jobs identified by UUID
- Active job state lives in memory (JobRegistry)
- On completion, result written to SQLite and report files generated
- Server restart mid-job loses the job — acceptable, user re-runs

### JobRegistry responsibilities
- Track status, progress, message, timestamps for active jobs
- Expose `is_cancelled(job_id)` for operation polling loops
- Progress read by frontend via REST endpoint on each poll cycle

---

## Storage: Time-Series Data

### Two-layer approach

**Layer 1 — dc_signals table (narrow, queryable)**
One row per signal value **change** — a value holds from its `captured_at` until the
drive's next row for that signal. Enables "what changed over X period" and trend queries.
Only the normalized DCSignals fields. Protocol differences are already resolved here.

```sql
CREATE TABLE drive_signals (
    id          INTEGER PRIMARY KEY,
    drive_guid  TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    signal      TEXT NOT NULL,   -- e.g. "reallocated", "temp"
    value       REAL
);
CREATE INDEX idx_drive_signals_values ON drive_signals (drive_guid, signal, captured_at, value);  -- covering
```

Implemented in `backend/db.py`; `db.record_signals()` runs every poll but writes only
values that differ from the drive's latest stored one (in practice mostly
`power_on_hours`, once an hour). The value at time T is the latest row at or before T.
Databases from before this change are compacted once in `db._migrate`
(`PRAGMA user_version` 1). Pruning keeps each drive's newest row per signal from
before the cutoff, since it still holds the current value. Whether a drive was
being observed at all is in `drive_heartbeats` / the vitals rollups, not here.

**Layer 2 — raw snapshots (periodic JSON blobs)**
Full smartctl JSON output stored periodically. Enables "what were all attributes at
time T." Answers the raw SMART dump view in the UI.

```sql
CREATE TABLE drive_raw_snapshots (
    id          INTEGER PRIMARY KEY,
    drive_guid  TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    probe       TEXT NOT NULL,   -- which probe produced this
    raw_json    TEXT NOT NULL
);
CREATE INDEX idx_drive_raw_snapshots_lookup ON drive_raw_snapshots (drive_guid, captured_at);
```

Implemented in `backend/db.py`; written via `db.record_raw_snapshot()` from
`snapshot.extras` (currently `{"smartctl": <full -a -j output>}`), on each drive's
`snapshot` channel's full read (default 21600s/6h) rather than every attribute read — this keeps
table growth bounded. `/api/drives/<guid>/raw/latest` (and `SmartAttributesPanel`)
can therefore lag the live signals by up to one `snapshot` interval. Splitting
`smart_attributes` persistence onto the `telemetry` cadence is a possible future
follow-up if that staleness proves annoying.

**Heartbeats** — one row per drive per collector cycle. Records presence, temperature,
and a reference to the current raw snapshot. Poll anchor for "was this drive visible
at time T" queries.

```sql
CREATE TABLE drive_heartbeats (
    id              INTEGER PRIMARY KEY,
    drive_guid      TEXT NOT NULL,
    captured_at     TEXT NOT NULL,
    temp_c          INTEGER,
    raw_snapshot_id INTEGER
);
CREATE INDEX idx_drive_heartbeats_lookup ON drive_heartbeats (drive_guid, captured_at);
```

Implemented in `backend/db.py`; written via `db.record_heartbeat()` on each drive's
`telemetry` channel. `raw_snapshot_id` is `NULL` for all new rows — heartbeats and
raw snapshots are written on independent channels/cadences now, so there's no
same-cycle snapshot to reference. The column stays in the schema (nullable) for
older rows; "what was the raw data near time T" queries should look up
`drive_raw_snapshots` by `captured_at` proximity instead.

**Vitals rollup** — `drive_vitals_rollup`, one row per drive per minute
(`captured_at` = the minute's start): temp min/avg/max and average IO rates over
the minute's non-null samples, with `temp_n` / `io_n` sample counts so coarser
buckets can be weighted. History charts read this, never raw `drive_vitals`.
`drive_vitals_rollup_30m` holds the same in 30-minute buckets for long ranges
(7d and up), re-rolled from the minute table after each minute rollup — the
current half-hour is replaced on every roll.
About once a minute (`_ROLLUP_INTERVAL`) the collector rolls every finished
minute (60s grace, `_ROLLUP_GRACE`) up from raw rows via `db.rollup_vitals()`;
the first pass after start-up re-rolls the newest rolled-up minute, and on a
database with no rollup yet backfills from all raw rows still kept. Rebuildable
from raw rows while they last — a cache of facts, not judgements.

**Observed self-tests** — `drive_self_tests`, every finished entry seen in a
drive's own self-test log, whoever started the test (DriveCheck, smartd, a
vendor tool, a previous owner). ATA's standard log holds 21 entries of every
type, so short/conveyance tests can push a long one out within weeks;
this keeps it. Key: drive + protocol + type code + power-on hours + result
code (two identical tests in the same hour collapse into one); a later read
of the same entry only moves `last_seen_at`. Running tests and entries without
power-on hours are skipped. `power_on_hours` is stored as logged (ATA: 16-bit,
wraps at 65,536). Written by `db.record_self_tests()` from each full read
(`_save_snapshot`); never pruned. `scripts/backfill_self_tests.py` replays the
kept raw snapshots into it (safe to rerun).
Served by `analysis/self_tests.py` (`build_self_tests`): `kind` (short /
conveyance / long / selective from protocol + type code; ATA 129-132 are
the captive forms, SCSI 5/6 foreground), `hours` (ATA wrap undone against
current POH), `age_hours` (current POH − hours; None if the entry is above
the current POH — counter reset, `hours_reset`), `in_drive_log` (listed by
the newest read that listed any entries — not the latest full read: a SAS
drive reporting itself failing, smartctl exit bit 3, gets reads with no
self-test log at all), and `latest` per kind (short / conveyance / long;
aborted/interrupted skipped, a failed one counts) with `recent` against
`self_tests.recent_hours.{short,long}` (config, default 168 / 1000,
Settings › Self-tests; conveyance has none). Not part of the health score —
coverage only. `log_seen_at` / `log_missing`: the newest read that listed any
entries, and whether the latest full read came after it (the drive listed
tests before and now lists none — it stopped returning its log; seen on a
failing NETAPP SAS drive, `scsiPrintSelfTest: Failed [scsi response fails
sanity test]`). API: `/api/drives` `self_test_coverage` (`latest`,
`hours_reset`, `log_seen_at`, `log_missing`); `/smart/detail` `self_tests`
(full view). The self-test operation's "could not confirm" failure says when
the log listed no tests at all, old or new, rather than just no new entry.
NVMe self-test logs aren't parsed yet (no real output to test against).

### Notifications
`backend/notifications/`. No third-party services needed: channels are
standard-library only (log, script, email via sendmail or SMTP, webhook with
ntfy / Gotify presets).
- `model.py`: `Event` (kind, `Severity`, title, body, drive, `key`, facts,
  `resolves`) → stored as a `Notification`. Severities, syslog-ordered:
  info (cleared, drive appeared) < notice (task / batch finished) < warning
  < critical. New channels default to warning and above.
- `state.observe(key, value)`: sources report a watched condition's value
  on every read; `notify_state` keeps the last one, so a change is reported
  once, also across restarts. A key's first value is a silent baseline
  (new drive, first start with notifications) — never an event.
- `Dispatcher.emit(event)` stores the row in `notifications` (the log the
  UI shows, kept whatever channels do) plus a `pending`
  `notification_deliveries` row per channel whose filter (`Channel.accepts`:
  minimum severity + optional kinds) takes it, and returns at once. One
  worker thread (`notify-dispatch`) sends; a failure retries after 30 s /
  2 min / 10 min, then `failed` with its last error. Pending deliveries
  resume after a restart. `app.notifier`, started after `db.init()`.
- A later event with the same `key` closes earlier rows (`resolved_at`), so
  a key's newest row is its condition; `open` = keyed, not `resolves`, not
  closed. Keyless events are one-offs, never open.
- Event sources, `sources.py`: hooks the collector (`drive_read` after every
  SMART read, `self_tests_recorded` after a full read, `vitals_read`,
  `drive_registered`, `drives_present` after each successful scan) and the
  job registry (`job_finished` for standalone tasks, `batch_finished` once
  per batch when its last step ends, `_notify_finished`) call. No-ops until
  `install()` (app startup, before `collector.start()`); never raise. Kinds
  (`KINDS`, for channel filters): health (band moves — two reads in a row,
  except a first drop to Failing/Critical; Aging notice, Degraded warning,
  Failing/Critical critical, better = info; SMART verdict FAILED critical),
  sectors (reallocated / pending / uncorrectable rising = warning; pending or
  uncorrectable rising again within 7 days = critical; pending back to 0
  resolves; other drops are resets, silent), self_test (a failed entry new in
  the drive's log; skipped while a DriveCheck Test task runs on the drive —
  `JobRegistry.executing_job`, which spans the before/after snapshots),
  temperature (3 vitals reads in a row at/over the limit; clears 3 reads at
  5 °C under; `notifications.temp_limit` 60 plus per-type `temp_limit_hdd`
  (HDD + SAS) 55 / `_ssd` 70 / `_nvme` 75), task (completed notice,
  failed/interrupted warning, cancelled silent), batch (one message; a
  cancelled batch is silent), drive (new drive notice, gone / back notice,
  gone while a task ran critical; `present:` keys, so drives removed while
  DriveCheck was down are noticed at the first scan), system ("DriveCheck
  started", info, with `JobRegistry.recover()`'s counts). Titles start with
  the drive's label, else model + serial tail; bodies end with a "Drive:"
  line; facts carry the drive's identity.
- Channels, `channels/`: settings in `<data dir>/notification_channels.json`
  (`store.py`; 0600, since it holds secrets; cfg can't hold lists of dicts).
  Each: id, type, name, enabled, min_severity (default warning), kinds (null
  = every kind), plus its type's fields (`store.TYPES`). Secrets
  (`smtp_password`, `token`) are never served: `{"set": bool}` in their
  place; on PATCH a secret left out / null / echoed keeps its value, ""
  clears it. Types: `log` (syslog, facility daemon, tag drivecheck, matching
  priority), `script` (runs `notifications.script_command`, no shell, JSON on
  stdin + `DRIVECHECK_*` env, 30 s, non-zero exit = failed with stderr's
  tail), `email` (mode `sendmail` pipes to `notifications.sendmail_command`,
  default `/usr/sbin/sendmail -t -oi`; mode `smtp` via smtplib, starttls / tls
  / none, optional login), `webhook` (preset `json` = the API's notification
  dict + text + link, Bearer token; `ntfy` = JSON publish to the server root
  with the topic from the url, priority 1–5 + tags + click; `gotify` =
  `<url>/message`, X-Gotify-Key, priority 2/4/6/8). **Both commands are
  `file_only` cfg** — the backend runs as root, so nothing the UI can set
  may choose what it runs. `format.py`: subject `[DriveCheck] SEVERITY:
  title`, body + "When: … UTC" + link (`notifications.public_url`).
  `channels.active()` feeds the Dispatcher; `send_test()` sends
  `format.sample()` (not stored, not retried, ignores filters).
- Channel API: `GET /api/notifications/channels` (channels + each one's
  `last_delivery`, `types`, `kinds`, `severities`, `script_command`,
  `sendmail_command`), `POST` (create, 201), `PATCH /<id>`, `DELETE /<id>`,
  `POST /<id>/test` → `{"ok", "error"}`.
- UI. App polls `GET /api/notifications/alerts` every 10 s (`unacked` per
  severity + `drives`: per guid, open warning/critical conditions and unread
  warning/critical keyless one-offs — a keyed alert whose condition cleared
  drops off) into `NotificationsContext` (`notificationsContext.ts`: `alerts`,
  `refresh`, `ack(ids?)`). **Header bell** (`NotificationBell`, in
  `GridControls`): count of unread warnings + criticals (red if any critical,
  else amber), a grey dot when only info/notice are unread; panel = the log
  (All | Warnings, 50 a page + Show older, refreshed every 10 s while open),
  rows from `NotificationRow` (severity icon, unread dot, "current" /
  "superseded" tags, click expands body + deliveries and marks it read),
  "Mark all read". **Drive card alert icon** (`.dc-alert`, before the health
  badge — user's idea, 2026-11-29): octagon red for critical, triangle amber
  for warning, dimmed once every alert is read (condition still current);
  popover "alerts" lists them (title without the drive prefix) + Mark read.
  **Settings › Notifications** (`NotificationsTab`, kept mounted like Config;
  unsaved channel edits count toward the close prompt): channel rows (last
  delivery dot, type/severity chips, on/off switch — reversible, no confirm —
  Send test with inline result, edit, delete via `useConfirm`), type chooser,
  form reusing `.cfg-prop-row` (secrets: "Saved — type to replace" + Remove).
  Temperature limits / address stay in Config › Notifications. Readers check
  the reply's shape before using it.
- Quieter delivery (Dispatcher, per channel; settings live, Config ›
  Notifications): **repeats** — a keyed, non-resolving event already sent to
  the channel for the same key at the same or higher severity within
  `notifications.repeat_hours` (6) is logged with a `skipped` delivery
  (error says why; skipped rows don't count as a channel's last delivery);
  worse or cleared always goes out. **Grouping** — a new delivery waits
  `GATHER_SECONDS` (5) for company; after a send, more within
  `notifications.group_seconds` (60, 0 = off) wait for the window's end; two
  or more go out as one `format.group` message (title "N notifications (1
  critical, 2 warnings)", a line per item worst first, `facts.notifications`
  holds them all, kind "group"); a failed group retries together.
  **Critical reminders** — `notifications.critical_reminder_hours` (0 = off):
  the dispatcher's periodic job (`sources.send_reminders`, every 10 min)
  re-emits each open critical as a keyless critical "<drive>: still <what>"
  (`facts.reminder_of`), last reminder per id in `notify_state`
  `reminder:<id>`.
- Pruned with the history window, except a key's open row.
- API: `GET /api/notifications` (`limit`, `before` id, `guid`,
  `min_severity`; returns `notifications` + `unacked` per severity),
  `POST /api/notifications/ack` (`{"ids": [...]}`, or none for all).

### History retention
Configurable window (`collector.keep_history_days`, default 90). Once per day
(`_PRUNE_INTERVAL` in `collector.py`), the collector deletes rows older than the
cutoff from `drive_signals`, `drive_heartbeats`, `drive_vitals_rollup`,
`drive_vitals_rollup_30m` and `drive_raw_snapshots` via `db.prune_history()`. Raw 10s `drive_vitals` rows have
their own, shorter window (`collector.keep_raw_vitals_days`, default 2 — never
longer than `keep_history_days`); they only back the live view and the rollup. `drive_records` is never pruned —
it's one row per drive, not a time series. Neither is `drive_self_tests` (a few rows a drive).

The last prune time is persisted to the single-row `collector_state` table
(`db.get_last_pruned_at()` / `db.set_last_pruned_at()`), so the schedule survives
restarts — a service that restarts more often than `_PRUNE_INTERVAL` still prunes
roughly once a day rather than never. On a fresh database (no prior prune recorded),
the first prune is deferred a full interval rather than running on cold start.

### Querying patterns

"What changed over 30 days" (rows are changes, plus the value carried in from before):
```sql
SELECT captured_at, signal, value
FROM drive_signals
WHERE drive_guid = ? AND captured_at > ?
ORDER BY captured_at
```

**Chart history route** — `GET /api/drives/history?guids=a,b&range=1h|24h|7d|30d|90d`
(`analysis/drive_history.py`). Per drive: `vitals` as columnar arrays (`t`,
`temp_avg/min/max`, `read_bps`, `write_bps`, `busy_pct`) in ~300 aligned buckets
(1h: 60 one-minute buckets; 7d and up read `drive_vitals_rollup_30m`) — buckets
with no rollup rows are omitted, i.e. not observed; `signals` as step series of
change points (value carried in from before the range placed at `start`; `temp`
and `power_on_hours` not sent); `health` as a step series scored when served —
at each counter change, and per bucket for `temp` / `power_on_hours` (their worst
value in the bucket, `db.get_signal_buckets`), since reading every change of
those costs far more than a bucket-accurate health line is worth. Each health
point carries the `factors` and `floor` that made it (the change log reads
them). `first_readings`: per signal, when the drive first reported it
(`db.get_first_readings`, in or before the range — pruning keeps the value
current at the cutoff, so a first row is a true first reading). Plus `jobs` overlapping the range (running ones have no `finished_at`)
and `thresholds` (`analysis.health.SIGNAL_THRESHOLDS`, `HEALTH_BANDS`) so charts
draw the same lines the score uses. Vitals lag live by up to ~2 minutes (rollup
grace).

**Charts** (`frontend/src/charts/`) — hand-rolled SVG, no chart library. Every
history view (the Health > Trends sub-tab, and later drive-card popovers) is a
small component over these:
- `TimeSeriesChart` — generic: line/step series (step holds to the chart end),
  area wash, `log1p` y scale, threshold lines, status bands, shaded spans (jobs),
  crosshair + tooltip reading every
  series at the hovered time, arrow-key stepping. `snapMs` snaps the crosshair
  to bucket starts; it stops at the newest line point (the rollup lag).
- `ChartHoverSync` — optional: charts inside share one crosshair; the tooltip
  shows only in the chart under the pointer. A lone chart keeps hover local.
- `useDriveHistory(guids, range)` — fetches the route, parses every time to ms
  once, refetches about once a bucket (1–5 min); while a new range or drive set
  loads it keeps the previous data with `stale: true`, so charts dim, not blank.
- `drivePalette` — twelve series colors `--s1…--s12` (index.css), kept clear
  of the app's reserved colors (cyan, amber, salmon, status green, selection
  purple) by hue family and ΔE ≥ 14; neighbors in the order separable under
  color-vision deficiency, all ≥ 3:1 on `--chart`. Assigned by each drive's
  place among *all* drives ordered by `first_seen` (`driveColorOrder`), so a
  drive's color doesn't change with selection, hiding, grid sort or restarts.
  No dashes; a 13th drive repeats s1 (chips name every line). Never reorder;
  change a hue and re-check.
- `scales.ts` (nice ticks, log1p ticks, local-time x ticks), `chartGeometry.ts`
  (path data, value-at-time).
- Drive charts — `TemperatureChart`, `ThroughputChart`, `HealthScoreChart`
  (step lines over status bands; band names in the subtitle via
  `HealthBandsKey`, never inside the plot), `CounterChart` (one error counter,
  step lines, log1p, threshold lines; drawn as small multiples): each takes
  `(data, drives: ChartDrive[], showJobs, highlight)` and draws nothing else, so
  a card popover can reuse it as is. `highlight` (a guid) dims the other lines
  — the Trends legend sets it while a chip is hovered or focused.
  `ChartDriveChip` is how charts name a drive in dense places (thin chip, line
  key, serial tail). Trends hides a counter no shown drive reports and
  footnotes drives without it (drives with no signals at all are noted once,
  under health). A counter at 0 or unchanged throughout still gets its full
  chart — a collapsed card reads as "no data", a flat line as "nothing happened".
- Counter views — each counter card switches **Total** (default: `CounterChart`)
  | **Events** | **Rate** (`CounterViewControls`); the last two are
  `CounterLanesChart`: one lane per drive, headed by its chip and a status line,
  on the shared gutter and crosshair. Events: ▲/▽ per change, sized by the jump,
  fading with age, near ones merged, tint since the last change. Rate: net
  change per `RATE_BUCKET` as √-scaled bars over a band (25–75 % of the
  comparison buckets) and dashed mean. "Show total" draws the running total
  faintly behind either. The recent window and what it's compared with are
  one Trends filter-row setting (`counterWindows`; Auto follows the range);
  popovers use Auto vs rest of range. Status lines, buckets and ratios
  (`counterTrends.ts`, ≥ 1.5× faster, ≤ 0.67× slower, ≥ 3 comparison buckets)
  are derived when drawn. Buckets are half-open: a change on an edge belongs
  to the bucket it starts. The view is remembered per counter for the session,
  separately for Trends and for card popovers (`useCounterView`).
- First readings — a value read for the first time (a new drive, or a signal
  a newer probe added) is not a change: `TimeSeriesChart` `markers` draw a
  hollow cyan diamond on the line, named in the tooltip
  (`firstReadingMarkers` for a signal, `healthMarkers` for score changes a
  first reading caused); counter callouts say "First read …" instead of "No
  change"; Events never count it (it's a series' first point).
- `HealthChangeLog`, under the health chart: each score change in the range
  (`healthChanges`: what moved it — a new worst factor, else the factor whose
  points moved most), newest first, 5 then "Show all" (3 in the card's
  health popover); an entry opens the factors as of then, plus signals first
  read then that aren't scored. Also the chart's data as text.
- Hover readings: a step series reads as it stands at the hovered bucket's
  end (a change inside the bucket shows, where its marker sits); lines read
  their bucket's point. The chart's whole block (plot plus readings shown
  under a narrow chart) is the hover area.
- `ChartCard` is the dashboard frame (title, subtitle, optional `controls` and
  callout on the right, dims when `stale`). `historySeries.ts` holds the glue:
  `chartDrive` (name + serial tail), job spans and the tooltip's job line,
  callout helpers.
- Left margin is sized to each chart's y tick labels; under a `ChartHoverSync`
  every chart takes the group's widest (`useLeftGutter`), so stacked plots and
  crosshairs line up. Tooltip rows are drive chip (`thin`) then value, on one
  grid; under 520px chart width the readings sit below the chart instead of
  floating, and a touch reading stays until focus moves. Jobs are neutral (no drive color — overlapping
  jobs of different drives would show whichever drew last): a light shade over
  the plot plus a thin grey rail just above it, not on its top edge, where a job
  spanning the range would look like data. The tooltip names job and drive.

"Value of a signal at time T":
```sql
SELECT value FROM drive_signals
WHERE drive_guid = ? AND signal = ? AND captured_at <= ?
ORDER BY captured_at DESC LIMIT 1
```

"All attributes at time T":
```sql
SELECT raw_json FROM drive_raw_snapshots
WHERE drive_guid = ? AND captured_at <= ?
ORDER BY captured_at DESC LIMIT 1
```

"Temperature over 12 hours":
```sql
SELECT captured_at, temp_c FROM drive_heartbeats
WHERE drive_guid = ? AND captured_at > ?
ORDER BY captured_at
```

---

## Key Design Decisions & Rationale

| Decision | Rationale |
|---|---|
| Flask over FastAPI | Simpler, more stable, less magic. |
| Threads over asyncio | Jobs are subprocesses, not network I/O. Threading is the natural fit. GIL releases on subprocess I/O. |
| ThreadPoolExecutor for channel polling | Per-drive tasks mean a hanging drive can't block others. Timeout is per-drive (`collector.probe_timeout`), not per-cycle. |
| Polling over SSE | Survives page refreshes and multi-hour jobs without session tracking. Adaptive interval is target design (see Live updates, Project Status). |
| SQLite from the start | Persistent storage needed to survive reconnects and restarts. Handles 20+ drives with time-series data at homelab scale. |
| SQLite WAL mode | Collector writes concurrently with API request readers. Required; set once at init. |
| No ORM | Raw sqlite3. No dependency, no learning cost, no magic at this scale. |
| Probe system for collection | User-configurable data collection without modifying core. Supports any tool (smartctl, lsblk, nvme-cli, vendor tools). Chain ordering gives clear authority. |
| Traits / Telemetry probe split | Traits are stable; polling them every cycle wastes I/O. Traits probes run on discovery + reduced interval. Telemetry probes run every cycle. Keeps probe signatures clean — telemetry probes never touch DriveTraits. |
| Operations separate from probes | Probes are passive collection. Operations are active user-initiated tasks. Different lifecycles, different ownership. |
| DriveContext as universal context | Single object passed to probes, operations, and jobs. Everyone gets the same view of what a drive is and where it is. |
| DCSignals as normalized layer | Protocol differences (ATA vs SAS) resolved once in the telemetry probe. Everything above the probe layer is protocol-agnostic. |
| Two-layer time-series storage | Narrow signals table for trend queries; JSON blob for full raw history. Neither alone is sufficient. |
| GUID assigned on first detection | Drive identity established as soon as the collector sees the drive, not deferred to first operation. Simpler lifecycle. |
| Serial as lookup key | Used for deduplication, not identity. Returns a list to handle rare duplicates. |
| extras dict on DriveSnapshot | Escape hatch for probe output that has no first-class field. Raw JSON, vendor data, lsblk output. Never discarded. |
| DriveSnapshot split from DriveState | DriveSnapshot is the persisted poll record; DriveState is the live registry entry. Enables historical trend queries without conflating mutable live state with immutable history. |
| Minimal dependencies | "Works in 10 years" is an explicit goal. Every dependency is a future maintenance burden. |
| JSON output from smartctl (-j) | More stable than text parsing. Schema-versioned. Defensive .get() calls handle missing keys gracefully. json_format_version checked at startup. |
| History retention configurable | Monitoring is supported but not the lead. User controls how much history to keep. |

---

## Explicitly Deferred (Do Not Add in v1)

- Historical trend chart UI (storage schema supports it; charts deferred)
- Celery / Redis job queue
- Multi-user auth / roles
- NVMe-specific tool support (architecture accommodates it via probe system)
- RAID support
- Cross-platform (Windows/Mac) backend
- Community report upload
- Hub-and-spoke multi-node mode
- SMART retention policy UI
- Downsampling for long-range chart queries
- External probe directory (user probes live in project `drive_collector/probes/` for now)
- Controller-aware or thermal job scheduling
- Bay locate LEDs / slot detection behind RAID controllers (SES enclosures
  on a plain HBA are done: see Locate & bays; RAID needs root: a
  fixed-action sudo helper is designed — see Locate & bays)

---

## Config File

Location: `config.yaml` at project root. Each setting is declared with
`cfg.register()` in the module that owns it (e.g. `collector.py` registers
`collector.*`, `db.py` registers `data.dir`) and read back via `cfg.get()`;
`backend/cfg.py` overlays `config.yaml` onto the registered defaults. Scalar
types (`int`/`float`/`str`/`bool`/`enum`) and lists of strings are
supported; see `GET`/`PATCH /api/config` in `app.py` for the settings UI's
view of the registry.
(`docs/backend/designs/config.yaml.example` is an early draft and has drifted
from the fields below — `config.yaml` is the source of truth.)

Current fields:
```yaml
auth:
  username: admin
  password_hash: ""    # bcrypt hash — not yet enforced, see Auth in Project Status

collector:
  scan_interval: 300      # seconds — drive discovery (scan + reconciliation)
  keep_history_days: 90   # days — retention window for drive_signals, drive_heartbeats,
                           # drive_vitals, drive_raw_snapshots (pruned daily)
  max_workers: 4          # thread pool size for per-drive channel polling
  probe_timeout: 30       # seconds — subprocess timeout for smartctl calls
  poll_intervals:
    telemetry: 1800    # seconds — attribute read (-A -H), only while the drive is busy
    snapshot: 21600    # seconds — full read (-a), saved as a raw snapshot, even when idle
    vitals: 10         # seconds — cheap temp + disk IO activity, phase-staggered per drive
    traits: 86400      # seconds — re-run traits probes for already-known drives
  scan_probes:
    - drive_collector.probes.scan.smartctl_scan
  traits_probes:
    - drive_collector.probes.traits.smartctl_traits
  telemetry_probes:
    - drive_collector.probes.telemetry.smartctl_telemetry
  vitals_probes:
    - drive_collector.probes.vitals.sysfs_io
    - drive_collector.probes.vitals.hwmon_temp
    - drive_collector.probes.vitals.scsi_temp
    - drive_collector.probes.vitals.smartctl_vitals
    - drive_collector.probes.vitals.mount_status

data:
  dir: ./data

server:
  host: 127.0.0.1
  port: 4343
  debug: false
```

Target fields, not yet present (see corresponding sections):
- `secret_key` — Flask session secret (Auth)
- `jobs.max_parallel` (Queue & Scheduler)

---

## Future Architecture: Hub-and-Spoke

Post-v1. Each machine runs a drivecheck backend (a "spoke"). One instance is the hub,
serving the UI and proxying/aggregating spoke responses. GUIDs namespaced by node ID.

**Constraints to respect now (do not implement):**
- No hardcoded localhost assumptions
- API responses node-agnostic — hub adds node context at aggregation layer

---

## Project Status

### Done
[x] Stack and architecture decided
[x] Dev environment set up (Debian 13 VM)
[x] Project directory scaffolded at ~/projects/drivecheck
[x] Storage schema designed
[x] Data models designed (models.py written)
[x] Probe system architecture decided
[x] drive_tools/smartctl.py (raw subprocess wrapper)
[x] drive_collector/probes/scan/smartctl_scan.py
[x] drive_collector/probes/traits/smartctl_traits.py
[x] drive_collector/probes/telemetry/smartctl_telemetry.py
[x] drive_collector/collector.py (sequential polling — see gaps below)
[x] db.py (SQLite schema + access)
[x] app.py routes (drives, settings, refresh, collector status)
[x] User settings persistence (settings.py, data/settings.json)
[x] Frontend skeleton (Vite/React, drive card grid, workspace panel shell)
[x] Telemetry probe chain + extras/probe_log enrichment (raw JSON capture)
[x] drive_raw_snapshots persistence
[x] Per-channel, phase-staggered collector scheduler (telemetry/snapshot channels,
    tick-based loop, debounced forced refresh — see Collector / Polling intervals)
[x] High-rate `vitals` channel (10s default): drive_collector/probes/vitals/ package
    (block_device, sysfs_io, hwmon_temp, smartctl_vitals), DriveState.vitals,
    drive_vitals table + record_vitals(), exposed via /api/drives "vitals" block.
    hwmon/drivetemp is built and wired but intentionally inert on native SAS
    drives (upstream driver only supports SATA-behind-SAT and NVMe — see
    Documentation/hwmon/drivetemp.rst); kept as defensive future-proofing for
    SATA/NVMe drives. smartctl -A is the active temp source on SAS today.
[x] Frontend display of vitals data (temp/IO activity) — DriveCard renders
    live temp (with source tooltip) and read/write throughput from
    `drive.vitals` (see DriveCard.tsx).

### Remaining — Collector / Probes
[x] ThreadPoolExecutor + per-drive timeout (`collector.max_workers`,
    `collector.probe_timeout` — due channels run on a thread pool;
    `drive_tools.timeout.ProbeTimeout` sets an ambient per-thread timeout that
    `drive_tools/smartctl.py` and `drive_collector/probes/vitals/block_device.py` apply to
    their subprocess calls)
[x] threading.Event for clean collector shutdown (`stop()`, `atexit`-registered
    in `app.py`)
[x] `GET /api/drives` blocks until the first scan completes
    (`collector.wait_for_scan()`, a `threading.Event` set after `_run_scan()`)
    — Flask itself starts serving immediately; only the first `/api/drives`
    request pays the wait
[x] Probe config loading by dotted path (`collector._load_probes`, configured
    via `collector.scan_probes` / `traits_probes` / `telemetry_probes` /
    `vitals_probes` in config.yaml)
[x] History retention / pruning (`collector.keep_history_days`, default 90,
    checked daily via `db.prune_history()`) — drive_vitals grows fastest
    (~8,600 rows/day/drive at the 10s default)
[x] Traits probe refresh on a reduced interval for already-known drives
    (`"traits"` channel, `poll_intervals.traits`, default 24h)
[x] Grid-level drive commands (`GridControls.tsx`, rendered in the title bar
    via `.grid-controls`, right-aligned and collapsing to icon-only below
    640px): Select all / Unselect all / Probe selected (or all, if none
    selected) / Scan for drives. Probe → `POST /api/drives/refresh` (optional
    `{"guids": [...]}`); Scan → `POST /api/drives/scan`. No per-card refresh
    button or "last polled" display on the card — the SMART read's age is in
    the card's self-test popover (see Reading ages).

### Remaining — Operations / Jobs
[ ] drive_tools/base.py (OperationBase)
[ ] drive_tools/badblocks.py
[ ] job_registry.py
[ ] Operations / Jobs system end-to-end
[ ] Report generation (JSON + HTML)

### Remaining — Frontend
[x] Health tab: SMART attributes sub-page (SmartAttributesPanel.tsx)
[ ] Health tab: Overview / Report sub-pages (currently stubs)
[ ] History / Queue / Run Task tab implementations (currently stubs)
[ ] Adaptive poll interval (2s active / 10s idle) — currently flat 30s; depends on Jobs system
[ ] Bays/slots/enclosures: design a proper UI for them, replacing the banner
    above the grid (`LitBays`) (user, 2026-12-10: the banner is a stopgap)
[x] Phantom cards for recently removed drives (see Locate & bays)

### Remaining — Auth
[ ] Login route + session cookie enforcement

---

## UI & Workflow

### Primary Use Case

Validating a batch of used drives before adding them to a storage pool — typically
4–15 drives in hot-swap bays simultaneously. The user identifies each drive, fires
off tests, monitors progress, and produces a per-drive report.

Task-first. History and monitoring are available but not the lead.

---

### Layout

**Drive card grid** — top, full width. Always visible. Identification and selection layer.

**Workspace panel** — bottom, full width. Context-sensitive. Responds to card selection.

Works in both landscape and portrait without special-casing.

### Reading ages

Every displayed drive value shows how old it is, via `AsOf` (relative age,
exact time on hover, re-renders every 30s through `useNow`; amber
`.asof-stale` once overdue). One age per group of values from the same
source; a per-value age only where sources mix. Three sources, all on
`/api/drives`: `vitals.captured_at` (live temp, I/O, mount: shown only once
overdue), `last_polled_at` (latest SMART read of either kind: health,
signals) and `last_full_read_at` (attributes table, self-test log). Overdue
thresholds come from `stale_after_s` (app `_stale_after`: vitals
max(60s, 3× vitals interval); SMART 2× the full-read interval). The age is
"last read", not "last changed". Exception: the drive card shows the SMART
read's age only in its self-test popover, not on the card.

---

### Drive Cards

Primary identification mechanism. Must provide enough information to confidently
identify a drive before targeting it with a destructive task.

**Each card displays (top to bottom):**
1. Header — selection ring · model · health badge · serial (monospace)
2. Identity row — drive type · capacity · bus · speed
3. Status row — temperature · `/dev/sdX` · mount status
4. Task zone — active task · progress bar · counters · ETA · queued count
5. Footer — key dc_signals (POH, reallocated, errors) · self-test lights ("Self-tests") · live IO (read/write MB/s)

**Self-test lights** (`SelfTestLights.tsx`, footer "Self-tests"): two status LEDs,
S = Short, L = Long (Extended), from `self_test_coverage.latest` — red when that
kind's latest finished test failed, green when it passed within its "recent"
window (Settings › Self-tests, power-on hours), dim when older or of unknown
age, an empty ring when never run, an amber ring when `log_missing` (a newer
test may have run unseen; a known failure stays red). No running state: a running DriveCheck
test is on the task zone, and it would hide the last result. Hover/tap opens
`SelfTestPopover`: an amber "hasn't returned its self-test log since …" line
when `log_missing`, Short / Conveyance / Long (Extended) rows (result, power-on hours
ago, "no longer in the drive's log"), then the SMART read's age — the card's
only one (user, 2026-11-18: no SMART age on the card itself).

**Card states:** Healthy · Aging · Degraded · Failing · Critical · Unrated/NEW · Idle · Active · Selected

**Health colours** (accent bar · badge · chip dot · score bar · chart band):
Healthy green · Aging yellow-green (`--ag` #c2e04a, tint `--agb`) · Degraded amber ·
Failing red · Critical muted crimson (`--cr` #cc4f63; solid pill with black text and
a black ring, accent bar crimson/black stripes, chart band dark) · Unrated grey.

**NEW badge:** Drive has no existing Drive Record in SQLite — first time seen by this
drivecheck instance. Not necessarily a new drive physically.

**Selection model:** Purple ring + dot on selection. Multiple cards selectable.
Selection is input to workspace panel. Does not clear between tab switches.

---

### Visual Design System

Dark theme throughout. Full palette in `drivecheck_card_reference.html`.

Key values:
- Page bg: `#191b20` · Card top: `#30323a` · Card bottom: `#272930` · Inset: `#1e2028`
- Borders: `#3e4050` / `#575b70`
- Text: `#f0f0f2` / `#c8ccd6` / `#a0a8b4` / `#888fa0`
- Healthy: `#14c050` / `#28ee84` · Degraded: `#ff9d2e` · Failing: `#ff7070`
- Task accent: `#18c4ee` / `#00eeff` · Selection: `#a855f7`
- IO read: `#48ccff` · IO write: `#b878ff`

Health color in left bar and badge only — never bleeds into card background.
Cyan reserved for task/interaction. Purple reserved for selection.

---

### Workspace Panel

Tabbed panel below card grid. Responds to current card selection.

**Tabs:** Health · History · Queue · Run task

**Page actions** (copy, download, export buttons beside content) use
`tinted-btn tinted-btn-sm tint-cy` — user, 2026-11-25: the full-size tinted
button is too big for these. Full size stays for dialog/form actions.

**Current tabs (2026-11-25 layout):** Summary · All Drives · Health
(Analysis · SMART · Trends) · Drive Info · Tasks · Report. Each answers one question; duplicating values across
them is fine.

### Summary and All Drives tabs

The same facts per drive (`SummaryTab.tsx`, `driveSummary.ts`): health badge
+ worst factor, power-on / reallocated / pending / uncorrected / temp (flag
colours), latest Short and Long self-test, last task (`JobsContext.lastTasks`,
the same as the card's), SMART read age. All from `/api/drives`, no fetch of
their own.
- **Summary**: the selected drives, a block each, stacked; nothing selected
  asks for a selection like the other tabs. Copy text (a block per drive).
- **All Drives**: every drive, a table row each, whatever is selected
  (selected rows marked in selection purple; drive column sticky). Copy
  Markdown (a table) for forums, listings, notes. User, 2026-11-25: one tab
  switching between table and blocks by selection count was confusing — keep
  them separate.
Replaced Health › Overview; `DriveOverview` lives on in the card's health
popover.

### Health › Analysis

Is this drive OK, and why (`HealthTab.tsx` `DriveAnalysis`). Per selected
drive, stacked: from its latest full read as one point in time (SmartReadLine
dates it, offers Refresh) — score bar + factors, signal tiles, SMART values
needing attention; then self-test coverage (`SelfTestCoverageRows`, shared
with the card's self-test popover, incl. the log-missing warning) and
DriveCheck's own finished Test and Scan tasks on the drive
(`DriveTestHistory`: `/api/jobs/history?guid=…&exclude_category=Debug,Maintenance`
merged with the live list, a batch as one row, 5 then Show all;
`driveTests.ts` `useDriveTestItems`). No drive details — that's Drive Info.

### Report Tab

The full report per selected drive (`ReportTab.tsx`, `reportText.ts`,
`ReportTab.css`): header (the drive's chip — user, 2026-11-25: the chip, not a
name heading — then serial, first seen), then
collapsible sections Verdict (badge + `verdictParagraph`: status + its
`HEALTH_BAND_TEXT` meaning, the factor it rests on, others lowering it, floor,
latest long/short self-test, DriveCheck task count + latest), Drive details
(Drive Info groups), Health (as Analysis), Testing (self-test coverage + a table of
DriveCheck Test/Scan tasks: finished, task, result, ran, what got worse in
SMART; 10 then Show all on screen) and Full SMART read (`SmartDetailSections`,
collapsed). A contents line links to each section, opening it. User,
2026-11-25: the page may have browser niceties; exports are for sharing.
- Data loads once per drive (`DriveReportLoader` → `ReportData`), so exports
  render without refetching.
- **Print / Save as PDF** and **Download HTML** render the same `ReportDoc`s
  into a portal `#report-export` under `ExportModeContext` (`exportMode.ts`):
  sections open, `AsOf` shows dates not ages, the full read's minor sections
  left out (~5 A4 pages a drive instead of ~13), light theme via token
  overrides on `#report-export`. Print: `@media print` hides every other body
  child, one drive per page. HTML: the copy's outerHTML plus every CSS rule
  on the page inlined, `body.report-file` shows it centred.
- **Copy text / Download text**: `buildReportText` (verdict wrapped, details,
  health, signals, self-tests, every task).

### Drive Info Tab

What the selected drives are and how they're connected, not health
(`InfoTab.tsx`, `driveInfo.ts`). Each selected drive's grouped boxes,
stacked (default — user prefers it). A By drive | Compare sub-tab bar (the
Health tab's `.health-subtabs`) offers one table, a column per drive, label column sticky so it
survives sideways scrolling on a phone. The same groups show in Health › Report's drive section and its
downloaded text. `GET /api/drives/info?guids=…` → `analysis/drive_info.py`
builds them when served from facts:
- `traits.extras["smartctl_info"]`: the traits probe's raw `smartctl -i`
  output (in memory; `DriveState.traits_read_at` is its age). Free: `-i`
  never loads parked heads. Falls back to the full read if a custom traits
  probe didn't keep it.
- the latest full read (raw snapshot `smartctl`): SAS manufacture date, SAS
  per-port negotiated link rate and attached controller phy. ATA drives
  report no manufacture date.
- `drives/connection.py`: sysfs + `lspci -mm` (cached) at serve time — SCSI
  address, ATA port, host driver, PCI address, card (subsystem) and chip
  names, PCIe link.
Groups Identity · Media · Interface · Connection, each with its `as_of`; a row
from another source carries its own. Rows a drive doesn't report are left
out. SCSI drives omit `physical_block_size` when it equals the logical size.
No NVMe-specific smartctl fields yet (no real output to test against); NVMe
link rate comes from the PCIe link. A Location group (last) holds the
user's Bay (see Locate & bays).

### Locate & bays

No root, works on any controller (2026-11-26):
- **Bay**: the user's own text, `drive_records.bay` by GUID (so it follows
  the drive), `PATCH /api/drives/<guid> {"bay"}` (trimmed, 64 chars, empty =
  null), served as `bay` on `/api/drives`. Edited in place in Drive Info ›
  Location (`BayValue`: pencil, Enter saves, Escape cancels; By drive and
  Compare), shown in the card's locate popover. The Location group always
  has the Bay row (value null when unset); the Report and its text drop it
  then (`filledInfo`).
- **Detected location** (`drives/connection.py` `bay_facts`, sysfs at serve
  time): SES enclosure slot (`enclosure_device:*` link), SAS end device
  `bay_identifier` (mpt3sas, only with a non-zero enclosure id), NVMe PCIe
  slot, USB port, as extra Location rows. Never controller phy/port
  numbers as bays: cabling decides (the PERC host: slot = (phy+4) mod 8).
  Behind MegaRAID, or a Smart Array in RAID mode, nothing shows (the
  firmware hides the backplane). A Smart Array in HBA mode (`hpsa`) passes
  the backplane's SES through, as on bitbunker.
- **Locate** (`drives/locate.py`, `POST /api/drives/<guid>/locate
  {"action": "start"|"stop"}`): reads the block device in bursts for 60 s,
  so its activity light blinks a pattern of short and long pulses (S 0.5 s,
  L 1.5 s, 0.6 s apart, 2.0 s pause before the repeat; user, 2026-11-29).
  Tested on this host: SATA (controller-driven LED) is solid during any
  continuous reads; SAS (NETAPP/HGST, drive-driven LED) blinks at its own
  rate whatever the read style, so pulses are long enough to read as
  clusters of blinks.
  Every drive blinks the same pattern (`PATTERN` SSSLL, 8.9 s cycle), in step
  (user, 2026-11-29: like hardware locate, which doesn't tell drives apart,
  and 2-3 drives together make the pattern easier to pick out from other
  activity; per-drive patterns were tried and dropped): a shared cycle
  grid, set by the first run while none blinks; later runs join at the next
  cycle boundary (or the one just past, within 0.25 s, so a multi-drive
  start from the menu starts together). `started_at` is that cycle start,
  so it can be up to a cycle ahead (the card's dot waits dim). Throttled (user, 2026-11-27: any activity
  lights it): 4 KiB O_DIRECT reads at random offsets, back to back but at
  most one per 2 ms: an HDD's seeks keep it busy without idle gaps at
  ~400 KB/s. Refused (409) with no block device, when it can't be opened,
  or while a host-I/O task (Scan, Maintenance) runs; stops itself if one
  starts. A refusal or early stop stays in its status for 120 s.
  `/api/drives` `locate`: `{active, started_at, ends_at, pattern, pulses:
  [[start, length]...], cycle_s, now}`
  or `{active: false, ended_at, error, now}`; `now` lets the browser blink in
  step on the server's clock (`locatePhase.ts`).
- **On the card only while locating** (user, 2026-11-26: no permanent
  presence): the selection dot becomes the Locate light (cyan when reading,
  dim between, amber after a refusal/early stop; its popover says why and
  has Start/Stop). Only the dot blinks (user, 2026-11-29: flashing the
  health bar was too much for locate; its CSS stays as an unused
  `bar-flash-on/off` card modifier, for alerts such as Critical health).
  Started and stopped from the drive
  context menu's Locate submenu ("Blink activity light" / "Stop blinking").
- **Bay LEDs** (`drives/bay_leds.py`, SES only; user 2026-12-09: a separate
  action from Locate, which stays the activity blink): a drive in an SES
  enclosure slot has the slot's `locate` and `fault` files (reading or
  writing one is a live SES command to the enclosure, ~2 ms when it answers,
  30 s+ in the kernel and uncancellable when it doesn't; no drive I/O).
  **Nothing on a request path touches those files** (2026-12-10: the EMC
  shelf's SES stopped answering mid hot-swap; `/api/drives` read them per
  drive per 2 s poll, piled up 86 threads, and the page sat at "Scanning…").
  `BayLedMonitor` (`app.bay_led_monitor`, started in `main`) owns them: one
  worker thread per enclosure does every read and write in order; its own
  thread refreshes each enclosure's bays into a cache every 30 s; an op
  running past 5 s or failing marks the enclosure unresponsive (LEDs
  unknown, changes refused at once, retried after 60 / 300 / 900 s, a good
  read resets); nothing is sent for 10 s after a disk or enclosure comes or
  goes. Slots, occupants and labels come from cached sysfs attributes
  (`type`, `slot`, the element's `device` link), never a command.
  `bay_leds.enabled` (cfg, default true, restart) turns it all off.
  `/api/drives` `bay_leds`: `{locate, fault, writable, status}`, status
  `ok` | `reading` (not read yet) | `unresponsive`; an LED null when the
  slot lacks it or its state isn't known; null outside a slot.
  `POST /api/drives/<guid>/bay-led {"led": "locate"|"fault", "on": bool}`
  → `{guid, bay_leds}`; 409 no slot / not allowed / enclosure unresponsive,
  busy with a hot-plug, or refused (waits ≤ 5 s). The LEDs belong to the
  bay, so `GET /api/bay-leds` → `{enclosures: [{name, label, status, error,
  slots: [{element, slot, device, locate, fault, writable, status}]}]}`
  lists every bay, empty or unlinked ones too, and `POST
  /api/bay-leds/<enclosure>/<element> {led, on}` → `{enclosure, slot}` sets
  one by its element. No
  sudo: `scripts/install-bay-leds.sh` (also step 6 of setup-dev-env.sh)
  installs a udev rule + `/usr/local/sbin/drivecheck-bay-leds` that give
  just those two files to the `drivecheck` group whenever an enclosure
  appears (the rule fires before the slots exist, so the helper waits for
  them). Both LEDs stay on until turned off and belong to the slot, not the
  drive. Fault is only ever set by the user (no automatic fault LED).
  UI: the drive menu's Locate submenu, "Light / Turn off bay locate|fault LED" (drives with that
  LED; disabled until writable, the setup hint shown in the submenu; any on → turns all
  off); the card's selection dot stays while either is on (steady cyan ring
  = locate, solid amber = fault; the activity blink takes precedence) and
  its popover has a Bay LEDs section with per-LED toggles (or "the
  enclosure isn't answering"). `LitBays` (above the card grid, polls
  `/api/bay-leds` every 10 s) lists every lit bay LED with its enclosure,
  slot and occupant ("empty") and a Turn off each, "Turn off all locate
  lights", and a warning per unresponsive enclosure; hidden otherwise.
  Tested on bitbunker (2026-12-09), two enclosures:
  - Internal: Smart Array P840 in HBA mode (`hpsa`, host7) → HP 12-bay
    backplane, SES reports "HP P840", slots 1–12. `locate` lights the bay;
    slots 10/11 hold sdk/sdj, so slot order isn't HCTL order.
  - External JBOD: LSI SAS3008 (`mpt3sas`, host0) → EMC shelf (SES "EMC
    ESES Enclosure", subenclosure "Ancho LCC", 15 slots, 0–14; drives in
    1, 2, 5, 6, 8, 10–14). mpt3sas reports enclosure id 0x0 / bay 0 for
    its drives, so SES is the only slot source there.
  - **SES bind can fail when the enclosure powers on after the host**: the
    JBOD was off since bitbunker's boot and turned on with it running; the
    ses driver's probe got no configuration page ("Failed to get
    diagnostic page 0x1", "Failed to bind enclosure -19"), so no
    /sys/class/enclosure entry and no slot links. Page 1 answered fine
    afterwards (`sg_ses -p 0x1`, after one unit attention). Re-binding the
    ses driver does NOT retry: the enclosure is built by the scsi_device
    class interface (`ses_intf_add`), which only runs when the SCSI device
    is added. Fix: delete the enclosure's SCSI device and rescan its target
    (`echo 1 > /sys/bus/scsi/devices/H:C:T:L/delete`, then `echo "C T L" >
    /sys/class/scsi_host/hostH/scan`), touching only the enclosure, not the
    drives. The udev rule then fires on the new enclosure as usual. Not
    automated (seen once); if it recurs, a udev retry for an SES device left
    without an enclosure is the next step. **Stop drivecheck (and anything
    else using the enclosure, e.g. `sg_ses`) before deleting its SCSI
    device**: on 2026-12-10 the delete ran while drivecheck threads were
    blocked reading `locate` files of the unresponsive EMC shelf; each one
    then hit a NULL dereference in the 5.15 kernel's `ses_get_locate` (146
    oopses), and the delete itself hung in D state for good — reboot only.
    Don't power-cycle the JBOD in that state either (its drives' removal
    needs host0's scan lock, which the stuck delete likely holds): shut the
    host down, power-cycle the JBOD, then boot.
- **Spin down to remove** (`drives/spindown.py`, 2026-12-10): stops a drive
  and detaches it from the kernel so it can be pulled. Detached, not only
  stopped: any access (our vitals polls, udev) could spin a still-attached
  drive up again, or error on it. The stop is the kernel's own: a root helper
  (`scripts/drivecheck-spindown`, installed with its sudoers line by
  `scripts/install-spindown.sh`, step 8 of setup-dev-env.sh; **re-run after
  changing the helper**) opens the disk O_EXCL (refuses anything mounted,
  md, dm, swap, imported ZFS), fsyncs, sets `manage_start_stop`, writes
  `device/delete`; the sd driver then flushes the drive's cache and sends
  STOP UNIT with nothing able to open the disk. Don't replace it with
  `sg_start --stop` + delete: the delete's cache flush then hits a stopped
  drive. Whether the stop worked is read from the kernel log ("Stopping
  disk", no "failed"); if not confirmed the UI says so (`stopped: false`).
  `POST /api/drives/<guid>/spin-down` (409 with tasks, in use, not sd*, a
  second path by wwid, or the helper not installed; `JobRegistry.reserve`
  holds the drive's jobs meanwhile). The lock doesn't block it (nothing is
  erased); an inactive array member only adds a line to the confirmation.
  `POST /api/removed-drives/<guid>/restore` brings one back (rescans its SCSI
  address). UI: drive menu "Spin down to remove…" → confirm; then its phantom
  card (below). Tested on bitbunker's JBOD (mpt3sas, sdr): stop confirmed,
  Bring back took 24 s. Not yet on `hpsa`, which may not re-add a device it
  never saw leave.
- **Phantom cards** (`drives/removed_drives.py`, `PhantomCard.tsx`, user
  2026-12-10): a drive that was spun down, or that a scan no longer finds,
  keeps a dimmed, dashed card in its place in the grid, as last seen: "Safe
  to remove" (Bring back / Dismiss), "Detached" (stop not confirmed),
  "Disconnected" (vanished), "Reconnected" (the kernel has it, no scan yet),
  or "Spinning down…" (frontend only, while the request runs). Until it's
  back, dismissed (`DELETE /api/removed-drives/<guid>`), or
  `collector.removed_drive_hours` (24; 0 = none) pass. Entries are JSON in the
  `removed_drives` table (the drive as `/api/drives` had it + wwid, SCSI
  address, enclosure slot), so they outlive a restart. `/api/drives` lists
  them after the live drives with a `removed` key, in one response so a drive
  is never in both; the frontend splits them off (`phantoms`), so selection,
  tasks and tabs see only live drives. `Collector.on_scanned(present, gone)`
  feeds it. Not covered: drives pulled while DriveCheck wasn't running.
- **Not built — sudo helper**: a root-owned fixed-action
  `/usr/local/sbin/drivecheck-megaraid` (`list`; `locate start|stop <host>
  <did>`) with its own sudoers line, for MegaRAID slot numbers and real bay
  LEDs. Never a generic passthrough: the MFI ioctl is the whole controller
  (delete arrays, erase, raw SCSI, firmware flash). Reference probes:
  `scripts/probe_megaraid_slots.py`, `scripts/megaraid_locate.py`.

---

### Health Tab (sub-pages)

**Overview** — stub. Target: 3×2 tile grid per selected drive:
health score · temperature sparkline · SMART flag count · POH · reallocated trend · last test
Below tiles: flagged dc_signals inline, or all-clear message.

**SMART attributes** — implemented (`SmartAttributesPanel.tsx`). Fetches
`/api/drives/<guid>/raw/latest` and renders `extras["smart_attributes"]`
(`AttributeRow[]`, judged from stored facts by `analysis/smart_attributes.py` when
served — see DriveSnapshot).
Rows are sorted client-side by severity (crit → warn → ok) so flagged attributes
float to top — the only "interpretation" left to the frontend, since reordering by
a backend-provided status doesn't require new thresholds. Drive switcher strip lists
all drives, defaulting to the most recently selected card, so the user can browse
any drive's SMART data without changing the card-grid selection.

**Report** — stub. Target: formatted summary: identity block · verdict · stat tiles ·
test history · flagged signals · export controls (Open in browser / Export HTML).

---

### History Tab

Past job executions per selected drive. Grouped by drive when multiple selected.
Columns: task name · result · duration · timestamp. Newest first.

---

### Queue Tab

Global job view — not filtered by drive selection. Running, queued, recently completed.
Expand toggle per row for detail and actions (Cancel / View report).

---

### Run Task Tab

Two-column: task category sidebar left, config form right.

Target drives from current card selection. Destructive operations show prominent
warning block. Confirmation step re-displays full drive identity before dispatch.

Action buttons: **Run now** · **Add to queue**

---

### Queue & Scheduler

- Max parallel jobs configurable (default 2, range 1–8)
- Excess jobs queue automatically; start as slots open
- No two jobs run concurrently on the same drive

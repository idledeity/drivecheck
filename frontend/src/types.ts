export type Settings = {
  footer_signals: Record<string, string[]>
  // Local ISO time the user last marked finished jobs as seen; jobs that
  // finished after it count as new results. Absent until first set.
  jobs_seen_at?: string | null
}

export type ConfigPropType = "int" | "float" | "str" | "bool" | "enum" | "list" | "module_list"

export type ConfigProp = {
  key: string
  label: string
  section: string
  description: string
  tooltip: string | null
  type: ConfigPropType
  value: unknown
  default: unknown
  min: number | null
  max: number | null
  choices: string[] | null
  restart_required: boolean
  file_only: boolean
  /** What null means for this prop (e.g. "No limit"); null when null isn't a choice. */
  none_label: string | null
}

export type HealthStatus = "Healthy" | "Aging" | "Degraded" | "Failing" | "Critical"

/** One factor behind a health score (analysis.health). */
export type HealthFactor = {
  key: string
  kind: "drive" | "media" | "wear" | "environment"
  label: string
  /** The DCSignals field it judges, if any. */
  signal: string | null
  /** Display text. */
  value: string
  /** The drive's health if this were its only problem. */
  standalone: number
  weight: number
  role: "start" | "adds"
  /** What it did to the score: its standalone for the start, else ≤ 0. */
  points: number
}

export type ProbeWarning = {
  path: string
  reason: string
}

export type LogRecord = {
  timestamp: string
  level: string
  logger: string
  message: string
}

export type SmartAttributeRow = {
  key: string
  label: string
  value: string
  status: "ok" | "warn" | "crit"
  detail: string | null
}

export type RawSnapshot = {
  captured_at: string
  probe: string
  raw: {
    smartctl?: Record<string, unknown>
    smart_attributes?: SmartAttributeRow[]
    self_test_log?: SmartAttributeRow[]
  }
}

export type SmartStatus = "ok" | "warn" | "crit"

/** A named field on the SMART page (backend analysis.smart_detail). */
export type SmartField = {
  key: string
  label: string
  value: number | string | boolean | null
  /** How value is formatted; null for text. */
  unit: "hours" | "minutes" | "seconds" | "ms" | "count" | "celsius" | "bytes" | "percent" | null
  status: SmartStatus
  /** Where in the smartctl output it came from, e.g. "ATA 193" or "scsi_grown_defect_list". */
  source: string | null
  detail: string | null
  limit: { value: number; kind: "rated" | "trip" | "threshold" } | null
  /** The ATA attribute it comes from, for its normalized / worst / threshold columns. */
  attribute_id: number | null
}

export type SmartAttribute = {
  id: number
  name: string
  value: number | null
  worst: number | null
  thresh: number | null
  margin: number | null
  type: "Pre-fail" | "Old-age"
  updated: "Always" | "Offline"
  flags: string | null
  raw_value: number | null
  raw_string: string | null
  when_failed: string | null
  status: SmartStatus
}

export type SmartLeaf = { path: string; value: number | string | boolean | null }

/** A further smartctl log as a generic table (backend analysis.smart_detail._table). */
export type SmartTable = {
  key: string
  title: string
  columns: { key: string; label: string; numeric: boolean }[]
  rows: { cells: Record<string, number | string | null>; status: SmartStatus }[]
  /** The field that already counts this table's problems (for summaries). */
  summarized_by: string | null
}

export type SmartDetail = {
  protocol: string | null
  groups: { key: string; label: string; fields: SmartField[] }[]
  attributes?: SmartAttribute[]
  scsi_error_counters?: {
    columns: { key: string; label: string }[]
    rows: ({ direction: string } & Record<string, number | null | string>)[]
  }
  nvme_health_log?: SmartLeaf[]
  tables: SmartTable[]
  /** Bulky raw lists (ATA log directory, SCT temperature history), shown collapsed. */
  raw_sections: { key: string; label: string; leaves: SmartLeaf[] }[]
  other_fields: SmartLeaf[]
}

/** A drive's latest full SMART read (/smart/detail): the Report and SMART pages, as one point in time. */
export type SmartDetailResponse = {
  captured_at: string
  probe: string
  /** The read's own signals, flags and health score; null for a read stored without signals. */
  signals: SmartSignals | null
  signal_flags: Record<string, "ok" | "warn" | "crit"> | null
  health: {
    health_pct: number | null
    health_status: Drive["health_status"]
    factors?: HealthFactor[]
    floor?: number | null
  } | null
  detail: SmartDetail | null
  self_test_log: SmartAttributeRow[]
}

export type DriveIOActivity = {
  read_iops: number | null
  write_iops: number | null
  read_bytes_per_sec: number | null
  write_bytes_per_sec: number | null
  busy_pct: number | null
}

export type DriveVitals = {
  temp: number | null
  temp_source: "hwmon" | "scsi_log" | "smartctl" | null
  captured_at: string | null
  io: DriveIOActivity
}

// "skipped": a batch step that never ran — its drive can't run it, or an
// earlier step failed and its batch stops on failure (see error for which).
export type JobStatus = "queued" | "running" | "completed" | "failed" | "cancelled" | "interrupted" | "skipped"

export type OperationProgress = {
  percent: number | null
  message: string | null
  eta_seconds: number | null
  // Client-side: when the poll carrying this progress arrived (ms), so an
  // estimate can count down from then (useJobTiming). Absent on jobs that
  // didn't come from the /api/jobs poll.
  received_at?: number
}

// One job setting (param), labelled like the Run Task form. label is null if
// the operation or param is no longer known — fall back to the raw name.
export type JobSetting = {
  name: string
  label: string | null
  value: unknown
}

export type SmartSignals = Record<string, number | boolean | null>

// One side (before/after) of a job's condensed SMART snapshot. snapshot_id
// points at the full report (GET /api/jobs/<id>/smart). A failed capture has
// only captured_at + error.
export type JobSmartSnapshot = {
  snapshot_id?: number
  captured_at: string
  signals?: SmartSignals
  signal_flags?: Record<string, "ok" | "warn" | "crit">  // same thresholds as Drive.signal_flags
  health?: { health_pct: number | null; health_status: string | null }
  reused?: boolean
  error?: string
}

export type SmartChange = {
  before: number | boolean | null
  after: number | boolean | null
  change: number | null
}

export type JobSmart = {
  before: JobSmartSnapshot | null
  after: JobSmartSnapshot | null
  // uncompared: error counters reported in only one snapshot, so not known to be unchanged
  comparison: { changes: Record<string, SmartChange>; worsened: string[]; uncompared: string[] } | null
}

export type Job = {
  id: string
  drive_guid: string
  operation: string
  operation_name: string
  category: string
  params: Record<string, unknown>
  status: JobStatus
  progress: OperationProgress
  result: Record<string, unknown> | null
  summary: string | null        // operation's one-line outcome, completed jobs only
  settings: JobSetting[]
  error: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  smart: JobSmart
  logs: JobLogs
  queue_position: number | null  // run order while queued (0 starts first), else null
  estimated_start: string | null // when a queued job should start (GET /api/jobs only), if that can be estimated
  estimated_seconds?: number | null // how long a queued job should run (GET /api/jobs only), if that can be estimated
  batch: JobBatch | null         // the batch this job is a step of, else null (a standalone job)
  step_check: StepCheck | null   // a batch step's pass/fail check on its SMART readings, if any
}

// The batch a job is a step of: one drive's run of a recipe. Its steps share
// the id and run in `step` order (0 first).
export type JobBatch = {
  id: string
  step: number
  recipe: string | null           // null if the batch's row is gone
  recipe_name: string | null
  params: Record<string, unknown> | null
  stop_on_failure: boolean | null
  // SMART from the first step's "before" to the last run step's "after"
  // (error counters and smart_passed only); null until a step has both.
  smart: (NonNullable<JobSmart["comparison"]> & { from_step: number; to_step: number }) | null
}

// A check run on a batch step once it completes; description says what it fails on.
export type StepCheck = { kind: string; description: string | null; [arg: string]: unknown }

// The job's output (GET /api/jobs/<id>/logs/<kind>), null when it has none:
// "raw" is the program's own output (a running job's is still growing),
// "summary" its important lines, only for operations that summarize — small,
// so its text comes along for showing inline.
export type JobLogFile = { size: number }
export type JobSummaryLog = JobLogFile & { text: string }
export type JobLogs = { raw: JobLogFile | null; summary: JobSummaryLog | null }

export type ParamSpec = {
  name: string
  label: string
  type: "number" | "string" | "boolean" | "choice"
  default: unknown
  min: number | null
  max: number | null
  tooltip?: string | null
  options?: { value: string; label: string }[] | null   // "choice" only, in display order
}

export type OperationInfo = {
  key: string
  name: string
  category: string
  tool: string
  destructive: boolean
  params: ParamSpec[]
}

// A recipe (GET /api/recipes): a sequence of operations started on each
// selected drive as one batch, with its own params.
export type RecipeInfo = {
  key: string
  name: string
  description: string
  destructive: boolean
  stop_on_failure: boolean   // default for the form's "stop on failure" option
  params: ParamSpec[]
}

// What starting a recipe would queue (POST /api/batches/preview).
export type BatchPreview = {
  recipe: RecipeInfo
  params: Record<string, unknown>
  stop_on_failure: boolean
  drives: BatchPreviewDrive[]
}

export type BatchPreviewDrive = {
  guid: string
  excluded: string | null          // why the drive is left out, else null
  locked: boolean                  // a destructive recipe can't start while any drive is locked
  steps: BatchPreviewStep[] | null // null when excluded
  // Its steps' estimates added up; complete is false when a step that runs has none. Null when excluded.
  estimate: { seconds: number; complete: boolean } | null
}

// How long a task should take on a drive, and what that was worked out from.
export type OperationEstimate = {
  seconds: number
  basis: string
}

export type BatchPreviewStep = {
  operation: string
  operation_name: string
  destructive: boolean
  supported: boolean               // false: recorded as skipped, the drive can't run it
  settings: JobSetting[]
  check: StepCheck | null
  estimate: OperationEstimate | null // null when skipped, or with nothing to go on
}

export type Drive = {
  guid: string
  device: string
  info_name: string
  block_device: string | null
  serial: string | null
  manufacturer: string | null
  manufacturer_short: string | null
  white_label: string | null
  model: string | null
  capacity_bytes: number | null
  drive_type: "HDD" | "SSD" | "NVMe" | "SAS" | "Unknown" | null
  form_factor: string | null
  rpm: number | null
  bus: string | null
  power_on_hours: number | null
  /** Power-on hours a reset of the drive's counter took away (refurbished
   *  drives): the most its self-test log recorded above power_on_hours. 0 when
   *  nothing shows a reset. */
  reset_hours: number | null
  temp: number | null
  reallocated: number | null
  pending: number | null
  load_unload_cycles: number | null
  uncorrected: number | null
  /** ATA only (attribute 187): errors reported to the host. */
  reported_uncorrect?: number | null
  crc_errors: number | null
  smart_passed: boolean | null
  /** Since power-on (the PHY logs reset), so it can fall. */
  link_errors: number | null
  /** Bytes. */
  data_written: number | null
  data_read: number | null
  health_pct: number | null
  health_status: HealthStatus | null
  signal_flags: Record<string, "ok" | "warn" | "crit">
  /** What made the score, worst first: the first starts it, each other lowers it. */
  health_factors: HealthFactor[]
  /** The floor that held the score up (age/wear alone stay Aging), if one did. */
  health_floor: number | null
  /** The latest SMART read of either kind (attribute or full): health and the signals above. */
  last_polled_at: string | null
  /** The latest full SMART read (attributes table, self-test log). */
  last_full_read_at: string | null
  /** Seconds a reading may age before it shows as overdue (see AsOf). */
  stale_after_s: { vitals: number; smart: number }
  /** The latest finished self-test of each kind seen in the drive's log. */
  self_test_coverage: SelfTestCoverage
  is_mounted: boolean
  vitals: DriveVitals
  label: string | null
  /** The bay the user says the drive is in (free text), null if not entered. */
  bay: string | null
  locked: boolean
  first_seen: string | null
  /** Locate (blinking the activity light by reading in bursts), if running
   *  or recently ended early. */
  locate: LocateStatus | null
  /** The bay's own locate/fault LEDs (SES enclosure slot), null when the
   *  drive isn't in one. */
  bay_leds: BayLeds | null
  /** What's on the drive: partitions, filesystems, arrays; null before the first read. */
  storage: DriveStorage | null
  /** Only on a drive that was removed: everything else is as last seen. */
  removed?: RemovedInfo
}

/** backend drives/locate.py status, plus the server's time (`now`) so the
 *  card's light can blink in step with the drive's whatever the browser's
 *  clock says. */
/** backend analysis/storage_membership.py: what a drive holds, judged for a
 *  destructive operation. in_use = refused outright; member = refused unless
 *  its key is acknowledged; data = a warning only. */
export type StorageTier = "in_use" | "member" | "data"

export type StorageFinding = {
  tier: StorageTier
  /** The disk or partition it's on, e.g. "sdb1". */
  device: string
  /** "md RAID array", "ZFS pool", "Mounted filesystem", ... */
  kind: string
  name: string | null
  detail: string
  /** What an override acknowledges (storage_ack); stable for the same signature. */
  key: string
}

/** backend analysis/storage_layout.py: one row of a drive's layout, in disk order. */
export type LayoutEntry =
  | { kind: "free"; start_bytes: number; size_bytes: number }
  | {
      kind: "partition" | "whole_disk"
      device: string
      number: number | null
      start_bytes: number | null
      size_bytes: number | null
      /** Friendly partition type ("Linux RAID", "Microsoft basic data"); the code if unknown. */
      type: string | null
      type_code: string | null
      /** The GPT partition name. */
      name: string | null
      fs_type: string | null
      /** Filesystem label, or an LVM PV's volume group. */
      label: string | null
      mountpoints: string[]
      /** What's stacked on it: md arrays, dm names. */
      holders: string[]
      swap: boolean
      /** Its worst finding's tier. */
      tier: StorageTier | null
      /** Still listed by the kernel, but the disk's partition table is gone (an
       *  erase overwrote it): clears when the table is re-read or at a reboot. */
      stale?: boolean
      /** An MBR extended partition: holds the logical ones, no space of its own. */
      extended?: boolean
    }

export type StorageLayout = {
  size_bytes: number | null
  /** "gpt" | "dos"; null without a partition table. */
  table: string | null
  entries: LayoutEntry[]
}

/** Drive.storage: the latest periodic read (vitals poll), judged when served.
 *  No busy test here: that runs only on the fresh read before a destructive task. */
export type DriveStorage = {
  tier: StorageTier | null
  findings: StorageFinding[]
  layout?: StorageLayout
  read_at: string
  /** It has member findings and the host refuses those outright (jobs.protect_array_members). */
  members_protected?: boolean
}

/** POST /api/drives/storage-check, per drive: a fresh read, as a destructive request gets it. */
export type StorageCheck = {
  tier: StorageTier | null
  findings: StorageFinding[]
  refusal: string | null
  in_use: boolean
  /** An array member the host refuses outright (jobs.protect_array_members): no acknowledging it. */
  members_protected: boolean
  /** Member keys still to acknowledge. */
  unacknowledged: string[]
  layout?: StorageLayout
  read_at: string
}

/** Acknowledged member keys per drive guid, sent with a destructive request. */
export type StorageAck = Record<string, string[]>

/** How current a bay's LED states are (backend drives/bay_leds.py): "ok"
 *  read from the enclosure, "reading" not yet read, "unresponsive" the
 *  enclosure isn't answering (states unknown, changes refused). */
export type BayLedStatus = "ok" | "reading" | "unresponsive"

/** backend drives/bay_leds.py: whether each of the bay's LEDs is requested
 *  on (null: the slot has no such control, or its state isn't known — see
 *  status), and whether DriveCheck may set them (scripts/install-bay-leds.sh). */
export interface BayLeds {
  locate: boolean | null
  fault: boolean | null
  writable: boolean
  status: BayLedStatus
}

/** GET /api/bay-leds: a bay of an SES enclosure, whatever is in it. */
export interface BaySlot extends BayLeds {
  element: string          // the enclosure's element name, e.g. "ArrayElement0011"
  slot: string | null      // the slot number the enclosure reports
  device: string | null    // block device of the drive in it, null when empty or unlinked
}

/** GET /api/bay-leds: an SES enclosure and its bays. */
/** A removed drive's entry in /api/drives (backend drives/removed_drives.py). */
export interface RemovedInfo {
  at: string
  /** Detached on purpose; false: it vanished. */
  spun_down: boolean
  /** spun_down only. False: the kernel didn't confirm the drive stopped. */
  stopped: boolean
  problems: string[]       // what the kernel logged going wrong
  location: string | null  // the enclosure slot it was in, when known
  /** The system has the disk again; the next scan makes it a live drive. */
  returning: boolean
}

/** Spin-downs under way (drive guids), and those refused, by drive name. */
export interface SpinDownState {
  pending: string[]
  failures: { name: string; error: string }[]
}

export interface BayEnclosure {
  name: string             // its SCSI address, e.g. "0:0:19:0"
  label: string            // vendor and model, e.g. "EMC ESES Enclosure"
  status: BayLedStatus
  error: string | null     // why it's unresponsive
  slots: BaySlot[]
}

export type BayLed = "locate" | "fault"

export type LocateStatus =
  | {
      active: true; started_at: string; ends_at: string
      /** Short and long pulses, "SSSLL"; the same for every drive, in step. */
      pattern: string
      /** [start, length] seconds into each cycle; cycle k starts at started_at + k * cycle_s. */
      pulses: [number, number][]
      cycle_s: number
      now: string
    }
  | { active: false; ended_at: string; error: string; now: string }

export type SortKey =
  | "label" | "manufacturer" | "model" | "capacity"
  | "health" | "active_task" | "first_seen" | "locked"
  | "device" | "serial"

export interface SortState {
  key: SortKey
  dir: "asc" | "desc"
}

/** One self-test from the drive's own log, kept by DriveCheck past the log's
 *  rollover (backend analysis/self_tests.py). Ages are power-on hours. */
export interface SelfTestEntry {
  protocol: "ata" | "scsi"
  type_code: number
  /** The drive's own name for the test, e.g. "Extended offline". */
  type: string
  kind: SelfTestKind | null
  result: string
  drive_report: "ok" | "marginal" | "failed"
  /** Power-on hours it ran at. */
  hours: number
  /** Power-on hours since; null when unknown (no hours, or the counter was reset). */
  age_hours: number | null
  /** Still listed in the drive's log at the latest full read. */
  in_drive_log: boolean
  lba_first_failure: number | null
  first_seen_at: string
  last_seen_at: string
}

export type SelfTestKind = "short" | "conveyance" | "long" | "selective"

export interface SelfTestCoverage {
  /** Aborted/interrupted tests are skipped. recent: within the kind's
   *  configured window (null for a kind without one, or an unknown age). */
  latest: Record<"short" | "conveyance" | "long", (SelfTestEntry & { recent: boolean | null }) | null>
  /** The drive's power-on hours went backwards (counter reset). */
  hours_reset: boolean
  /** The newest full read that listed any self-tests. */
  log_seen_at: string | null
  /** The latest full read listed none, after earlier ones did: the drive
   *  stopped returning its log, so what's shown may be out of date. */
  log_missing: boolean
}

// --- Notifications (/api/notifications*) ---------------------------------------

/** Syslog order, quietest first. */
export type Severity = "info" | "notice" | "warning" | "critical"

export interface NotificationDelivery {
  channel_id: string
  /** skipped: a repeat held back (notifications.repeat_hours); error says why. */
  status: "pending" | "sent" | "failed" | "skipped"
  attempts: number
  /** The last attempt's error, if it failed; for skipped, why. */
  error: string | null
  updated_at: string
}

export interface AppNotification {
  id: number
  created_at: string
  /** Event kind, e.g. "health", "task" (GET /api/notifications/channels lists them). */
  kind: string
  severity: Severity
  /** Starts with the drive's name for drive events: "<name>: <what>". */
  title: string
  body: string
  drive_guid: string | null
  /** The condition it's about; a later event with the same key closes it. */
  key: string | null
  facts: Record<string, unknown>
  /** The event says its condition cleared. */
  resolves: boolean
  /** When a later event about the same condition closed it. */
  resolved_at: string | null
  /** A condition still current. */
  open: boolean
  acked_at: string | null
  deliveries: NotificationDelivery[]
}

export interface NotificationAlerts {
  /** Unread notifications per severity (absent = none). */
  unacked: Partial<Record<Severity, number>>
  /** Per drive guid, newest first: open warning/critical conditions, and
   *  unread warning/critical one-offs. */
  drives: Record<string, AppNotification[]>
}

export type ChannelType = "log" | "script" | "email" | "webhook"

/** A channel as the API serves it: secrets only as {set}. */
export interface NotificationChannel {
  id: string
  type: ChannelType
  name: string
  enabled: boolean
  min_severity: Severity
  /** null: every kind. */
  kinds: string[] | null
  last_delivery: { status: NotificationDelivery["status"]; error: string | null; updated_at: string; notification_id: number } | null
  // email
  mode?: "smtp" | "sendmail"
  to?: string[]
  from?: string
  smtp_host?: string
  smtp_port?: number
  smtp_security?: "starttls" | "tls" | "none"
  smtp_username?: string
  smtp_password?: { set: boolean }
  // webhook
  preset?: "json" | "ntfy" | "gotify"
  url?: string
  token?: { set: boolean }
}

export interface ChannelsResponse {
  channels: NotificationChannel[]
  kinds: Record<string, string>
  severities: Severity[]
  /** Config-file-only commands; null when not set. */
  script_command: string | null
  sendmail_command: string | null
}

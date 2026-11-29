"""
drive_models.py — Drive-related data models for drivecheck.

All dataclasses are mutable by default so telemetry probes can enrich a
DriveSnapshot incrementally as it passes through the probe chain.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from system_utils import clock


class DriveType(Enum):
    """Broad drive technology category, inferred from smartctl output."""
    HDD     = "HDD"
    SSD     = "SSD"
    NVME    = "NVMe"
    SAS     = "SAS"
    UNKNOWN = "Unknown"


# ---------------------------------------------------------------------------
# DriveDescriptor
# Minimal identity passed to traits and telemetry probes so they know what to query.
# Produced by scan probes; not persisted to SQLite.
# ---------------------------------------------------------------------------

@dataclass
class DriveDescriptor:
    """Minimal identity needed to interrogate a drive."""
    device_name: str        # e.g. "/dev/sda" or "/dev/bus/1"
    access_type: str        # e.g. "scsi", "megaraid,0", "ata" — passed as -d flag
    info_name: str          # human-readable, e.g. "/dev/bus/1 [megaraid_disk_00]"


# ---------------------------------------------------------------------------
# DriveTraits
# Intrinsic physical characteristics as reported by drive firmware.
# Stable — shouldn't change between polls for the same drive.
# ---------------------------------------------------------------------------

@dataclass
class DriveTraits:
    """Intrinsic physical characteristics as reported by drive firmware."""
    serial: str             | None = None
    manufacturer: str       | None = None   # canonical common name — "Western Digital"
    manufacturer_short: str | None = None   # short display name   — "WD"
    white_label: str        | None = None
    model: str              | None = None
    capacity_bytes: int     | None = None
    drive_type: DriveType   | None = None
    form_factor: str        | None = None   # "3.5 inches" | "2.5 inches" | etc.
    rpm: int                | None = None   # None for SSDs/NVMe
    bus: str                | None = None   # "SATA III · 6 Gb/s" | "SAS (SPL-4)" | etc.
    logical_block_size: int | None = None   # bytes per LBA; sizes LBA/sector counters
    # Raw facts a traits probe read, kept for views that show more than the
    # fields above (Drive Info) — e.g. {"smartctl_info": <smartctl -i -j output>}.
    # Merged key by key across traits probes (_merge_traits).
    extras: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# DriveContext
# Collector-assembled identity. Universal context object passed to traits
# probes, telemetry probes, operations, and jobs. Stable across polls for the same drive.
# guid is assigned on first detection and never changes.
# ---------------------------------------------------------------------------

@dataclass
class DriveContext:
    """Collector-assembled drive identity. Passed to probes, operations, and jobs."""
    guid: str
    descriptor: DriveDescriptor
    traits: DriveTraits = field(default_factory=DriveTraits)
    # The kernel block device (e.g. "sdb", "nvme0n1"), resolved via lsblk by
    # serial. Not the same as descriptor.device_name, which is the path smartctl
    # talks to — for NVMe that is the controller (/dev/nvme0), and behind a
    # MegaRAID HBA it is /dev/bus/N. None if no block device matched.
    block_device: str | None = None

    @property
    def block_device_path(self) -> str | None:
        """Path of the block device, e.g. "/dev/sdb" — what dd, badblocks and shred
        must target. None if unresolved."""
        return f"/dev/{self.block_device}" if self.block_device else None


# ---------------------------------------------------------------------------
# DriveAttachment
# How the drive is attached right now — ephemeral, can change across reboots.
# ---------------------------------------------------------------------------

@dataclass
class DriveAttachment:
    """How the drive is attached to this system."""
    descriptors: list[DriveDescriptor] = field(default_factory=list)
    active_index: int = 0       # index into descriptors; matches context.descriptor
    is_mounted: bool  = False

    @property
    def primary_descriptor(self) -> "DriveDescriptor | None":
        """Return the active descriptor, or None if no descriptors are recorded yet."""
        if not self.descriptors:
            return None
        return self.descriptors[self.active_index]


# ---------------------------------------------------------------------------
# DCSignals
# Drivecheck-normalized health signals mapped from raw protocol data.
# Named without a dc_ prefix — the DCSignals namespace makes them unambiguous.
# Not every signal is available for every drive type; None means not applicable
# or not yet read.
# ---------------------------------------------------------------------------

@dataclass
class DCSignals:
    """
    Drivecheck-normalized health signals.

    These are mapped FROM raw protocol data (ATA SMART attributes, SCSI error
    counters, etc.) into a common representation. The mapping lives in the
    telemetry probes. These fields are what the card grid, overview tiles, and
    trend queries consume.

    ATA source          → field              ← SCSI/SAS source
    ────────────────────────────────────────────────────────────────
    attr 09 raw         → power_on_hours     ← power_on_time.hours
    attr BE/C2 raw      → temp               ← temperature.current
    attr 05 raw         → reallocated        ← scsi_grown_defect_list
    attr C5 raw         → pending            ← (closest: read uncorrected errors)
    attr C6 raw         → uncorrected        ← scsi_error_counter_log uncorrected
    attr C7 raw         → crc_errors         ← non-medium error count
    attr C4 raw         → reallocated_events ← (ATA only; None for SAS)
    attr C1 raw         → load_unload_cycles ← scsi_start_stop_cycle_counter
                                                .accumulated_load_unload_cycles
    smart overall       → smart_passed       ← smart_status.passed
    PHY ICRC + R_ERR    → link_errors        ← per-phy invalid dword + disparity
      (sata_phy_event_counters)                 + loss of sync + reset problems
    attr F1 / devstat   → data_written       ← error counter log write GB
    attr F2 / devstat   → data_read          ← error counter log read GB

    SAS pending is the background scan's medium errors not yet reassigned
    (scsi_background_scan). NVMe: media_errors → uncorrected, data units →
    data_read / data_written. link_errors counts since power-on (the PHY
    logs reset), so it can fall. data_* are bytes.

    A signal a read's output lacks (e.g. one only the full read's logs give)
    is carried forward from the drive's previous read (collector).
    """
    power_on_hours: int      | None = None
    temp: int                | None = None
    reallocated: int         | None = None
    pending: int             | None = None   # ATA only (0xC5); None for SAS/NVMe
    uncorrected: int         | None = None
    crc_errors: int          | None = None
    reallocated_events: int  | None = None
    load_unload_cycles: int  | None = None   # ATA (0xC1) and SAS; None for NVMe
    smart_passed: bool       | None = None
    link_errors: int         | None = None
    data_written: int        | None = None
    data_read: int           | None = None


# ---------------------------------------------------------------------------
# DriveTelemetry
# Live readings from the most recent collector poll.
# ---------------------------------------------------------------------------

@dataclass
class DriveTelemetry:
    """Live readings from the most recent collector poll."""
    signals: DCSignals = field(default_factory=DCSignals)
    last_polled_at: datetime | None = None


# ---------------------------------------------------------------------------
# DriveHealth
# Derived health signals computed after each poll.
# ---------------------------------------------------------------------------

@dataclass
class DriveHealth:
    """Derived health signals, computed by the collector after each poll."""
    health_pct: int     | None = None
    health_status: str  | None = None   # "Healthy" | "Aging" | "Degraded" | "Failing" | "Critical" | None (Unrated)
    signal_flags: dict[str, str] = field(default_factory=dict)  # DCSignals field name -> "ok" | "warn" | "crit"
    # What made the score (analysis.health): each factor's standalone score,
    # its role ("start" for the worst, "adds" for the others) and the points
    # it changed the score by.
    factors: list[dict] = field(default_factory=list)
    # The floor that held the score up (age/wear alone stay Aging), if one did.
    floor: int | None = None


# ---------------------------------------------------------------------------
# DriveVitals
# Cheap, high-rate readings (temperature + disk IO activity) collected on the
# "vitals" channel — a separate live-readings bucket on its own cadence,
# independent from the persisted-per-poll DriveSnapshot.
# ---------------------------------------------------------------------------

@dataclass
class DriveIOActivity:
    """Disk IO activity rates, derived from /sys/class/block/<dev>/stat deltas."""
    read_iops: float | None = None
    write_iops: float | None = None
    read_bytes_per_sec: float | None = None
    write_bytes_per_sec: float | None = None
    busy_pct: float | None = None   # % of interval the device had IO in flight


@dataclass
class DriveVitals:
    """Cheap, high-rate readings: best-available temperature + IO activity."""
    temp: int | None = None
    temp_source: str | None = None   # "hwmon" | "smartctl" | None
    io: DriveIOActivity = field(default_factory=DriveIOActivity)
    extras: dict = field(default_factory=dict)   # extra hwmon temp1_* thresholds, if any
    captured_at: datetime | None = None
    # Collector-internal: raw diskstats reading (epoch seconds, 17 fields) from this
    # tick, carried on the *previous* DriveVitals so drives.collector.probes.vitals.sysfs_io
    # can compute deltas next tick. Not exposed via the API.
    io_raw: tuple[float, list[int]] | None = None


# ---------------------------------------------------------------------------
# AttributeRow
# One row in the SMART attributes sub-page — a single classified attribute,
# computed by analysis.smart_attributes from the raw protocol data. Display-ready:
# the frontend renders these fields directly without further interpretation.
# ---------------------------------------------------------------------------

@dataclass
class AttributeMetric:
    """A number on an AttributeFact for analysis.smart_attributes to judge.
      kind            — what the number is; selects the judging rule (METRIC_RULES)
      measured        — the number judged, which need not be the one shown (an ATA
                        row shows the raw value but is measured by its normalized one)
      drive_threshold — a limit the drive itself reports for it, if any (an ATA
                        attribute's thresh, an NVMe spare threshold, a rated lifetime count)
    """
    kind: str
    measured: float
    drive_threshold: float | None = None


@dataclass
class AttributeFact:
    """One SMART attribute or self-test log entry as a probe reports it: facts
    only, no ok/warn/crit. Only key, label and value are required; the optional
    fields are what analysis.smart_attributes judges the row by, and a row with
    none of them is judged ok.
      value        — display text, as shown in the SMART tab
      signal       — the DCSignals field this row shows; it takes that signal's flag
      metric       — a number judged by the rule for its kind
      drive_report — the drive's own statement about it: "ok" | "marginal" | "failed"
                     | "past" (e.g. ATA when_failed now / past, a self-test
                     result, SMART overall status)
    """
    key: str
    label: str
    value: str
    detail: str | None = None
    signal: str | None = None
    metric: AttributeMetric | None = None
    drive_report: str | None = None


@dataclass
class AttributeRow:
    """One judged row in the SMART attributes sub-page — an AttributeFact plus
    the status analysis.smart_attributes derived from it when served."""
    key: str
    label: str
    value: str
    status: str            # "ok" | "warn" | "crit"
    detail: str | None = None


# ---------------------------------------------------------------------------
# ProbeRecord
# Lightweight log entry written by each probe as it runs.
# ---------------------------------------------------------------------------

@dataclass
class ProbeRecord:
    """Record of a single probe execution."""
    probe: str                          # e.g. "drivecheck.probes.smartctl_telemetry"
    captured_at: datetime = field(default_factory=clock.now)
    success: bool = True
    errors: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# DriveSnapshot
# Point-in-time capture of a single collector poll. Persisted to SQLite for
# historical trend queries. One snapshot per poll per drive.
# ---------------------------------------------------------------------------

@dataclass
class DriveSnapshot:
    """Point-in-time capture of a drive's poll results. Persisted to SQLite."""
    telemetry: DriveTelemetry = field(default_factory=DriveTelemetry)
    health: DriveHealth = field(default_factory=DriveHealth)
    # Free-form bag for raw probe output — smartctl JSON, lsblk, vendor data, etc.
    # Anything without a first-class field lives here; the SMART tab renders it directly.
    extras: dict = field(default_factory=dict)
    probe_log: list[ProbeRecord] = field(default_factory=list)  # one entry per probe, in order


# ---------------------------------------------------------------------------
# DriveState
# Live in-memory view of a drive. Lives in the collector registry. Holds stable
# identity plus the current snapshot. Read by API endpoints; written only by
# the collector thread and probe chain.
# ---------------------------------------------------------------------------

@dataclass
class DriveState:
    """
    Live in-memory view of a drive as of the last collector poll.

    The current snapshot is built by passing a fresh DriveSnapshot through the
    telemetry probe chain each cycle; each probe receives and returns it,
    enriching it with whatever data it can provide.
    """
    # Stable identity (GUID + descriptor + traits). GUID is assigned on first
    # detection and is always present by the time a state object enters the registry.
    context: DriveContext

    traits: DriveTraits = field(default_factory=DriveTraits)
    attachment: DriveAttachment = field(default_factory=DriveAttachment)
    snapshot: DriveSnapshot = field(default_factory=DriveSnapshot)
    vitals: DriveVitals = field(default_factory=DriveVitals)

    # User-assigned label (e.g. "NAS pool #3"), persisted in drive_records.
    label: str | None = None
    # The bay the user says the drive is in (free text), persisted in drive_records.
    bay: str | None = None
    # When True, the backend rejects destructive operations on this drive.
    locked: bool = False
    # ISO timestamp of first detection, preserved across restarts.
    first_seen: str | None = None
    # When the traits probe chain last ran for this drive (discovery or the
    # traits channel): the age of everything in traits.
    traits_read_at: datetime | None = None

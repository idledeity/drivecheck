"""
sources.py — the events DriveCheck reports, and when.

The collector and the job registry call these hooks as things happen; each
one decides whether that's news and emits an Event if so. They do nothing
until install() gives them somewhere to send (app.py does, at startup), so
tests and scripts that run a collector stay silent. A hook never raises: a
bug here must not stop a SMART read or a job.

What's reported:
  health       the band (Healthy … Critical) moves; a move must hold for two
               reads in a row, except a first move down to Failing/Critical,
               so a score sitting on a band's edge doesn't flap
               the drive's overall SMART verdict fails, or passes again
  sectors      a reallocated / pending / uncorrectable count rises; pending
               going back to 0 clears it
  self_test    a failed self-test new in the drive's own log (one DriveCheck
               is running reports as its task instead)
  temperature  over the limit for TEMP_READS vitals reads in a row; clears
               TEMP_CLEAR_MARGIN °C under it
  task         a task (not a batch step) failed, was interrupted, or finished
  batch        a batch finished: one message for all its steps
  drive        a new drive appeared, a known one came back, one went away
  system       DriveCheck started (with what it resumed or interrupted); the
               smartctl it runs is older than it needs

Every condition's first value is a silent baseline (state.observe).
"""
import functools
import logging
import threading
from collections.abc import Callable
from datetime import timedelta

from database import db
from notifications import history, state
from notifications.model import Event, Severity
from settings import cfg
from system_utils import clock

logger = logging.getLogger(__name__)

# Event kinds, for channel filters and the UI.
KINDS = {
    "health": "Health and SMART verdict",
    "sectors": "Sector counts",
    "self_test": "Self-test results",
    "temperature": "Temperature",
    "task": "Tasks",
    "batch": "Batches",
    "drive": "Drives added and removed",
    "system": "DriveCheck itself (started, setup problems)",
}

_BANDS = ("Healthy", "Aging", "Degraded", "Failing", "Critical")   # analysis.health.STATUSES, best first
_URGENT_BANDS = {"Failing", "Critical"}
_BAND_SEVERITY = {"Aging": Severity.NOTICE, "Degraded": Severity.WARNING,
                  "Failing": Severity.CRITICAL, "Critical": Severity.CRITICAL}

_SECTOR_SIGNALS = {
    "reallocated": "reallocated sectors",
    "pending": "pending sectors",
    "uncorrected": "uncorrectable errors",
}
# A pending / uncorrectable count rising again this soon after its last rise is critical.
_REPEAT_RISE_WINDOW = timedelta(days=7)

TEMP_READS = 3            # vitals reads in a row (~30 s) over the limit, or back under it, to count
TEMP_CLEAR_MARGIN = 5     # °C under the limit before "back to normal"

_TEMP_TYPES = {"HDD": "hdd", "SAS": "hdd", "SSD": "ssd", "NVMe": "nvme"}

cfg.register("notifications.temp_limit",
    default=60, type="int", label="Temperature limit",
    section="Notifications", description="°C. A drive this hot for about 30 seconds is reported.",
    tooltip="Applies to drives whose type has no limit of its own below. It clears once the drive "
            f"is {TEMP_CLEAR_MARGIN} °C under the limit.",
    min=30, max=100, restart_required=False,
)
for _type, _label, _default in (("hdd", "HDD and SAS", 55), ("ssd", "SSD", 70), ("nvme", "NVMe", 75)):
    cfg.register(f"notifications.temp_limit_{_type}",
        default=_default, type="int", label=f"Temperature limit: {_label}",
        section="Notifications", description=f"°C, for {_label} drives.",
        tooltip="Drive makers rate hard drives lower than SSDs: most HDDs list 55–60 °C as their "
                "top operating temperature, SSDs 70 °C and NVMe 70–80 °C.",
        min=30, max=100, restart_required=False, none_label="Same as the general limit",
    )

cfg.register("notifications.critical_reminder_hours",
    default=0, type="int", label="Remind about criticals every",
    section="Notifications", description="Hours. While a critical condition is still current, send it again this often. 0 = off.",
    min=0, max=168, restart_required=False,
)

# --- installation -------------------------------------------------------------

_emit: Callable[[Event], object] | None = None
_drive_state: Callable[[str], object | None] = lambda guid: None
_running_job: Callable[[str], object | None] = lambda guid: None
_temp_streaks: dict[str, int] = {}      # guid -> vitals reads in a row past the line (see vitals_read)
_temp_lock = threading.Lock()


def install(emit: Callable[[Event], object],
            drive_state: Callable[[str], object | None] | None = None,
            running_job: Callable[[str], object | None] | None = None) -> None:
    """Start reporting. drive_state(guid) gives a drive's live DriveState (for
    names), running_job(guid) the Job running on it, if any."""
    global _emit, _drive_state, _running_job
    _emit = emit
    if drive_state is not None:
        _drive_state = drive_state
    if running_job is not None:
        _running_job = running_job


def active() -> bool:
    """Whether hooks report anything (install() has run)."""
    return _emit is not None


def uninstall() -> None:
    """Stop reporting (tests)."""
    global _emit, _drive_state, _running_job
    _emit = None
    _drive_state = lambda guid: None  # noqa: E731
    _running_job = lambda guid: None  # noqa: E731
    _temp_streaks.clear()


def _hook(fn):
    """No-op until installed; never raises into the collector or a job."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if _emit is None:
            return
        try:
            fn(*args, **kwargs)
        except Exception:
            logger.exception("notification source %s failed", fn.__name__)
    return wrapper


def _send(event: Event) -> None:
    _emit(event)


# --- naming drives --------------------------------------------------------------

def _drive(guid: str) -> tuple[str, dict]:
    """A drive's short name for titles, and the facts that identify it."""
    st = _drive_state(guid)
    if st is not None:
        traits = st.traits
        facts = {"guid": guid, "label": st.label, "model": traits.model, "serial": traits.serial,
                 "device": st.context.descriptor.device_name, "bay": st.bay}
    else:
        record = db.get_drive_record(guid)
        facts = {"guid": guid, "label": record["label"] if record else None,
                 "model": record["model"] if record else None,
                 "serial": record["serial"] if record else None, "device": None,
                 "bay": record["bay"] if record else None}
    serial = facts["serial"]
    name = facts["label"] or " ".join(
        p for p in (facts["model"], f"…{serial[-6:]}" if serial else None) if p
    ) or facts["device"] or guid[:8]
    return name, facts


def _drive_line(facts: dict) -> str:
    parts = [facts["model"] or "Unknown model"]
    if facts["serial"]:
        parts.append(f"serial {facts['serial']}")
    if facts["device"]:
        parts.append(facts["device"])
    if facts["bay"]:
        parts.append(f"bay {facts['bay']}")
    line = ", ".join(parts)
    return f"Drive: {facts['label']} ({line})" if facts["label"] else f"Drive: {line}"


def _drive_event(guid: str, kind: str, severity: Severity, title: str, lines: list[str],
                 key: str | None = None, facts: dict | None = None, resolves: bool = False) -> Event:
    name, drive_facts = _drive(guid)
    return Event(kind=kind, severity=severity, title=f"{name}: {title}",
                 body="\n".join([*lines, _drive_line(drive_facts)]), drive_guid=guid, key=key,
                 facts={"drive": drive_facts, **(facts or {})}, resolves=resolves)


# --- SMART reads (collector) -----------------------------------------------------

@_hook
def drive_read(guid: str, signals, health) -> None:
    """After every SMART read (attribute or full): signals are its DCSignals,
    health its DriveHealth."""
    _health_band(guid, health)
    _verdict(guid, signals.smart_passed)
    for signal, label in _SECTOR_SIGNALS.items():
        _sector_count(guid, signal, label, getattr(signals, signal))


def _worst_factor(health) -> str | None:
    start = next((f for f in health.factors if f.get("role") == "start"), None)
    return f"Worst factor: {start['label']} — {start['value']}" if start else None


def _health_band(guid: str, health) -> None:
    band = health.health_status
    if band not in _BANDS:
        return  # Unrated: no score this read says nothing about the band
    key, pending_key = f"health_band:{guid}", f"health_band_pending:{guid}"
    confirmed = state.get(key)
    if confirmed is state.MISSING:
        state.put(key, band)
        return
    if band == confirmed:
        state.put(pending_key, None)
        return
    worse = _BANDS.index(band) > _BANDS.index(confirmed)
    urgent = worse and band in _URGENT_BANDS and confirmed not in _URGENT_BANDS
    if not urgent and state.get(pending_key, None) != band:
        state.put(pending_key, band)  # wait for the next read to agree
        return
    state.put(key, band)
    state.put(pending_key, None)
    score = health.health_pct
    lines = [f"Health went from {confirmed} to {band} (score {score})."]
    if (worst := _worst_factor(health)) is not None:
        lines.append(worst)
    facts = {"band": band, "previous": confirmed, "score": score}
    if worse:
        _send(_drive_event(guid, "health", _BAND_SEVERITY[band], f"health {band} ({score})",
                           lines, key=key, facts=facts))
    else:
        healthy = band == "Healthy"
        _send(_drive_event(guid, "health", Severity.INFO,
                           f"health back to {band} ({score})" if healthy else f"health improved to {band} ({score})",
                           lines, key=key, facts=facts, resolves=healthy))


def _verdict(guid: str, passed: bool | None) -> None:
    if passed is None:
        return
    key = f"smart_verdict:{guid}"
    seen = state.observe(key, passed)
    if not seen.changed:
        return
    if not passed:
        _send(_drive_event(guid, "health", Severity.CRITICAL, "SMART overall health check FAILED",
                           ["The drive reports that it is failing. Copy off anything you need from it now."],
                           key=key, facts={"passed": False}))
    else:
        _send(_drive_event(guid, "health", Severity.INFO, "SMART overall health check passes again",
                           ["The drive no longer reports itself as failing."],
                           key=key, facts={"passed": True}, resolves=True))


def _sector_count(guid: str, signal: str, label: str, value) -> None:
    if value is None:
        return
    value = int(value)
    key = f"{signal}:{guid}"
    stored = state.get(key)
    if stored is state.MISSING:
        state.put(key, {"value": value, "rose_at": None})
        return
    previous, rose_at = stored["value"], stored.get("rose_at")
    if value == previous:
        return
    now = clock.now()
    if value < previous:
        state.put(key, {"value": value, "rose_at": rose_at})
        if signal == "pending" and value == 0:
            _send(_drive_event(guid, "sectors", Severity.INFO, f"{label} cleared ({previous} → 0)",
                               ["The drive remapped or rewrote its pending sectors."],
                               key=key, facts={"signal": signal, "value": 0, "previous": previous},
                               resolves=True))
        # Other drops are counter resets (a refurbished drive): nothing to say.
        return
    state.put(key, {"value": value, "rose_at": clock.iso(now)})
    again = (signal in ("pending", "uncorrected") and rose_at is not None
             and now - clock.parse(rose_at) <= _REPEAT_RISE_WINDOW)
    lines = [f"{label.capitalize()} rose from {previous} to {value} (+{value - previous})."]
    if again:
        lines.append(f"It also rose on {clock.parse(rose_at):%Y-%m-%d} (UTC): the drive is still finding bad sectors.")
    _send(_drive_event(guid, "sectors", Severity.CRITICAL if again else Severity.WARNING,
                       f"{label} {previous} → {value}", lines, key=key,
                       facts={"signal": signal, "value": value, "previous": previous}))


@_hook
def self_tests_recorded(guid: str, new_entries: list[dict]) -> None:
    """After a full read stored its self-test log: new_entries are the ones
    not seen before (db.record_self_tests)."""
    first = state.observe(f"self_test_log:{guid}", True).first
    if first or not new_entries:
        return  # a drive's existing log is its baseline, failures and all
    job = _running_job(guid)
    if job is not None and getattr(job, "category", None) == "Test":
        return  # DriveCheck's own test: its task result says it
    for e in new_entries:
        if e.get("drive_report") != "failed":
            continue
        lines = [f"{e['type']}: {e['result']}, at {e['power_on_hours']} power-on hours."]
        if e.get("lba_first_failure") is not None:
            lines.append(f"First failing block (LBA): {e['lba_first_failure']}")
        _send(_drive_event(guid, "self_test", Severity.WARNING, f"self-test failed ({e['type']})", lines,
                           facts={"entry": e}))


# --- vitals (collector) --------------------------------------------------------

def temp_limit(drive_type: str | None) -> int:
    """The temperature limit for a drive of this type (DriveType value)."""
    per_type = _TEMP_TYPES.get(drive_type or "")
    if per_type is not None and (limit := cfg.get(f"notifications.temp_limit_{per_type}")) is not None:
        return limit
    return cfg.get("notifications.temp_limit")


@_hook
def vitals_read(guid: str, temp: int | None, drive_type: str | None) -> None:
    """After every vitals read (every ~10 s)."""
    if temp is None:
        return
    key = f"temp_over:{guid}"
    limit = temp_limit(drive_type)
    over = state.get(key)
    if over is state.MISSING:
        state.put(key, temp >= limit)
        return
    crossing = temp <= limit - TEMP_CLEAR_MARGIN if over else temp >= limit
    with _temp_lock:
        streak = _temp_streaks[guid] = _temp_streaks.get(guid, 0) + 1 if crossing else 0
        if streak < TEMP_READS:
            return
        _temp_streaks[guid] = 0
    state.put(key, not over)
    facts = {"temp": temp, "limit": limit}
    if not over:
        _send(_drive_event(guid, "temperature", Severity.WARNING, f"temperature {temp} °C (limit {limit} °C)",
                           [f"The drive has been at or over {limit} °C for about {TEMP_READS * 10} seconds.",
                            "Check its cooling: airflow, fans, a blocked filter."],
                           key=key, facts=facts))
    else:
        _send(_drive_event(guid, "temperature", Severity.INFO, f"temperature back to {temp} °C",
                           [f"Back under {limit - TEMP_CLEAR_MARGIN} °C."], key=key, facts=facts, resolves=True))


# --- drives coming and going (collector) -----------------------------------------

@_hook
def drive_registered(guid: str, known_before: bool) -> None:
    """A drive was added to the registry: found by a scan, or at startup.
    known_before: it had a drive record already (seen in an earlier run)."""
    key = f"present:{guid}"
    seen = state.observe(key, True)
    if seen.first:
        if not known_before:
            _send(_drive_event(guid, "drive", Severity.NOTICE, "new drive found",
                               ["DriveCheck hasn't seen this drive before."], key=key, resolves=True))
        return
    if seen.changed:
        _send(_drive_event(guid, "drive", Severity.NOTICE, "drive is back",
                           ["The drive is connected again."], key=key, resolves=True))


@_hook
def drives_present(guids: set[str]) -> None:
    """After a successful scan: guids are every drive now registered. A drive
    present before and missing now went away (also while DriveCheck was down)."""
    for key, present in state.with_prefix("present:").items():
        guid = key.removeprefix("present:")
        if not present or guid in guids:
            continue
        state.put(key, False)
        job = _running_job(guid)
        if job is not None:
            _send(_drive_event(guid, "drive", Severity.CRITICAL, "drive went away during a task",
                               [f"It disappeared while {_operation_name(job)} was running on it."], key=key))
        else:
            _send(_drive_event(guid, "drive", Severity.NOTICE, "drive removed",
                               ["The drive is no longer connected."], key=key))


# --- tasks (job registry) ----------------------------------------------------------

def _operation_name(job) -> str:
    from operations.operation_registry import OPERATIONS
    op = OPERATIONS.get(job.operation)
    return op.name if op else job.operation


def _duration(job) -> str | None:
    if job.started_at is None or job.finished_at is None:
        return None
    minutes = round((job.finished_at - job.started_at).total_seconds() / 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


@_hook
def job_finished(job) -> None:
    """A task that isn't a batch step ended."""
    status = job.status.value
    if status not in ("completed", "failed", "interrupted"):
        return  # cancelled: someone chose that
    name = _operation_name(job)
    lines = []
    if (took := _duration(job)) is not None:
        lines.append(f"Ran for {took}.")
    if job.error:
        lines.append(f"Error: {job.error}")
    facts = {"job_id": job.id, "operation": job.operation, "status": status, "error": job.error}
    if status == "completed":
        _send(_drive_event(job.drive_guid, "task", Severity.NOTICE, f"{name} finished", lines, facts=facts))
    else:
        _send(_drive_event(job.drive_guid, "task", Severity.WARNING, f"{name} {status}", lines, facts=facts))


@_hook
def batch_finished(batch, steps: list) -> None:
    """Every step of a batch has ended. steps in step order."""
    from recipes.recipe_registry import RECIPES
    recipe = RECIPES.get(batch.recipe)
    name = recipe.name if recipe else batch.recipe
    statuses = [s.status.value for s in steps]
    failed = next((s for s in steps if s.status.value in ("failed", "interrupted")), None)
    if failed is None and "cancelled" in statuses:
        return  # someone cancelled it
    facts = {"batch_id": batch.id, "recipe": batch.recipe, "steps": statuses}
    if failed is None:
        _send(_drive_event(batch.drive_guid, "batch", Severity.NOTICE, f"{name} finished",
                           [f"All {len(steps)} steps completed."], facts=facts))
        return
    lines = [f"Step {failed.batch_step + 1} ({_operation_name(failed)}) {failed.status.value}."]
    if failed.error:
        lines.append(f"Error: {failed.error}")
    skipped = statuses.count("skipped")
    if skipped:
        lines.append(f"{skipped} later step{'s' if skipped != 1 else ''} skipped.")
    _send(_drive_event(batch.drive_guid, "batch", Severity.WARNING,
                       f"{name} failed at step {failed.batch_step + 1}", lines, facts=facts))


# --- DriveCheck itself ---------------------------------------------------------------

@_hook
def backend_started(resumed: int, requeued: int, interrupted: int) -> None:
    """DriveCheck started; counts are from job recovery."""
    parts = [f"{n} {what}" for n, what in ((resumed, "running task(s) resumed"),
                                           (requeued, "queued task(s) kept"),
                                           (interrupted, "task(s) interrupted")) if n]
    # Info only: an interrupted task is reported as itself (job_finished / batch_finished).
    _send(Event(kind="system", severity=Severity.INFO,
                title="DriveCheck started" + (f": {interrupted} task(s) interrupted" if interrupted else ""),
                body=("; ".join(parts) + ".") if parts else "No tasks were running.",
                facts={"resumed": resumed, "requeued": requeued, "interrupted": interrupted}))


@_hook
def smartctl_outdated(found: tuple[int, ...], needed: tuple[int, ...]) -> None:
    """The smartctl DriveCheck runs is older than it needs."""
    have, need = ".".join(map(str, found)), ".".join(map(str, needed))
    _send(Event(kind="system", severity=Severity.WARNING,
                title=f"smartctl {have} is too old: DriveCheck needs {need} or newer",
                body=(f"smartctl {have}'s JSON output leaves out SAS drives' self-test log and "
                      "several SAS health fields, so self-tests on SAS drives fail and their "
                      f"health is read from less data. Install smartmontools {need} or newer "
                      "and restart DriveCheck."),
                facts={"found": have, "needed": need}))


# --- reminders (the dispatcher's periodic job) ---------------------------------------

@_hook
def send_reminders() -> None:
    """Re-send each critical condition still current, every
    notifications.critical_reminder_hours. A reminder is keyless (it
    doesn't close the original) and repeats the original's text."""
    hours = cfg.get("notifications.critical_reminder_hours") or 0
    if hours <= 0:
        return
    now = clock.now()
    for nid in db.get_open_criticals():
        key = f"reminder:{nid}"
        last = state.get(key, None)
        original = history.get(nid)
        if original is None:
            continue
        since = clock.parse(last if last else original.created_at)
        if now - since < timedelta(hours=hours):
            continue
        state.put(key, clock.iso(now))
        first = clock.parse(original.created_at).strftime("%Y-%m-%d %H:%M UTC")
        # "<drive>: still <what>", so the drive's name stays first (cards strip it).
        name, sep, what = original.title.partition(": ")
        title = f"{name}: still {what}" if sep and original.drive_guid else f"Still: {original.title}"
        _send(Event(kind=original.kind, severity=Severity.CRITICAL, title=title,
                    body=f"{original.body}\nFirst reported {first}; still current.",
                    drive_guid=original.drive_guid, facts={"reminder_of": nid, **original.facts}))

import atexit
import functools
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file
from werkzeug.serving import make_server
from werkzeug.utils import secure_filename
from settings import cfg, config_file
from system_utils.logging import logger as _log
from system_utils.logging import log_utils
from system_utils import auth, clock, origin_guard, tls
from drives.collector.drive_collector import Collector
from drives.collector import probe_registry
from drives.tools import smartctl
from operations import job_logs
from operations.estimate import DriveFacts, PastRun
from operations.operation import ParamError, validate_params
from operations.operation_registry import OPERATIONS, discover as discover_operations
from recipes.recipe import Check, RecipeError
from recipes.recipe_registry import RECIPES, discover as discover_recipes
from jobs.job_registry import JobRegistry
from jobs.job_models import JobStatus
from jobs.queue_estimate import QueuedJob, estimate_starts
from analysis.health import score_signals
from analysis.stored_facts import many_signal_histories, signal_history, snapshot_extras
from analysis.drive_history import RANGES as HISTORY_RANGES, build_history
from analysis.smart_attributes import judge_report
from analysis.smart_detail import build_smart_detail
from analysis.smart_delta import compare_signals, compare_span
from analysis.self_tests import build_self_tests, recent_hours
from analysis.drive_info import build_drive_info
from analysis.storage_membership import storage_view
from drives.storage_guard import check_destructive
from drives.storage_stack import reread_partitions
from drives.bay_leds import LEDS as BAY_LEDS, BayLedError, BayLedMonitor
from drives.connection import bay_facts, connection_facts
from drives.locate import LocateError, Locator
from drives.removed_drives import RemovedDrives
from drives.spindown import SpinDown, SpinDownError
from database import db
from notifications import Dispatcher, Severity
from notifications.dispatcher import GATHER_SECONDS
from notifications import history as notify_history
from notifications import sources as notify_sources
from notifications import channels as notify_channels
from notifications.channels import store as channel_store
from settings import user_settings

cfg.register("server.host",
    default="127.0.0.1", type="str", label="Host",
    section="Server", description="Address the Flask server binds to.",
    restart_required=True,
)
cfg.register("server.port",
    default=4343, type="int", label="Port",
    section="Server", description="Port the Flask server listens on.",
    min=1, max=65535, restart_required=True,
)
cfg.register("server.debug",
    default=False, type="bool", label="Debug mode",
    section="Server", description="Enable Flask debug mode.",
    restart_required=True,
)

_CONFIG_PATH = config_file.path()  # config.local.yaml if present; see config_file.py

# Logging has to work *before* cfg.load() runs (load() itself logs), so it's
# configured from a direct peek at the file rather than cfg.get().
_log.setup_from_config(_CONFIG_PATH)

logger = logging.getLogger(__name__)
logger.info("drivecheck starting...")

_server = None  # set in __main__ before serve_forever(); used by _restart_process

cfg.load(_CONFIG_PATH)
cfg.apply_live()
discover_operations()
discover_recipes()  # after operations: recipes name them
probe_registry.discover()

collector = Collector.from_config()


def _reread_partitions(context) -> None:
    """After a destructive job: the kernel re-reads the drive's partition table."""
    if context.block_device_path:
        reread_partitions(context.block_device_path)

job_registry = JobRegistry.from_config(
    get_context=collector.get_drive_context,
    capture_smart=collector.capture_smart,
    is_locked=collector.is_drive_locked,
    storage_refusal=lambda context, ack: check_destructive(context, ack).refusal,
    after_destructive=_reread_partitions,
)
locator = Locator()
# Owns every bay LED read and write (SES commands); requests read its cache.
bay_led_monitor = BayLedMonitor.from_config()
removed_drives = RemovedDrives(describe=lambda state: _drives_json([state])[0])
collector.on_scanned = removed_drives.scanned
spin_down = SpinDown(
    reserve=job_registry.reserve,
    release=job_registry.release,
    in_use=lambda context: (check.refusal if (check := check_destructive(context)).in_use else None),
    removed=removed_drives,
)
notifier = Dispatcher(
    channels=notify_channels.active,
    group_seconds=lambda: cfg.get("notifications.group_seconds"),
    gather_seconds=GATHER_SECONDS,
    repeat_hours=lambda: cfg.get("notifications.repeat_hours"),
    periodic=lambda: notify_sources.send_reminders(),
)


def _drive_state(guid: str):
    return next((s for s in collector.get_drive_states() if s.context.guid == guid), None)

app = Flask(__name__)
# Generous for a single probe file plus multipart overhead — no other
# endpoint needs a request body anywhere near this size. Flask returns 413
# automatically for anything larger, before the body is even fully read.
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024
# Refuse POST/PUT/PATCH/DELETE from other sites' pages. JSON routes also use
# request.get_json() without force=True, so a body that isn't
# application/json gets a 415 instead of being parsed anyway.
origin_guard.install(app)
# Every other /api route needs a signed-in session; adds /api/auth/*. Over
# HTTPS the session cookie is marked Secure, so it never travels unencrypted.
auth.install(app, secure_cookie=tls.enabled())


@app.errorhandler(415)
def _unsupported_media_type(_e):
    return jsonify({"error": "request body must be JSON (Content-Type: application/json)"}), 415


def _health_json(health) -> dict:
    return {
        "health_pct": health.health_pct,
        "health_status": health.health_status,
        "factors": health.factors,
        "floor": health.floor,
    }


def _with_judgements(snapshot: dict | None, report: dict | None = None, guid: str | None = None,
                     captured_at: str | None = None, history: dict | None = None) -> dict | None:
    """A stored snapshot summary plus what its signals mean: per-signal
    ok/warn/crit flags and the health score with its factors. Derived when
    served, never stored, so every snapshot is judged by the current rules.
    Replaces any health stored by older versions. report: the raw report the
    signals came from, for the drive's own statements in it; when not given,
    the one snapshot_id points at (if still kept) is looked up. guid: the
    drive's, so the score sees the drive's signal history up to the read
    (when it was read: captured_at, else the snapshot's own); history: that
    history already fetched (_job_histories), else it's looked up."""
    if not snapshot or "signals" not in snapshot:
        return snapshot
    if report is None:
        report = snapshot_extras(snapshot.get("snapshot_id"), snapshot.get("captured_at"))
    at = captured_at or snapshot.get("captured_at")
    at = clock.parse(at) if guid and at else None
    if at and history is None:
        history = signal_history([guid], at)[guid]
    health = score_signals(snapshot["signals"], report, at, history)
    return {**snapshot, "signal_flags": health.signal_flags, "health": _health_json(health)}


def _smart_summary(before: dict | None, after: dict | None, guid: str | None,
                   history: dict | None = None) -> dict:
    """A job's condensed before/after SMART summaries plus their comparison.
    The full reports are fetched separately via GET /api/jobs/<id>/smart.
    history: the drive's signal history, if already fetched (_job_histories)."""
    return {
        "before": _with_judgements(before, guid=guid, history=history),
        "after": _with_judgements(after, guid=guid, history=history),
        "comparison": compare_signals((before or {}).get("signals"), (after or {}).get("signals")),
    }


def _job_summary(operation: str, status: str, result: dict | None) -> str | None:
    """The operation's one-line outcome for a completed job (see OperationBase.summarize).
    None for other statuses — the UI shows the error or status there instead."""
    op_cls = OPERATIONS.get(operation)
    if op_cls is None or status != JobStatus.COMPLETED.value or not result:
        return None
    try:
        return op_cls.summarize(result)
    except Exception:
        # Typically a result stored by an older version of the operation. Catch
        # everything: one unreadable row must not fail the whole jobs/history list.
        logger.warning("could not summarize %s result %r", operation, result, exc_info=True)
        return None


def _job_settings(operation: str, params: dict) -> list[dict]:
    """A job's params as {name, label, value}, labelled like the Run Task form
    (label None if the operation or param is no longer known)."""
    op_cls = OPERATIONS.get(operation)
    labels = {p.name: p.label for p in op_cls.params} if op_cls else {}
    return [{"name": k, "label": labels.get(k), "value": v} for k, v in params.items()]


def _job_logs(job_id: str, summary_log: str | None) -> dict:
    """Which of a job's logs exist, with their sizes (GET /api/jobs/<id>/logs/<kind>).
    The summary's text is included too, for showing inline: it is small (see
    job_logs.SUMMARY_MAX_BYTES), unlike the raw log."""
    return {
        "raw": job_logs.raw_log_info(job_id),
        "summary": (
            {"size": len(summary_log.encode("utf-8")), "text": summary_log} if summary_log is not None else None
        ),
    }


def _step_check(check: dict | None) -> dict | None:
    """A step's stored check with a readable description, or None."""
    if check is None:
        return None
    try:
        description = Check.from_dict(check).describe()
    except Exception:
        # A kind no longer registered (e.g. a debug recipe's, debug now off).
        description = check.get("kind")
    return {**check, "description": description}


def _batch_info(batch_id: str | None, step: int | None, batches: dict) -> dict | None:
    """The batch a job is a step of, for grouping it in the UI, or None for a
    standalone job. batches: _batches_for() the jobs being served."""
    if batch_id is None:
        return None
    batch, smart = batches.get(batch_id, (None, None))
    recipe_cls = RECIPES.get(batch.recipe) if batch else None
    return {
        "id": batch_id,
        "step": step,
        "recipe": batch.recipe if batch else None,
        "recipe_name": recipe_cls.name if recipe_cls else (batch.recipe if batch else None),
        "params": batch.params if batch else None,
        "stop_on_failure": batch.stop_on_failure if batch else None,
        # SMART across the steps run so far (see compare_span), the same on every step.
        "smart": smart,
    }


def _batches_for(batch_ids) -> dict:
    """{batch id: (Batch, its SMART comparison so far)} for these jobs' batches."""
    ids = sorted({b for b in batch_ids if b is not None})
    batches = db.get_batches(ids)
    steps = db.get_batch_step_snapshots(ids)
    return {bid: (batch, compare_span(steps.get(bid, []))) for bid, batch in batches.items()}


def _job_histories(jobs: list[tuple[str, dict | None, dict | None]]) -> dict[str, dict]:
    """The signal history of each drive with a stored SMART summary among
    (drive guid, smart_before, smart_after), fetched once per drive for a
    list of jobs rather than per summary."""
    return many_signal_histories([
        (guid, clock.parse(summary["captured_at"]))
        for guid, *summaries in jobs for summary in summaries
        if summary and "signals" in summary and summary.get("captured_at")])


def _job_to_dict(job, batches: dict | None = None, histories: dict | None = None):
    if batches is None:
        batches = _batches_for([job.batch_id])
    progress = job_registry.get_progress(job.id) if job.status == JobStatus.RUNNING else None
    return {
        "id": job.id,
        "drive_guid": job.drive_guid,
        "operation": job.operation,
        "operation_name": OPERATIONS[job.operation].name,
        "category": job.category,
        "params": job.params,
        "status": job.status.value,
        # expected_seconds only feeds the registry's ETA estimate; not part of the API.
        "progress": ({"percent": progress.percent, "message": progress.message, "eta_seconds": progress.eta_seconds}
                     if progress else {"percent": None, "message": None, "eta_seconds": None}),
        "result": job.result,
        "summary": _job_summary(job.operation, job.status.value, job.result),
        "settings": _job_settings(job.operation, job.params),
        "error": job.error,
        "created_at": clock.iso(job.created_at),
        "started_at": clock.iso(job.started_at) if job.started_at else None,
        "finished_at": clock.iso(job.finished_at) if job.finished_at else None,
        "smart": _smart_summary(job.smart_before, job.smart_after, job.drive_guid,
                                (histories or {}).get(job.drive_guid)),
        "logs": _job_logs(job.id, job.summary_log),
        "queue_position": job.queue_position,
        # When a queued job should start, and how long it should then run;
        # only GET /api/jobs works them out.
        "estimated_start": None,
        "estimated_seconds": None,
        "batch": _batch_info(job.batch_id, job.batch_step, batches),
        "step_check": _step_check(job.step_check),
        # Storage finding keys the user confirmed erasing (destructive jobs only).
        "storage_ack": job.storage_ack,
    }


def _stale_after() -> dict:
    """How old (seconds) each kind of reading may get before the UI marks it
    overdue: vitals a few ticks late (the collector stalled or the drive went
    away), SMART values past two full-read intervals (reads are failing). The
    attribute read only runs while a drive is busy, so an idle drive's SMART
    values are legitimately up to one full-read interval old."""
    return {
        "vitals": max(60, 3 * cfg.get("collector.poll_intervals.vitals")),
        "smart": 2 * cfg.get("collector.poll_intervals.snapshot"),
    }


def _self_test_coverage(rows: list[dict], power_on_hours, recent: dict, latest_read_at: str | None) -> dict:
    view = build_self_tests(rows, power_on_hours, recent, latest_read_at)
    return {k: view[k] for k in ("latest", "hours_reset", "log_seen_at", "log_missing")}


@app.route("/api/drives")
def drives():
    """Every drive, then the recently removed ones as last seen, each with a
    "removed" entry (drives.removed_drives.served). A drive is never in both."""
    collector.wait_for_scan()
    states = collector.get_drive_states()
    removed = removed_drives.served({s.context.guid for s in states})
    # Just spun down: registered until the next scan, but no longer there.
    away = {d["guid"] for d in removed}
    return jsonify(_drives_json([s for s in states if s.context.guid not in away]) + removed)


def _drives_json(states: list) -> list[dict]:
    stale_after = _stale_after()
    self_tests = db.get_self_tests([s.context.guid for s in states])
    recent = recent_hours()
    result = []
    for state in states:
        ctx = state.context
        traits = state.traits
        signals = state.snapshot.telemetry.signals
        health = state.snapshot.health
        polled_at = state.snapshot.telemetry.last_polled_at
        vitals = state.vitals
        result.append({
            "guid": ctx.guid,
            "device": ctx.descriptor.device_name,
            "info_name": ctx.descriptor.info_name,
            # What dd/badblocks/shred target (e.g. /dev/sdb); None if unresolved.
            "block_device": ctx.block_device_path,
            "serial": traits.serial,
            "manufacturer": traits.manufacturer,
            "manufacturer_short": traits.manufacturer_short,
            "white_label": traits.white_label,
            "model": traits.model,
            "capacity_bytes": traits.capacity_bytes,
            "drive_type": traits.drive_type.value if traits.drive_type else None,
            "form_factor": traits.form_factor,
            "rpm": traits.rpm,
            "bus": traits.bus,
            "power_on_hours": signals.power_on_hours,
            # Hours a reset of the drive's counter took away (DCSignals.reset_hours).
            "reset_hours": signals.reset_hours,
            "temp": signals.temp,
            "reallocated": signals.reallocated,
            "pending": signals.pending,
            "uncorrected": signals.uncorrected,
            "reported_uncorrect": signals.reported_uncorrect,
            "crc_errors": signals.crc_errors,
            "load_unload_cycles": signals.load_unload_cycles,
            "smart_passed": signals.smart_passed,
            "link_errors": signals.link_errors,
            "data_written": signals.data_written,
            "data_read": signals.data_read,
            "health_pct": health.health_pct,
            "health_status": health.health_status,
            "signal_flags": health.signal_flags,
            "health_factors": health.factors,
            "health_floor": health.floor,
            "last_polled_at": clock.iso(polled_at) if polled_at else None,
            "last_full_read_at": collector.last_full_read_at(ctx.guid),
            # Coverage, not health: the latest finished self-test of each kind
            # seen in the drive's log, kept past its rollover (analysis.self_tests).
            "self_test_coverage": _self_test_coverage(
                self_tests[ctx.guid], signals.power_on_hours, recent, collector.last_full_read_at(ctx.guid)),
            "stale_after_s": stale_after,
            "is_mounted": state.attachment.is_mounted,
            # Array/pool membership and in-use findings, judged from the vitals
            # poll's storage facts (analysis.storage_membership).
            "storage": storage_view(state.attachment.storage, bool(cfg.get("jobs.protect_array_members"))),
            "label": state.label,
            "bay": state.bay,
            "locked": state.locked,
            "locate": _locate_status(ctx.guid),
            # The bay's own locate/fault LEDs (SES), None outside an enclosure slot.
            "bay_leds": bay_led_monitor.leds_for(ctx.block_device),
            "first_seen": state.first_seen,
            "vitals": {
                "temp": vitals.temp,
                "temp_source": vitals.temp_source,
                "captured_at": clock.iso(vitals.captured_at) if vitals.captured_at else None,
                "io": {
                    "read_iops": vitals.io.read_iops,
                    "write_iops": vitals.io.write_iops,
                    "read_bytes_per_sec": vitals.io.read_bytes_per_sec,
                    "write_bytes_per_sec": vitals.io.write_bytes_per_sec,
                    "busy_pct": vitals.io.busy_pct,
                },
            },
        })
    return result


def _locate_status(guid: str) -> dict | None:
    """The drive's locate run (drives.locate), with the server's time so the
    UI can blink in step even when the browser's clock is off."""
    status = locator.status(guid)
    return {**status, "now": clock.now_iso()} if status else None


# Tasks that read or write the drive from the host: its activity light is
# already lit, and a secure erase must not be read under. Self-tests run
# inside the drive, so locating one mid-test still works.
_HOST_IO_CATEGORIES = {"Scan", "Maintenance"}


def _host_io_task(guid: str) -> str | None:
    """The name of a running task doing host I/O on the drive, or None."""
    for job in job_registry.list_jobs():
        if job.drive_guid == guid and job.status == JobStatus.RUNNING and job.category in _HOST_IO_CATEGORIES:
            op_cls = OPERATIONS.get(job.operation)
            return op_cls.name if op_cls else job.operation
    return None


@app.route("/api/drives/<guid>/locate", methods=["POST"])
def locate_drive(guid):
    """Blink a drive's activity light by reading it in bursts ({"action":
    "start"} or "stop"); the drive's locate status. 409 when it can't start
    (no block device, busy with a host-I/O task, can't be opened)."""
    body = request.get_json() or {}
    action = body.get("action")
    if action not in ("start", "stop"):
        return jsonify({"error": "'action' must be 'start' or 'stop'"}), 400
    state = next((s for s in collector.get_drive_states() if s.context.guid == guid), None)
    if state is None:
        return jsonify({"error": "unknown drive"}), 404
    if action == "stop":
        locator.stop(guid)
    else:
        try:
            locator.start(guid, state.context.block_device_path, busy=lambda: _host_io_task(guid))
        except LocateError as e:
            return jsonify({"error": str(e)}), 409
    return jsonify({"guid": guid, "locate": _locate_status(guid)})


@app.route("/api/drives/<guid>/bay-led", methods=["POST"])
def set_drive_bay_led(guid):
    """Turn the bay's locate or fault LED on or off ({"led": "locate" |
    "fault", "on": bool}); the bay's LEDs after. 409 when the drive has no
    bay LED, drivecheck may not set it, or the enclosure refuses."""
    body = request.get_json() or {}
    led, on = body.get("led"), body.get("on")
    if led not in BAY_LEDS or not isinstance(on, bool):
        return jsonify({"error": "'led' must be 'locate' or 'fault' and 'on' a boolean"}), 400
    state = next((s for s in collector.get_drive_states() if s.context.guid == guid), None)
    if state is None:
        return jsonify({"error": "unknown drive"}), 404
    try:
        leds = bay_led_monitor.set_led(state.context.block_device, led, on)
    except BayLedError as e:
        return jsonify({"error": str(e)}), 409
    return jsonify({"guid": guid, "bay_leds": leds})


@app.route("/api/drives/<guid>/spin-down", methods=["POST"])
def spin_down_drive(guid):
    """Stop an idle drive and detach it from the system so it can be pulled;
    /api/drives then lists it as removed. Returns once that's done (several
    seconds). 409 when the drive has tasks, is in use, or it fails."""
    state = _drive_state(guid)
    if state is None:
        return jsonify({"error": "unknown drive"}), 404
    locator.stop(guid)
    try:
        spin_down.stop(state)
    except SpinDownError as e:
        return jsonify({"error": str(e)}), 409
    return jsonify({"guid": guid})


@app.route("/api/removed-drives/<guid>/restore", methods=["POST"])
def restore_removed_drive(guid):
    """Bring a spun-down drive back without pulling it."""
    try:
        spin_down.restore(guid)
    except SpinDownError as e:
        return jsonify({"error": str(e)}), 409
    return jsonify({"guid": guid})


@app.route("/api/removed-drives/<guid>", methods=["DELETE"])
def dismiss_removed_drive(guid):
    """Forget a removed drive: its phantom card goes."""
    removed_drives.dismiss(guid)
    return jsonify({"guid": guid})


@app.route("/api/bay-leds")
def list_bay_leds():
    """Every SES enclosure's bays and their LEDs, from the monitor's cache,
    whatever drive (or none) is in each: {"enclosures": [{name, label,
    status, error, slots: [{element, slot, device, locate, fault, writable,
    status}]}]}."""
    return jsonify({"enclosures": bay_led_monitor.enclosures()})


@app.route("/api/bay-leds/<enclosure>/<path:element>", methods=["POST"])
def set_slot_bay_led(enclosure, element):
    """Turn a bay's locate or fault LED on or off by enclosure and element
    ({"led", "on"}), for a bay with no drive or one whose drive isn't linked
    to it; the slot after. 409 as for a drive's bay LED."""
    body = request.get_json() or {}
    led, on = body.get("led"), body.get("on")
    if led not in BAY_LEDS or not isinstance(on, bool):
        return jsonify({"error": "'led' must be 'locate' or 'fault' and 'on' a boolean"}), 400
    try:
        slot = bay_led_monitor.set_slot_led(enclosure, element, led, on)
    except BayLedError as e:
        return jsonify({"error": str(e)}), 409
    return jsonify({"enclosure": enclosure, "slot": slot})


@app.route("/api/drives/<guid>", methods=["PATCH"])
def patch_drive(guid):
    body = request.get_json() or {}
    if not isinstance(body, dict) or not {"label", "locked", "bay"} & body.keys():
        return jsonify({"error": "missing 'label', 'bay' or 'locked'"}), 400

    result = {"guid": guid}

    if "bay" in body:
        bay = body["bay"]
        if bay is not None and not isinstance(bay, str):
            return jsonify({"error": "'bay' must be a string or null"}), 400
        if isinstance(bay, str):
            bay = bay.strip()[:64] or None
        if not collector.set_drive_bay(guid, bay):
            return jsonify({"error": "unknown drive"}), 404
        result["bay"] = bay

    if "label" in body:
        label = body["label"]
        if label is not None and not isinstance(label, str):
            return jsonify({"error": "'label' must be a string or null"}), 400
        if isinstance(label, str):
            label = label.strip() or None
        if not collector.set_drive_label(guid, label):
            return jsonify({"error": "unknown drive"}), 404
        result["label"] = label

    if "locked" in body:
        locked = body["locked"]
        if not isinstance(locked, bool):
            return jsonify({"error": "'locked' must be a boolean"}), 400
        if not collector.set_drive_locked(guid, locked):
            return jsonify({"error": "unknown drive"}), 404
        result["locked"] = locked

    return jsonify(result)


@app.route("/api/drives/history")
def drives_history():
    """Chart history for one or more drives: guids (comma-separated, required),
    range (one of HISTORY_RANGES, default 24h). See analysis.drive_history."""
    guids = list(dict.fromkeys(_csv_arg("guids") or []))
    if not guids:
        return jsonify({"error": "'guids' must list at least one drive"}), 400
    range_key = request.args.get("range", "24h")
    if range_key not in HISTORY_RANGES:
        return jsonify({"error": f"'range' must be one of {', '.join(HISTORY_RANGES)}"}), 400

    def describe_job(row):
        op_cls = OPERATIONS.get(row["operation"])
        return {
            "operation_name": op_cls.name if op_cls else row["operation"],
            "summary": _job_summary(row["operation"], row["status"], _json_or_none(row["result_json"])),
            "error": row["error"],
        }

    return jsonify(build_history(guids, range_key, describe_job=describe_job))


@app.route("/api/drives/info")
def drives_info():
    """Physical attributes of one or more drives (guids, comma-separated,
    required): identity, media, interface and connection, grouped, each group
    with the time its values were read. See analysis.drive_info."""
    guids = list(dict.fromkeys(_csv_arg("guids") or []))
    if not guids:
        return jsonify({"error": "'guids' must list at least one drive"}), 400
    states = {s.context.guid: s for s in collector.get_drive_states()}
    unknown = [g for g in guids if g not in states]
    if unknown:
        return jsonify({"error": f"unknown drive(s): {', '.join(unknown)}"}), 404

    now = clock.now_iso()
    result = {}
    for guid in guids:
        state = states[guid]
        row = db.get_latest_raw_snapshot(guid)
        full = (_json_or_none(row["raw_json"]) or {}).get("smartctl") if row else None
        result[guid] = build_drive_info(
            info=state.traits.extras.get("smartctl_info"),
            info_at=clock.iso(state.traits_read_at) if state.traits_read_at else None,
            full=full,
            full_at=row["captured_at"] if row else None,
            connection=connection_facts(state.context.block_device),
            connection_at=now,
            bay=state.bay,
            bay_facts=bay_facts(state.context.block_device),
            manufacturer=state.traits.manufacturer,
            white_label=state.traits.white_label,
            block_device=state.context.block_device_path,
            descriptors=[(d.device_name, d.access_type) for d in state.attachment.descriptors],
        )
    return jsonify(result)


@app.route("/api/drives/<guid>/raw/latest")
def drive_raw_snapshot_latest(guid):
    row = db.get_latest_raw_snapshot(guid)
    if row is None:
        return jsonify(None), 404
    return jsonify({
        "captured_at": row["captured_at"],
        "probe": row["probe"],
        "raw": judge_report(json.loads(row["raw_json"]), None, *_history_at(guid, row["captured_at"])),
    })


def _history_at(guid: str, captured_at: str | None) -> tuple:
    """(read time, the drive's signal history up to it) for judging a stored
    read, or (None, None) when its time isn't known."""
    if not captured_at:
        return None, None
    at = clock.parse(captured_at)
    return at, signal_history([guid], at)[guid]


@app.route("/api/drives/<guid>/smart/detail")
def drive_smart_detail(guid):
    """The Health Report and SMART page for a drive's latest stored full
    smartctl read, as one point in time: the read's signals with their flags
    and health score, its named fields, the full attribute table / counter
    logs, the drive's self-test log, and every self-test DriveCheck has seen
    in it (self_tests, analysis.self_tests). detail is null when the read holds no
    smartctl output; signals (and flags, health) when it was stored without
    them (an older version)."""
    row = db.get_latest_raw_snapshot(guid)
    if row is None:
        return jsonify(None), 404
    report = json.loads(row["raw_json"])
    at, history = _history_at(guid, row["captured_at"])
    raw = judge_report(report, None, at, history)
    smartctl = raw.get("smartctl")
    judged = (_with_judgements({"signals": raw["signals"]}, report, guid, row["captured_at"], history)
              if raw.get("signals") else {})
    return jsonify({
        "captured_at": row["captured_at"],
        "probe": row["probe"],
        "signals": judged.get("signals"),
        "signal_flags": judged.get("signal_flags"),
        "health": judged.get("health"),
        "detail": build_smart_detail(smartctl) if smartctl else None,
        "self_test_log": raw.get("self_test_log", []),
        "self_tests": build_self_tests(
            db.get_self_tests([guid])[guid], (raw.get("signals") or {}).get("power_on_hours"),
            latest_read_at=row["captured_at"]),
    })


@app.route("/api/settings", methods=["GET"])
def get_settings():
    return jsonify(user_settings.load())


@app.route("/api/settings", methods=["PATCH"])
def patch_settings():
    updates = request.get_json()
    if not isinstance(updates, dict):
        return jsonify({"error": "body must be a JSON object"}), 400
    current = user_settings.load()
    current.update(updates)
    user_settings.save(current)
    return jsonify(current)


@app.route("/api/drives/refresh", methods=["POST"])
def drives_refresh():
    body = request.get_json(silent=True) or {}
    guids = body.get("guids")
    if not collector.trigger_poll(guids):
        return jsonify({"error": "unknown drive"}), 404
    return jsonify({"status": "ok"})


@app.route("/api/drives/scan", methods=["POST"])
def drives_scan():
    collector.trigger_scan()
    return jsonify({"status": "ok"})


@app.route("/api/operations")
def list_operations():
    guids = [g for g in request.args.get("guids", "").split(",") if g]
    contexts = [collector.get_drive_context(g) for g in guids]
    contexts = [c for c in contexts if c is not None]
    if not contexts:
        return jsonify([])

    result = []
    for key, op_cls in OPERATIONS.items():
        if all(op_cls.supports(c) for c in contexts):
            result.append({
                "key": key,
                "name": op_cls.name,
                "category": op_cls.category,
                "tool": op_cls.tool,
                "destructive": op_cls.destructive,
                "params": [asdict(p) for p in op_cls.params],
            })
    return jsonify(result)


# Completed runs of a drive an estimate looks back over (newest first).
_ESTIMATE_HISTORY_LIMIT = 200


def _drive_facts(guid: str) -> DriveFacts:
    """What operations estimate their time from, for one drive (see
    operations.estimate): its latest smartctl report and its completed runs."""
    row = db.get_latest_raw_snapshot(guid)
    smartctl = None
    if row is not None:
        try:
            smartctl = json.loads(row["raw_json"]).get("smartctl")
        except (ValueError, AttributeError):
            pass
    runs = []
    for job in db.get_job_history(guid, _ESTIMATE_HISTORY_LIMIT, statuses=[JobStatus.COMPLETED.value]):
        op_cls = OPERATIONS.get(job["operation"])
        result = _json_or_none(job["result_json"])
        if op_cls is None or not isinstance(result, dict) or not job["started_at"] or not job["finished_at"]:
            continue
        seconds = (clock.parse(job["finished_at"]) - clock.parse(job["started_at"])).total_seconds()
        runs.append(PastRun(op_cls, json.loads(job["params_json"]), result, seconds))
    return DriveFacts(smartctl, runs)


def _estimate(op_cls, context, params: dict, facts: DriveFacts) -> dict | None:
    """An operation's estimate as the API gives it, or None. An estimate that
    fails is logged and left out: it must never stop a task being offered."""
    try:
        estimate = op_cls.estimate(context, params, facts)
    except Exception:
        logger.exception("estimating %s on %s failed", op_cls.name, context.guid)
        return None
    return estimate.to_dict() if estimate else None


@app.route("/api/operations/estimate", methods=["POST"])
def estimate_operation():
    """How long an operation should take on each drive, with these params.
    Body: guids, operation, params. Each drive's estimate is null when there
    is nothing to work it out from."""
    body = request.get_json() or {}
    guids, key, params = body.get("guids"), body.get("operation"), body.get("params", {})
    if not guids or not key:
        return jsonify({"error": "missing 'guids' or 'operation'"}), 400
    if not isinstance(params, dict):
        return jsonify({"error": "'params' must be an object"}), 400
    op_cls = OPERATIONS.get(key)
    if op_cls is None:
        return jsonify({"error": "unknown operation"}), 404
    try:
        merged = validate_params(op_cls.params, params)
    except ParamError as e:
        return jsonify({"error": f"invalid parameter '{e.field}': {e.message}", "field": e.field}), 400
    drives = []
    for guid in guids:
        context = collector.get_drive_context(guid)
        estimate = None if context is None else _estimate(op_cls, context, merged, _drive_facts(guid))
        drives.append({"guid": guid, "estimate": estimate})
    return jsonify({"drives": drives})


# How long a job's estimate is reused: GET /api/jobs is polled every few
# seconds, and working one out reads the drive's report and history.
_JOB_ESTIMATE_TTL_SECONDS = 60
_job_estimates: dict[str, tuple[float, float | None]] = {}   # job id → (monotonic time, seconds)
_job_estimates_lock = threading.Lock()


def _job_estimate_seconds(job) -> float | None:
    """How long a live job should run in all (its operation's estimate), cached briefly."""
    now = time.monotonic()
    with _job_estimates_lock:
        cached = _job_estimates.get(job.id)
        if cached and now - cached[0] < _JOB_ESTIMATE_TTL_SECONDS:
            return cached[1]
    context = collector.get_drive_context(job.drive_guid)
    op_cls = OPERATIONS.get(job.operation)
    estimate = _estimate(op_cls, context, job.params, _drive_facts(job.drive_guid)) if context and op_cls else None
    seconds = estimate["seconds"] if estimate else None
    with _job_estimates_lock:
        # Drop entries past their time, so finished jobs don't pile up.
        for jid in [j for j, (at, _) in _job_estimates.items() if now - at >= _JOB_ESTIMATE_TTL_SECONDS]:
            del _job_estimates[jid]
        _job_estimates[job.id] = (now, seconds)
    return seconds


def _queue_starts(jobs) -> dict[str, str | None]:
    """{queued job id: when it should start (ISO), or None if that can't be
    estimated} — see jobs.queue_estimate. A running job's time left is its
    progress ETA, else its estimate less the time it has run so far."""
    queued = sorted((j for j in jobs if j.status == JobStatus.QUEUED), key=lambda j: j.queue_position or 0)
    if not queued:
        return {}
    now = clock.now()
    running: dict[str, float | None] = {}
    for job in jobs:
        if job.status != JobStatus.RUNNING:
            continue
        progress = job_registry.get_progress(job.id)
        left = progress.eta_seconds if progress else None
        if left is None and job.started_at:
            total = _job_estimate_seconds(job)
            elapsed = (now - job.started_at).total_seconds()
            left = total - elapsed if total is not None and total > elapsed else None
        running[job.drive_guid] = left
    starts = estimate_starts(
        running, [QueuedJob(j.id, j.drive_guid, _job_estimate_seconds(j)) for j in queued], job_registry.max_parallel)
    return {jid: None if s is None else clock.iso(now + timedelta(seconds=s)) for jid, s in starts.items()}


@app.route("/api/jobs", methods=["GET"])
def list_jobs():
    jobs = job_registry.list_jobs()
    batches = _batches_for(j.batch_id for j in jobs)
    starts = _queue_starts(jobs)
    # The registry holds only this session's jobs: after a restart an
    # unfinished batch's steps that ended before it are stored rows only.
    # Add them, so the batch reads the same as before the restart.
    loaded = {j.id for j in jobs}
    active_batches = sorted({j.batch_id for j in jobs if j.batch_id and j.status in (JobStatus.QUEUED, JobStatus.RUNNING)})
    earlier = [r for bid in active_batches for r in db.get_batch_jobs(bid) if r["id"] not in loaded]
    histories = _job_histories([(j.drive_guid, j.smart_before, j.smart_after) for j in jobs]
                               + [_row_summaries(r) for r in earlier])
    return jsonify([{**_job_to_dict(j, batches, histories), "estimated_start": starts.get(j.id),
                     # Cached by _queue_starts just now, so no second working out.
                     "estimated_seconds": _job_estimate_seconds(j) if j.status == JobStatus.QUEUED else None}
                    for j in jobs]
                   + [_history_row_to_dict(r, batches, histories) for r in earlier])


def _row_summaries(row) -> tuple[str, dict | None, dict | None]:
    """A stored job row's (drive guid, smart_before, smart_after), for _job_histories."""
    return row["drive_guid"], _json_or_none(row["smart_before_json"]), _json_or_none(row["smart_after_json"])


def _history_row_to_dict(row, batches: dict, histories: dict | None = None):
    op_cls = OPERATIONS.get(row["operation"])
    params = json.loads(row["params_json"])
    result = _json_or_none(row["result_json"])
    return {
        "id": row["id"],
        "drive_guid": row["drive_guid"],
        "operation": row["operation"],
        "operation_name": op_cls.name if op_cls else row["operation"],
        "category": row["category"],
        "params": params,
        "status": row["status"],
        # Terminal jobs have no live progress — shape matches _job_to_dict's
        # own fallback so the frontend can reuse the same Job type/rendering.
        "progress": {"percent": None, "message": None, "eta_seconds": None},
        "result": result,
        "summary": _job_summary(row["operation"], row["status"], result),
        "settings": _job_settings(row["operation"], params),
        "error": row["error"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "smart": _smart_summary(_json_or_none(row["smart_before_json"]), _json_or_none(row["smart_after_json"]),
                                row["drive_guid"], (histories or {}).get(row["drive_guid"])),
        "logs": _job_logs(row["id"], row["summary_log"]),
        "batch": _batch_info(row["batch_id"], row["batch_step"], batches),
        "step_check": _step_check(_json_or_none(row["step_check_json"])),
    }


def _json_or_none(text):
    return json.loads(text) if text else None


def _csv_arg(name: str) -> list[str] | None:
    """A comma-separated query arg as a list, or None when it's absent."""
    raw = request.args.get(name)
    return None if raw is None else [v for v in raw.split(",") if v]


@app.route("/api/jobs/history")
def job_history():
    """Stored jobs, most recently finished first. Every filter is optional:
    guid (one or more, comma-separated; none = every drive), since (ISO time,
    jobs finished at or after it), status, operation, exclude_category (each
    comma-separated), limit (default 50, at most 500)."""
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        return jsonify({"error": "'limit' must be a whole number"}), 400
    since = request.args.get("since")
    if since is not None:
        try:
            # As stored (UTC); a time without an offset is the browser's local time.
            since = clock.iso(clock.parse(since))
        except ValueError:
            return jsonify({"error": "'since' must be an ISO date or time"}), 400
    statuses = _csv_arg("status")
    known = {s.value for s in JobStatus}
    if statuses and not set(statuses) <= known:
        return jsonify({"error": f"unknown status: {', '.join(sorted(set(statuses) - known))}"}), 400
    rows = db.get_job_history(
        _csv_arg("guid"), max(1, min(limit, 500)), since=since, statuses=statuses,
        operations=_csv_arg("operation"), exclude_categories=_csv_arg("exclude_category"),
    )
    batches = _batches_for(r["batch_id"] for r in rows)
    histories = _job_histories([_row_summaries(r) for r in rows])
    return jsonify([_history_row_to_dict(r, batches, histories) for r in rows])


@app.route("/api/notifications")
def list_notifications():
    """The notification log, newest first, with each one's deliveries, plus
    unread counts per severity. Optional: limit (default 50, at most 500),
    before (an id: older ones, for paging), guid (one drive), min_severity."""
    try:
        limit = int(request.args.get("limit", 50))
        before = request.args.get("before")
        before = int(before) if before is not None else None
    except ValueError:
        return jsonify({"error": "'limit' and 'before' must be whole numbers"}), 400
    min_severity = request.args.get("min_severity")
    try:
        min_severity = Severity.parse(min_severity) if min_severity is not None else None
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    items = notify_history.list_notifications(
        limit=max(1, min(limit, 500)), before_id=before,
        drive_guid=request.args.get("guid"), min_severity=min_severity,
    )
    return jsonify({
        "notifications": [notify_history.to_dict(n) for n in items],
        "unacked": db.count_unacked_notifications(),
    })


@app.route("/api/notifications/alerts")
def notification_alerts():
    """What the UI polls: unread counts per severity, and per drive the
    warnings and criticals its card shows (unread, or still open)."""
    return jsonify({
        "unacked": db.count_unacked_notifications(),
        "drives": {guid: [notify_history.to_dict(n) for n in items]
                   for guid, items in notify_history.drive_alerts().items()},
    })


@app.route("/api/notifications/ack", methods=["POST"])
def ack_notifications():
    """Mark notifications read: body {"ids": [...]}, or no ids for every unread one."""
    body = request.get_json(silent=True) or {}
    ids = body.get("ids")
    if ids is not None and not (isinstance(ids, list) and all(isinstance(i, int) and not isinstance(i, bool) for i in ids)):
        return jsonify({"error": "'ids' must be a list of notification ids"}), 400
    return jsonify({"acked": db.ack_notifications(clock.now_iso(), ids)})


def _channel_json(channel: dict, last: dict) -> dict:
    row = last.get(channel["id"])
    return {
        **channel_store.redact(channel),
        "last_delivery": None if row is None else {
            "status": row["status"], "error": row["error"], "updated_at": row["updated_at"],
            "notification_id": row["notification_id"],
        },
    }


@app.route("/api/notifications/channels")
def list_channels():
    """The configured channels (secrets only as {"set": bool}), each with its
    latest delivery, plus what the settings form needs: types and their
    fields, event kinds, severities, and the config-file-only commands."""
    last = db.get_last_deliveries()
    return jsonify({
        "channels": [_channel_json(c, last) for c in channel_store.load()],
        "types": {t: {"fields": list(spec["fields"]), "secrets": sorted(spec["secrets"])}
                  for t, spec in channel_store.TYPES.items()},
        "kinds": notify_sources.KINDS,
        "severities": [s.label for s in Severity],
        "script_command": cfg.get("notifications.script_command") or None,
        "sendmail_command": cfg.get("notifications.sendmail_command") or None,
    })


@app.route("/api/notifications/channels", methods=["POST"])
def create_channel():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "send the channel's settings as a JSON object"}), 400
    try:
        channel = channel_store.create(body)
    except channel_store.ChannelError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(_channel_json(channel, {})), 201


@app.route("/api/notifications/channels/<channel_id>", methods=["PATCH"])
def update_channel(channel_id):
    """Change some of a channel's settings. A secret left out (or null) is
    kept; "" clears it."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "send the changed settings as a JSON object"}), 400
    try:
        channel = channel_store.update(channel_id, body)
    except channel_store.ChannelError as e:
        return jsonify({"error": str(e)}), 400
    if channel is None:
        return jsonify({"error": "no such channel"}), 404
    return jsonify(_channel_json(channel, db.get_last_deliveries()))


@app.route("/api/notifications/channels/<channel_id>", methods=["DELETE"])
def delete_channel(channel_id):
    if not channel_store.delete(channel_id):
        return jsonify({"error": "no such channel"}), 404
    return jsonify({"deleted": channel_id})


@app.route("/api/notifications/channels/<channel_id>/test", methods=["POST"])
def test_channel(channel_id):
    """Send a sample notification to the channel now, enabled or not, and
    say how it went: {"ok": true} or {"ok": false, "error": "..."}. Not
    stored in the log, not retried."""
    try:
        error = notify_channels.send_test(channel_id)
    except KeyError:
        return jsonify({"error": "no such channel"}), 404
    return jsonify({"ok": error is None, "error": error})


@app.route("/api/jobs/latest")
def latest_tasks():
    """Each drive's last finished task, keyed by drive guid: a list holding
    its last finished job, or every step of its batch when that job was a
    batch step (as GET /api/jobs/history rows). Drives that never finished
    a job are left out."""
    rows = db.get_latest_tasks()
    batches = _batches_for(r["batch_id"] for r in rows)
    histories = _job_histories([_row_summaries(r) for r in rows])
    latest: dict[str, list[dict]] = {}
    for r in rows:
        latest.setdefault(r["drive_guid"], []).append(_history_row_to_dict(r, batches, histories))
    return jsonify(latest)


@app.route("/api/jobs", methods=["POST"])
def create_jobs():
    body = request.get_json() or {}
    guids = body.get("guids")
    operation = body.get("operation")
    params = body.get("params", {})
    if not guids or not operation:
        return jsonify({"error": "missing 'guids' or 'operation'"}), 400
    if not isinstance(params, dict):
        return jsonify({"error": "'params' must be an object"}), 400

    op_cls = OPERATIONS.get(operation)
    if op_cls is None:
        return jsonify({"error": "unknown operation"}), 404

    storage_ack, error = _storage_ack(body)
    if error:
        return error
    if op_cls.destructive:
        locked_guids = [g for g in guids if collector.is_drive_locked(g)]
        if locked_guids:
            return jsonify({
                "error": "one or more drives are locked",
                "locked_guids": locked_guids,
            }), 423
        contexts = [c for g in guids if (c := collector.get_drive_context(g)) is not None and op_cls.supports(c)]
        if (refused := _storage_refusals(contexts, storage_ack)) is not None:
            return refused

    try:
        jobs = job_registry.create_jobs(guids, operation, params, storage_ack)
    except ParamError as e:
        return jsonify({"error": f"invalid parameter '{e.field}': {e.message}", "field": e.field}), 400
    if jobs is None:
        return jsonify({"error": "unknown operation"}), 404
    return jsonify([_job_to_dict(j) for j in jobs]), 201


def _full_report(summary: dict | None, guid: str) -> dict | None:
    """The full raw SMART report a summary points at, judged, or None if there is
    none (capture failed) or it was pruned (collector.keep_job_snapshots off)."""
    snapshot_id = (summary or {}).get("snapshot_id")
    if snapshot_id is None:
        return None
    row = db.get_raw_snapshot(snapshot_id)
    if row is None:
        return None
    return judge_report(json.loads(row["raw_json"]), summary.get("signals"), *_history_at(guid, row["captured_at"]))


@app.route("/api/jobs/<job_id>/smart")
def job_smart(job_id):
    """A job's before/after SMART summaries, comparison, and full reports
    (smart_attributes, self_test_log, raw smartctl -a JSON)."""
    summaries = db.get_job_smart(job_id)
    if summaries is None:
        return jsonify({"error": "unknown job"}), 404
    before, after, guid = summaries
    return jsonify({
        **_smart_summary(before, after, guid),
        "reports": {"before": _full_report(before, guid), "after": _full_report(after, guid)},
    })


@app.route("/api/jobs/<job_id>/logs/<kind>")
def job_log(job_id, kind):
    """A job's raw program output (kind "raw", a file) or the summary of its
    important lines stored with the job ("summary"), as plain text. 404 if the
    job has no such log."""
    if kind == "summary":
        summary = db.get_job_summary_log(job_id)
        if summary is None:
            return jsonify({"error": "no summary log for this job"}), 404
        return Response(summary, mimetype="text/plain")  # Flask adds charset=utf-8
    path = job_logs.existing_raw_log(job_id) if kind == "raw" else None
    if path is None:
        return jsonify({"error": f"no {kind} log for this job"}), 404
    # Not cached: a running job's raw log keeps growing.
    return send_file(path, mimetype="text/plain", max_age=0)


@app.route("/api/jobs/<job_id>/cancel", methods=["POST"])
def cancel_job(job_id):
    if not job_registry.cancel_job(job_id):
        return jsonify({"error": "unknown or already-finished job"}), 404
    return jsonify({"status": "ok"})


@app.route("/api/jobs/<job_id>/move", methods=["POST"])
def move_job(job_id):
    """Move a queued job one place earlier ("up") or later ("down") among its
    drive's queued jobs."""
    direction = {"up": -1, "down": 1}.get((request.get_json() or {}).get("direction"))
    if direction is None:
        return jsonify({"error": "'direction' must be \"up\" or \"down\""}), 400
    job = job_registry.get_job(job_id)
    if job is not None and job.batch_id is not None:
        return jsonify({"error": "this job is a step of a batch — move the batch instead",
                        "batch_id": job.batch_id}), 409
    moved = job_registry.move_job(job_id, direction)
    if moved is None:
        return jsonify({"error": "unknown job, or it is no longer queued"}), 404
    if not moved:
        return jsonify({"error": "already first or last among this drive's queued jobs "
                                 "(a batch that has started stays first)"}), 409
    return jsonify({"status": "ok"})


def _recipe_to_dict(key: str, recipe_cls) -> dict:
    return {
        "key": key,
        "name": recipe_cls.name,
        "description": recipe_cls.description,
        "destructive": recipe_cls.destructive,
        "stop_on_failure": recipe_cls.stop_on_failure,
        "params": [asdict(p) for p in recipe_cls.params],
    }


@app.route("/api/recipes")
def list_recipes():
    """Every recipe, with its params. Which drives it suits, and what each
    would run, comes from POST /api/batches/preview."""
    return jsonify([_recipe_to_dict(key, recipe_cls) for key, recipe_cls in RECIPES.items()])


def _batch_request():
    """(guids, recipe key, params, stop_on_failure) from a batch request body,
    or a 400 response."""
    body = request.get_json() or {}
    guids, recipe, params = body.get("guids"), body.get("recipe"), body.get("params", {})
    stop_on_failure = body.get("stop_on_failure")
    if not guids or not recipe:
        return None, (jsonify({"error": "missing 'guids' or 'recipe'"}), 400)
    if not isinstance(params, dict):
        return None, (jsonify({"error": "'params' must be an object"}), 400)
    if stop_on_failure is not None and not isinstance(stop_on_failure, bool):
        return None, (jsonify({"error": "'stop_on_failure' must be true or false"}), 400)
    return (guids, recipe, params, stop_on_failure), None


def _recipe_failure(e: Exception):
    """The response for a recipe that couldn't be planned."""
    if isinstance(e, ParamError):
        return jsonify({"error": f"invalid parameter '{e.field}': {e.message}", "field": e.field}), 400
    logger.error("recipe plan is invalid: %s", e)
    return jsonify({"error": f"the recipe's plan is invalid: {e}"}), 500


def _storage_ack(body: dict):
    """(storage_ack, None) from a destructive request body — {guid: [finding
    key, …]}, the member findings the user confirmed erasing — or (None, a 400)."""
    ack = body.get("storage_ack") or {}
    if not isinstance(ack, dict) or not all(
            isinstance(keys, list) and all(isinstance(k, str) for k in keys) for keys in ack.values()):
        return None, (jsonify({"error": "'storage_ack' must map drive guids to lists of finding keys"}), 400)
    return ack, None


def _storage_refusals(contexts, storage_ack: dict):
    """A 409 response if any of these drives can't take a destructive
    operation now — in use, or a member finding not acknowledged — else None.
    The response carries every checked drive's fresh findings, so the UI can
    show them and ask for the missing acknowledgements in one go."""
    checks = {c.guid: check_destructive(c, storage_ack.get(c.guid)) for c in contexts}
    refused = {guid: check for guid, check in checks.items() if check.refusal is not None}
    if not refused:
        return None
    in_use = [g for g, c in refused.items() if c.in_use]
    logger.info("destructive request refused by storage check: %s",
                "; ".join(f"{g[:8]} {c.refusal}" for g, c in refused.items()))
    return jsonify({
        "error": ("one or more drives are in use" if in_use
                  else "one or more drives belong to an array, pool or encrypted volume, which this host protects"
                  if any(c.members_protected for c in refused.values())
                  else "one or more drives belong to an array, pool or encrypted volume — confirm to erase them"),
        "storage": {guid: check.to_dict() for guid, check in checks.items()},
        "refused_guids": list(refused),
        "in_use_guids": in_use,
    }), 409


@app.route("/api/drives/storage-check", methods=["POST"])
def storage_check():
    """A fresh storage check of each drive, as a destructive request would get
    it: {guid: {tier, findings, refusal, in_use, unacknowledged, read_at}}.
    Body: guids. For the destructive confirmation, before submitting."""
    guids = (request.get_json() or {}).get("guids")
    if not isinstance(guids, list) or not guids:
        return jsonify({"error": "missing 'guids'"}), 400
    result = {}
    for guid in guids:
        context = collector.get_drive_context(guid)
        if context is not None:
            result[guid] = check_destructive(context).to_dict()
    return jsonify(result)


@app.route("/api/batches/preview", methods=["POST"])
def preview_batches():
    """What POST /api/batches would queue, without queueing it: for each drive,
    the steps with the settings each would use, or why the drive is left out.
    Same body as POST /api/batches."""
    parsed, error = _batch_request()
    if error:
        return error
    guids, recipe_key, params, stop_on_failure = parsed
    try:
        planned = job_registry.plan_batches(guids, recipe_key, params)
    except (ParamError, RecipeError) as e:
        return _recipe_failure(e)
    if planned is None:
        return jsonify({"error": "unknown recipe"}), 404
    merged_params, drive_plans = planned
    recipe_cls = RECIPES[recipe_key]
    return jsonify({
        "recipe": _recipe_to_dict(recipe_key, recipe_cls),
        "params": merged_params,
        "stop_on_failure": recipe_cls.stop_on_failure if stop_on_failure is None else stop_on_failure,
        "drives": [_drive_plan_to_dict(plan, recipe_cls) for plan in drive_plans],
    })


def _drive_plan_to_dict(plan, recipe_cls) -> dict:
    """One drive's part in a batch preview, with each step's estimated time
    and their total. A skipped step takes none; the total is "complete" only
    if every step that runs has an estimate (else it is what those that have
    one add up to)."""
    steps, total, complete = None, 0.0, True
    context = collector.get_drive_context(plan.guid) if plan.steps else None
    if plan.steps is not None:
        facts = _drive_facts(plan.guid) if context else None
        steps = []
        for p in plan.steps:
            estimate = _estimate(p.operation, context, p.params, facts) if p.supported and facts else None
            if estimate:
                total += estimate["seconds"]
            elif p.supported:
                complete = False
            steps.append({
                "operation": p.step.operation,
                "operation_name": p.operation.name,
                "destructive": p.operation.destructive,
                "supported": p.supported,
                "settings": _job_settings(p.step.operation, p.params),
                "check": _step_check(p.step.check.to_dict() if p.step.check else None),
                "estimate": estimate,
            })
    return {
        "guid": plan.guid,
        "excluded": plan.excluded,
        # Starting a destructive recipe is refused (423) while any of its drives is locked.
        "locked": recipe_cls.destructive and collector.is_drive_locked(plan.guid),
        "steps": steps,
        "estimate": None if steps is None else {"seconds": round(total), "complete": complete},
    }


@app.route("/api/batches", methods=["POST"])
def create_batches():
    """Start a recipe: one batch per drive, every step queued up front. Body:
    guids, recipe, params (the recipe's), stop_on_failure (optional; the
    recipe's default if left out). Drives the recipe can't run on are left out
    (see the preview); 422 if that leaves none."""
    parsed, error = _batch_request()
    if error:
        return error
    guids, recipe_key, params, stop_on_failure = parsed
    recipe_cls = RECIPES.get(recipe_key)
    if recipe_cls is None:
        return jsonify({"error": "unknown recipe"}), 404
    storage_ack, error = _storage_ack(request.get_json() or {})
    if error:
        return error
    if recipe_cls.destructive:
        locked_guids = [g for g in guids if collector.is_drive_locked(g)]
        if locked_guids:
            return jsonify({"error": "one or more drives are locked", "locked_guids": locked_guids}), 423
        try:
            _, plans = job_registry.plan_batches(guids, recipe_key, params)
        except (ParamError, RecipeError) as e:
            return _recipe_failure(e)
        # Every drive the recipe will run on, as for the lock; drives it
        # leaves out aren't touched. (Each destructive step is checked again
        # right before it runs.)
        contexts = [c for p in plans
                    if p.steps and any(s.supported for s in p.steps)
                    and (c := collector.get_drive_context(p.guid)) is not None]
        if (refused := _storage_refusals(contexts, storage_ack)) is not None:
            return refused
    try:
        created = job_registry.create_batches(guids, recipe_key, params, stop_on_failure, storage_ack)
    except (ParamError, RecipeError) as e:
        return _recipe_failure(e)
    if created is None:
        return jsonify({"error": "unknown recipe"}), 404
    if not created:
        return jsonify({"error": f"none of the selected drives can run {recipe_cls.name}"}), 422
    batches = {batch.id: (batch, None) for batch, _ in created}  # nothing run yet: no SMART to compare
    return jsonify([
        {"id": batch.id, "drive_guid": batch.drive_guid, "jobs": [_job_to_dict(j, batches) for j in jobs]}
        for batch, jobs in created
    ]), 201


@app.route("/api/batches/<batch_id>/cancel", methods=["POST"])
def cancel_batch(batch_id):
    """Cancel a batch's queued steps and stop its running one."""
    cancelled = job_registry.cancel_batch(batch_id)
    if cancelled is None:
        return jsonify({"error": "unknown batch"}), 404
    return jsonify({"status": "ok", "cancelled": cancelled})


@app.route("/api/batches/<batch_id>/move", methods=["POST"])
def move_batch(batch_id):
    """Move a batch's queued steps, together, one place earlier ("up") or
    later ("down") among its drive's queued jobs."""
    direction = {"up": -1, "down": 1}.get((request.get_json() or {}).get("direction"))
    if direction is None:
        return jsonify({"error": "'direction' must be \"up\" or \"down\""}), 400
    moved = job_registry.move_batch(batch_id, direction)
    if moved is None:
        return jsonify({"error": "unknown batch, or none of its steps are still queued"}), 404
    if not moved and job_registry.batch_started(batch_id):
        return jsonify({"error": "this batch has started — its remaining steps stay next on the drive"}), 409
    if not moved:
        return jsonify({"error": "already first or last among this drive's queued jobs "
                                 "(a batch that has started stays first)"}), 409
    return jsonify({"status": "ok"})


@app.route("/api/config", methods=["GET"])
def get_config():
    return jsonify(cfg.props())


@app.route("/api/config/file", methods=["GET"])
def get_config_file():
    """Which YAML file Settings reads and saves (config.local.yaml when present)."""
    return jsonify({"name": config_file.display_name()})


@app.route("/api/probes/rescan", methods=["POST"])
def rescan_probes():
    """Re-walk the native + custom probe directories and refresh the
    module_list props' suggested choices — no restart needed, since this
    only updates UI metadata, not any running collector state."""
    probe_registry.discover()
    return jsonify(cfg.props())


@app.route("/api/probes/status", methods=["GET"])
def probe_status():
    """Warnings for probe entries that failed to load at the last collector
    startup — restart_required, so this only reflects the configuration as
    of the last restart, not any unsaved or unrestarted edits."""
    return jsonify(collector.probe_warnings)


def _probe_editing_required(view):
    """403 unless collector.allow_probe_editing is on: writing a probe file
    makes the backend import and run it. The flag is file_only, so a session
    can't turn it on through PATCH /api/config."""
    @functools.wraps(view)
    def guarded(*args, **kwargs):
        if not probe_registry.editing_allowed():
            return jsonify({"error": "probe editing is off: set collector.allow_probe_editing "
                                     "to true in config.yaml and restart"}), 403
        return view(*args, **kwargs)
    return guarded


@app.route("/api/probes/template", methods=["POST"])
@_probe_editing_required
def template_probe():
    """Write a correctly-shaped stub probe file for `category`, named
    `name`, into the custom probes directory — gives a new custom probe
    the right run() signature from the start, instead of discovering a
    mismatch only after it's been written by hand."""
    data = request.get_json() or {}
    category, name = data.get("category", ""), data.get("name", "")
    template = probe_registry.PROBE_TEMPLATES.get(category, "")
    try:
        probe_registry.write_probe_file(category, name, template.format(name=name).encode())
    except probe_registry.ProbeWriteError as e:
        return jsonify({"error": str(e)}), 400
    probe_registry.discover()
    return jsonify(cfg.props())


@app.route("/api/probes/upload", methods=["POST"])
@_probe_editing_required
def upload_probe():
    """Save a posted .py file as a new custom probe for `category` — same
    write-then-validate-then-clean-up-on-failure path as the template
    endpoint, just with the file's content coming from the upload instead
    of a generated stub."""
    category = request.form.get("category", "")
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify({"error": "no file provided"}), 400
    stem = Path(secure_filename(file.filename)).stem
    try:
        probe_registry.write_probe_file(category, stem, file.read())
    except probe_registry.ProbeWriteError as e:
        return jsonify({"error": str(e)}), 400
    probe_registry.discover()
    return jsonify(cfg.props())


@app.route("/api/probes/source", methods=["GET"])
def get_probe_source():
    category, path = request.args.get("category", ""), request.args.get("path", "")
    try:
        content, editable = probe_registry.read_probe_source(category, path)
    except probe_registry.ProbeLookupError as e:
        return jsonify({"error": str(e)}), 404
    return jsonify({"content": content, "editable": editable})


@app.route("/api/probes/source", methods=["PUT"])
@_probe_editing_required
def put_probe_source():
    """Overwrite a custom probe's source in place — same name and category,
    only the content changes. Native probes and not-yet-existing paths are
    rejected, both as a 400, since neither is a valid edit target."""
    data = request.get_json() or {}
    category, path, content = data.get("category", ""), data.get("path", ""), data.get("content", "")
    name = probe_registry.custom_probe_name(category, path)
    if name is None:
        return jsonify({"error": f"{path!r} is not an editable {category} probe"}), 400
    try:
        probe_registry.write_probe_file(category, name, content.encode(), overwrite=True)
    except (probe_registry.ProbeLookupError, probe_registry.ProbeWriteError) as e:
        return jsonify({"error": str(e)}), 400
    probe_registry.discover()
    return jsonify(cfg.props())


@app.route("/api/probes/source", methods=["DELETE"])
@_probe_editing_required
def delete_probe_source():
    category, path = request.args.get("category", ""), request.args.get("path", "")
    try:
        probe_registry.delete_probe_file(category, path)
    except probe_registry.ProbeLookupError as e:
        return jsonify({"error": str(e)}), 400
    probe_registry.discover()
    return jsonify(cfg.props())


@app.route("/api/probes/download", methods=["GET"])
def download_probe_source():
    category, path = request.args.get("category", ""), request.args.get("path", "")
    try:
        content, _editable = probe_registry.read_probe_source(category, path)
    except probe_registry.ProbeLookupError as e:
        return jsonify({"error": str(e)}), 404
    name = path.rsplit(".", 1)[-1]
    return Response(content, mimetype="text/x-python", headers={
        "Content-Disposition": f'attachment; filename="{name}.py"',
    })


@app.route("/api/config", methods=["PATCH"])
def patch_config():
    updates = request.get_json() or {}
    try:
        restart_required = cfg.set_many(updates)
    except (KeyError, ValueError) as e:
        return jsonify({"error": str(e)}), 400
    cfg.save(_CONFIG_PATH)
    return jsonify({"restart_required": restart_required})


def _stop_services() -> None:
    """Stop the collector, job registry and notifier, each on its own so one
    failing doesn't keep the others running. Running jobs are left running on
    the drives, to be reattached at the next start."""
    for name, stop in (("collector", collector.stop), ("job registry", job_registry.shutdown),
                       ("notifier", notifier.stop)):
        try:
            stop()
        except Exception:
            logger.exception("error stopping %s", name)


def _exit_process(code: int = 0) -> None:
    """Stop the services and hard-exit. A normal exit would wait on the job
    pool's worker threads: they aren't daemons, and one polling a long
    self-test doesn't return for hours (concurrent.futures joins them before
    atexit runs, so the process hangs with the collector ticking into a shut
    pool). Same exit as _restart_process, so jobs reattach the same way."""
    _stop_services()
    logging.shutdown()  # os._exit skips the flush
    os._exit(code)


def _raise_interrupt(_signum, _frame):
    raise KeyboardInterrupt


def _restart_process():
    logger.info("restarting: spawning a new backend process")
    _stop_services()
    if _server is not None:
        try:
            _server.socket.close()
        except OSError:
            pass
    # Spawn the replacement process then hard-exit the current one.  Using
    # subprocess.Popen instead of os.execv gives the new process a fresh PID
    # and a clean fd table, which avoids a debugpy "already being debugged"
    # warning on the second and subsequent restarts (os.execv reuses the PID
    # so inherited debugpy fds accumulate across restarts and confuse the
    # debug adapter).  os._exit skips atexit so the services aren't
    # double-stopped, and doesn't wait on job threads (see _exit_process).
    subprocess.Popen([sys.executable] + sys.argv)
    os._exit(0)


@app.route("/api/restart", methods=["POST"])
def restart_server():
    logger.info("restart requested via API")
    # Delayed so this response has time to flush back to the client before
    # the process image is replaced — running execv inline here would
    # likely cut the connection instead of returning a clean response.
    threading.Timer(0.3, _restart_process).start()
    return jsonify({"status": "restarting"})


@app.route("/api/logs")
def get_logs():
    limit = min(int(request.args.get("n", 500)), 2000)
    min_level = request.args.get("level", "all")

    lines = log_utils.read_log_lines()
    if lines is None:
        return jsonify({"error": "no log source available — configure logging.file or run as a systemd service"}), 404

    return jsonify(log_utils.filter_log_records(lines, limit, min_level))


@app.route("/api/logs/export")
def export_logs():
    min_level = request.args.get("level", "all")
    fmt = request.args.get("format", "txt")

    lines = log_utils.read_log_lines()
    if lines is None:
        return jsonify({"error": "no log source available — configure logging.file or run as a systemd service"}), 404

    # Uncapped — unlike get_logs() above, this wants the complete matching
    # history, not just the last `n` for display.
    records = log_utils.filter_log_records(lines, None, min_level)

    # A download's file name, for people: local time, not stored anywhere.
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    if fmt == "csv":
        body, mimetype, ext = log_utils.format_as_csv(records), "text/csv", "csv"
    else:
        body, mimetype, ext = log_utils.format_as_text(records), "text/plain", "log"

    return Response(body, mimetype=mimetype, headers={
        "Content-Disposition": f'attachment; filename="drivecheck-{stamp}.{ext}"',
    })


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--reload", action="store_true", default=False)
    parser.add_argument("--port", type=int, default=None,
        help="Override server.port for this run only (doesn't touch the config file)")
    args = parser.parse_args()

    host = cfg.get("server.host")
    port = args.port if args.port is not None else cfg.get("server.port")
    try:
        ssl_context = tls.certificate_files()
    except tls.TlsConfigError as e:
        logger.error("can't start with HTTPS: %s", e)
        sys.exit(1)
    scheme = "https" if ssl_context else "http"

    if not args.reload:
        # Claimed before the services start, so a second backend exits here
        # instead of polling the drives first. Requests wait until
        # serve_forever() below.
        try:
            _server = make_server(host, port, app, threaded=True, ssl_context=ssl_context)
        except SystemExit:  # werkzeug's answer to a failed bind, its reason only on stderr
            logger.error("can't listen on %s:%d — is another DriveCheck backend already running?", host, port)
            raise
    tls.write_serving(ssl_context is not None)

    user_settings.init()
    db.init()
    removed_drives.load()
    notifier.start()
    notify_sources.install(notifier.emit, drive_state=_drive_state, running_job=job_registry.executing_job)
    collector.start()
    bay_led_monitor.start()
    collector.wait_for_scan()
    notify_sources.backend_started(*job_registry.recover())
    if (outdated := smartctl.outdated_version()) is not None:
        notify_sources.smartctl_outdated(outdated, smartctl.MIN_VERSION)
    atexit.register(collector.stop)
    atexit.register(bay_led_monitor.stop)
    atexit.register(job_registry.shutdown)
    atexit.register(notifier.stop)

    if args.reload:
        # Reloader mode forks a child process and can't use the make_server path.
        app.run(host=host, port=port, debug=cfg.get("server.debug"), use_reloader=True,
                ssl_context=ssl_context)
    else:
        logger.info("serving on %s://%s:%d", scheme, host, port)
        # SIGTERM (systemctl stop, kill) shuts down the same way as Ctrl-C.
        signal.signal(signal.SIGTERM, _raise_interrupt)
        # Werkzeug's serve_forever returns on KeyboardInterrupt rather than raising.
        exit_code = 0
        try:
            _server.serve_forever()
        except KeyboardInterrupt:
            pass
        except Exception:
            logger.exception("server stopped unexpectedly")
            exit_code = 1
        logger.info("shutting down")
        _exit_process(exit_code)

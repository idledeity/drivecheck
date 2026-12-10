import json
from datetime import UTC, datetime, timedelta

import pytest

from database import db
from jobs import job_registry as job_registry_module
from jobs.job_models import Job, JobStatus
from jobs.job_registry import JobRegistry
from operations import job_logs
from operations.operation import OperationProgress, ParamError, ParamSpec

from job_fakes import (
    ControllableOperation, DestructiveOperation, SmartRecorder, drive_context, job_row,
    make_registry, make_smart_registry, wait_for_row, wait_until,
)


def test_create_jobs_returns_none_for_unknown_operation():
    registry = make_registry()
    assert registry.create_jobs(["d1"], "nonexistent_op", {}) is None


def test_create_jobs_skips_unknown_drive():
    registry = make_registry()
    created = registry.create_jobs(["unknown-guid"], "controllable", {})
    assert created == []


def test_create_jobs_skips_drive_that_does_not_support_operation():
    ControllableOperation.unsupported_guids.add("d1")
    registry = make_registry()
    created = registry.create_jobs(["d1", "d2"], "controllable", {})
    assert [job.drive_guid for job in created] == ["d2"]
    ControllableOperation.instances[0].release()


def test_create_jobs_merges_default_params_with_overrides(monkeypatch):
    class _ParamOperation(ControllableOperation):
        params = [ParamSpec(name="speed", label="Speed", type="number", default=5),
                  ParamSpec(name="fail", label="Fail", type="boolean", default=False)]

    monkeypatch.setattr(job_registry_module, "OPERATIONS", {"controllable": _ParamOperation})
    registry = make_registry()
    registry.create_jobs(["d1"], "controllable", {"speed": 7.0})
    instance = ControllableOperation.instances[0]
    instance.release()
    wait_until(lambda: instance.params_seen is not None)
    assert instance.params_seen == {"speed": 7, "fail": False}


def test_create_jobs_rejects_bad_params_before_queuing_anything():
    registry = make_registry()
    with pytest.raises(ParamError) as exc:
        registry.create_jobs(["d1", "d2"], "controllable", {"fail": "yes"})
    assert exc.value.field == "fail"
    assert registry.list_jobs() == []
    assert ControllableOperation.instances == []


def test_create_jobs_refuses_params_one_drive_cant_take_before_queuing_anything(monkeypatch):
    class _PickyOperation(ControllableOperation):
        @classmethod
        def check_params(cls, context, params):
            if context.guid == "d2":
                raise ParamError("speed", "d2 can't go that fast")

    monkeypatch.setattr(job_registry_module, "OPERATIONS", {"controllable": _PickyOperation})
    registry = make_registry()
    with pytest.raises(ParamError, match="d2 can't"):
        registry.create_jobs(["d1", "d2"], "controllable", {})
    assert registry.list_jobs() == []
    assert ControllableOperation.instances == []


def test_create_jobs_doesnt_check_drives_that_dont_support_the_operation(monkeypatch):
    class _PickyOperation(ControllableOperation):
        @classmethod
        def check_params(cls, context, params):
            raise ParamError("speed", "never fits")

    ControllableOperation.unsupported_guids.add("d1")
    monkeypatch.setattr(job_registry_module, "OPERATIONS", {"controllable": _PickyOperation})
    assert make_registry().create_jobs(["d1"], "controllable", {}) == []


def test_create_jobs_dispatches_immediately_when_a_slot_is_free():
    registry = make_registry()
    created = registry.create_jobs(["d1"], "controllable", {})
    assert len(created) == 1
    assert created[0].status == JobStatus.RUNNING
    assert created[0].started_at is not None
    ControllableOperation.instances[0].release()
    wait_until(lambda: registry.list_jobs()[0].status == JobStatus.COMPLETED)


def test_max_parallel_caps_concurrent_jobs():
    registry = make_registry(max_parallel=1)
    created = registry.create_jobs(["d1", "d2"], "controllable", {})
    assert created[0].status == JobStatus.RUNNING
    assert created[1].status == JobStatus.QUEUED

    ControllableOperation.instances[0].release()
    wait_until(lambda: created[1].status == JobStatus.RUNNING)

    ControllableOperation.instances[1].release()
    wait_until(lambda: created[1].status == JobStatus.COMPLETED)


def test_per_drive_exclusivity_even_with_unlimited_parallelism():
    registry = make_registry(max_parallel=None)
    job1 = registry.create_jobs(["d1"], "controllable", {})[0]
    job2 = registry.create_jobs(["d1"], "controllable", {})[0]
    assert job1.status == JobStatus.RUNNING
    assert job2.status == JobStatus.QUEUED

    ControllableOperation.instances[0].release()
    wait_until(lambda: job2.status == JobStatus.RUNNING)
    ControllableOperation.instances[1].release()
    wait_until(lambda: job2.status == JobStatus.COMPLETED)


def test_no_cap_runs_every_drive_at_once_beyond_the_default_thread_count():
    # ThreadPoolExecutor's own default is min(32, cpus + 4) — on a small box,
    # fewer threads than drives. Every job must actually start, not just say so.
    guids = [f"d{i}" for i in range(12)]
    registry = make_registry(max_parallel=None, guids=guids)
    created = registry.create_jobs(guids, "controllable", {})
    assert all(job.status == JobStatus.RUNNING for job in created)
    for op in ControllableOperation.instances:
        assert op.started.wait(timeout=2)


def test_job_completion_persists_to_db_history():
    registry = make_registry()
    job = registry.create_jobs(["d1"], "controllable", {})[0]
    ControllableOperation.instances[0].release()
    wait_until(lambda: registry.list_jobs()[0].status == JobStatus.COMPLETED)
    history = db.get_job_history("d1")
    assert len(history) == 1
    assert history[0]["id"] == job.id
    assert history[0]["status"] == "completed"


def test_summary_log_is_stored_with_the_finished_job():
    registry = make_registry()
    job = registry.create_jobs(["d1"], "controllable", {"fail": True})[0]
    instance = ControllableOperation.instances[0]
    instance.get_summary_log = lambda: "the important lines\n"
    instance.release()
    wait_for_row(job.id, JobStatus.FAILED)
    assert job.summary_log == "the important lines\n"
    assert db.get_job_history("d1")[0]["summary_log"] == "the important lines\n"
    assert db.get_job_summary_log(job.id) == "the important lines\n"


def test_an_oversized_summary_log_is_cut_before_it_is_stored():
    registry = make_registry()
    job = registry.create_jobs(["d1"], "controllable", {})[0]
    instance = ControllableOperation.instances[0]
    instance.get_summary_log = lambda: "line\n" * 10_000
    instance.release()
    wait_for_row(job.id, JobStatus.COMPLETED)
    assert "omitted" in job.summary_log
    assert len(db.get_job_summary_log(job.id).encode()) <= job_logs.SUMMARY_MAX_BYTES


def test_no_summary_log_for_an_operation_without_one():
    registry = make_registry()
    job = registry.create_jobs(["d1"], "controllable", {})[0]
    ControllableOperation.instances[0].release()
    wait_until(lambda: registry.list_jobs()[0].status == JobStatus.COMPLETED)
    assert db.get_job_summary_log(job.id) is None


def test_job_failure_is_recorded_with_error():
    registry = make_registry()
    job = registry.create_jobs(["d1"], "controllable", {"fail": True})[0]
    ControllableOperation.instances[0].release()
    wait_for_row(job.id, JobStatus.FAILED)
    assert job.error == "boom"
    history = db.get_job_history("d1")
    assert history[0]["status"] == "failed"
    assert history[0]["error"] == "boom"


def test_cancel_unknown_job_returns_false():
    registry = make_registry()
    assert registry.cancel_job("nonexistent-id") is False


def test_cancel_queued_job():
    registry = make_registry(max_parallel=1)
    created = registry.create_jobs(["d1", "d2"], "controllable", {})
    queued_job = created[1]
    assert queued_job.status == JobStatus.QUEUED

    assert registry.cancel_job(queued_job.id) is True
    assert queued_job.status == JobStatus.CANCELLED
    assert queued_job.finished_at is not None
    history = db.get_job_history("d2")
    assert history[0]["status"] == "cancelled"

    ControllableOperation.instances[0].release()
    wait_until(lambda: created[0].status == JobStatus.COMPLETED)


def test_cancel_running_job_requests_cancellation():
    registry = make_registry()
    job = registry.create_jobs(["d1"], "controllable", {})[0]
    instance = ControllableOperation.instances[0]
    wait_until(lambda: instance.started.is_set())

    assert registry.cancel_job(job.id) is True
    instance.release()
    wait_until(lambda: job.status == JobStatus.CANCELLED)


def test_cancel_already_finished_job_returns_false():
    registry = make_registry()
    job = registry.create_jobs(["d1"], "controllable", {})[0]
    ControllableOperation.instances[0].release()
    wait_until(lambda: job.status == JobStatus.COMPLETED)
    assert registry.cancel_job(job.id) is False


def test_get_progress_returns_none_for_unknown_job():
    registry = make_registry()
    assert registry.get_progress("nonexistent-id") is None


def test_get_progress_extrapolates_eta_from_percent_and_elapsed():
    registry = make_registry()
    job = registry.create_jobs(["d1"], "controllable", {})[0]
    ControllableOperation.instances[0].percent = 50
    progress = registry.get_progress(job.id)
    assert progress.percent == 50
    assert progress.eta_seconds is not None
    assert progress.eta_seconds >= 0
    ControllableOperation.instances[0].release()
    wait_until(lambda: job.status == JobStatus.COMPLETED)


@pytest.mark.parametrize("expected,remaining", [(3600, 3300), (60, None)])
def test_get_progress_without_percent_counts_down_the_expected_duration(expected, remaining):
    # A SAS Long self-test with no readable percent: the drive's stated
    # duration minus elapsed time, and no estimate once that has passed.
    registry = make_registry()
    job = registry.create_jobs(["d1"], "controllable", {})[0]
    op = ControllableOperation.instances[0]
    assert op.started.wait(2)
    op.get_progress = lambda: OperationProgress(expected_seconds=expected)
    job.started_at -= timedelta(minutes=5)
    progress = registry.get_progress(job.id)
    if remaining is None:
        assert progress.eta_seconds is None
    else:
        assert remaining - 5 <= progress.eta_seconds <= remaining
    op.release()
    wait_until(lambda: job.status == JobStatus.COMPLETED)


# ---------------------------------------------------------------------------
# SMART snapshots around a run
# ---------------------------------------------------------------------------

def test_smart_before_is_taken_and_saved_before_the_operation_runs():
    recorder = SmartRecorder()
    registry = make_smart_registry(recorder)
    [job] = registry.create_jobs(["d1"], "controllable", {})
    op = ControllableOperation.instances[0]
    assert op.started.wait(2)
    assert recorder.calls == ["d1"]
    assert json.loads(job_row(job.id)["smart_before_json"]) == {"captured_at": "t1", "signals": {"reallocated": 0}}
    op.release()
    wait_until(lambda: job.status == JobStatus.COMPLETED)


def test_smart_after_is_taken_once_the_run_ends_and_saved_with_it():
    recorder = SmartRecorder()
    registry = make_smart_registry(recorder)
    [job] = registry.create_jobs(["d1"], "controllable", {})
    ControllableOperation.instances[0].release()
    wait_until(lambda: job_row(job.id)["status"] == JobStatus.COMPLETED.value)
    row = job_row(job.id)
    assert json.loads(row["smart_after_json"]) == {"captured_at": "t2", "signals": {"reallocated": 1}}
    assert json.loads(row["smart_before_json"])["captured_at"] == "t1"


def test_before_may_reuse_a_recent_snapshot_but_after_never_does():
    recorder = SmartRecorder()
    registry = make_smart_registry(recorder)
    [job] = registry.create_jobs(["d1"], "controllable", {})
    ControllableOperation.instances[0].release()
    wait_until(lambda: job_row(job.id)["status"] == JobStatus.COMPLETED.value)
    assert recorder.max_ages == [300, 0]  # jobs.smart_snapshot_reuse_seconds default, then always new


def test_smart_after_is_taken_for_a_failed_run_too():
    recorder = SmartRecorder()
    registry = make_smart_registry(recorder)
    [job] = registry.create_jobs(["d1"], "controllable", {"fail": True})
    ControllableOperation.instances[0].release()
    wait_until(lambda: job_row(job.id)["status"] == JobStatus.FAILED.value)
    assert json.loads(job_row(job.id)["smart_after_json"])["captured_at"] == "t2"


def test_a_failed_snapshot_is_recorded_and_does_not_fail_the_job():
    recorder = SmartRecorder(fail_on=1)
    registry = make_smart_registry(recorder)
    [job] = registry.create_jobs(["d1"], "controllable", {})
    ControllableOperation.instances[0].release()
    wait_until(lambda: job_row(job.id)["status"] == JobStatus.COMPLETED.value)
    before = json.loads(job_row(job.id)["smart_before_json"])
    assert before["error"] == "smartctl went away"


def test_no_snapshots_without_a_capture_function():
    registry = make_registry(guids=("d1",))
    [job] = registry.create_jobs(["d1"], "controllable", {})
    ControllableOperation.instances[0].release()
    wait_until(lambda: job_row(job.id)["status"] == JobStatus.COMPLETED.value)
    row = job_row(job.id)
    assert row["smart_before_json"] is None and row["smart_after_json"] is None


def _saved_running_job(job_id, smart_before):
    db.record_job(Job(
        id=job_id, drive_guid="d1", operation="controllable", category="Test", params={},
        status=JobStatus.RUNNING, started_at=datetime.now(UTC), smart_before=smart_before,
    ), {"pid": 1})


def test_recovery_keeps_the_saved_before_snapshot_and_does_not_retake_it():
    # The fake operation can't reattach, so the job ends INTERRUPTED — what
    # matters here is that the pre-restart snapshot survives that path.
    _saved_running_job("job-r", {"captured_at": "before-restart", "signals": {"reallocated": 0}})
    recorder = SmartRecorder()
    registry = make_smart_registry(recorder)
    registry.recover()
    wait_until(lambda: job_row("job-r")["status"] == JobStatus.INTERRUPTED.value)
    row = job_row("job-r")
    assert json.loads(row["smart_before_json"])["captured_at"] == "before-restart"
    assert json.loads(row["smart_after_json"])["captured_at"] == "t1"  # only the after was taken
    assert recorder.calls == ["d1"]


def test_marking_a_missing_drive_interrupted_keeps_the_before_snapshot():
    _saved_running_job("job-m", {"captured_at": "before-restart", "signals": {}})
    registry = JobRegistry(max_parallel=None, get_context=lambda _g: None, capture_smart=SmartRecorder())
    registry.recover()
    row = job_row("job-m")
    assert row["status"] == JobStatus.INTERRUPTED.value
    assert json.loads(row["smart_before_json"])["captured_at"] == "before-restart"


# ---------------------------------------------------------------------------
# Drive lock, re-checked when a destructive job starts
# ---------------------------------------------------------------------------

def _make_lock_registry(monkeypatch, op_cls, locked: set[str]):
    monkeypatch.setattr(job_registry_module, "OPERATIONS", {"op": op_cls})
    contexts = {g: drive_context(g) for g in ("d1", "d2")}
    recorder = SmartRecorder()
    registry = JobRegistry(max_parallel=1, get_context=contexts.get, capture_smart=recorder,
                           is_locked=lambda g: g in locked)
    return registry, recorder


def test_a_destructive_job_fails_if_its_drive_was_locked_while_queued(monkeypatch):
    locked: set[str] = set()
    registry, recorder = _make_lock_registry(monkeypatch, DestructiveOperation, locked)
    first, queued = registry.create_jobs(["d1", "d2"], "op", {})
    assert queued.status == JobStatus.QUEUED

    locked.add("d2")
    ControllableOperation.instances[0].release()
    wait_until(lambda: queued.status == JobStatus.FAILED)

    assert "locked" in queued.error
    assert not ControllableOperation.instances[1].started.is_set()  # never ran
    assert queued.smart_before is None and queued.smart_after is None
    assert recorder.calls == ["d1", "d1"]  # only the first job's before/after
    # The in-memory status is set just before the row is saved
    wait_for_row(queued.id, JobStatus.FAILED)
    assert first.status == JobStatus.COMPLETED


def test_the_lock_doesnt_stop_a_non_destructive_job(monkeypatch):
    registry, _ = _make_lock_registry(monkeypatch, ControllableOperation, {"d1"})
    job = registry.create_jobs(["d1"], "op", {})[0]
    ControllableOperation.instances[0].release()
    wait_until(lambda: job.status == JobStatus.COMPLETED)


# ---------------------------------------------------------------------------
# Storage check (drives.storage_guard), re-checked when a destructive job starts
# ---------------------------------------------------------------------------

def _make_storage_registry(monkeypatch, op_cls, refusals: dict[str, str], seen: list):
    monkeypatch.setattr(job_registry_module, "OPERATIONS", {"op": op_cls})
    contexts = {g: drive_context(g) for g in ("d1", "d2")}

    def refusal(context, ack):
        seen.append((context.guid, ack))
        reason = refusals.get(context.guid)
        return None if reason is None or reason in (ack or []) else reason

    return JobRegistry(max_parallel=1, get_context=contexts.get, capture_smart=SmartRecorder(),
                       storage_refusal=refusal)


def _make_hook_registry(monkeypatch, op_cls, calls: list):
    monkeypatch.setattr(job_registry_module, "OPERATIONS", {"op": op_cls})
    contexts = {g: drive_context(g) for g in ("d1", "d2")}
    return JobRegistry(max_parallel=1, get_context=contexts.get, capture_smart=SmartRecorder(),
                       after_destructive=lambda context: calls.append(context.guid))


def test_the_after_destructive_step_runs_once_a_destructive_job_ends(monkeypatch):
    calls = []
    registry = _make_hook_registry(monkeypatch, DestructiveOperation, calls)
    job = registry.create_jobs(["d1"], "op", {})[0]
    ControllableOperation.instances[0].release()
    wait_until(lambda: job.status == JobStatus.COMPLETED)
    wait_until(lambda: calls == ["d1"])


def test_the_after_destructive_step_skips_other_jobs_and_unstarted_ones(monkeypatch):
    calls = []
    registry = _make_hook_registry(monkeypatch, ControllableOperation, calls)
    job = registry.create_jobs(["d1"], "op", {})[0]
    ControllableOperation.instances[0].release()
    wait_until(lambda: job.status == JobStatus.COMPLETED)
    assert calls == []


def test_destructive_jobs_carry_the_acknowledged_keys(monkeypatch):
    registry = _make_storage_registry(monkeypatch, DestructiveOperation, {}, [])
    jobs = registry.create_jobs(["d1", "d2"], "op", {}, {"d1": ["sdi1:zfs_member:1"]})
    assert [j.storage_ack for j in jobs] == [["sdi1:zfs_member:1"], []]
    assert json.loads(job_row(jobs[0].id)["storage_ack_json"]) == ["sdi1:zfs_member:1"]
    for instance in ControllableOperation.instances:
        instance.release()


def test_non_destructive_jobs_carry_no_acknowledgement(monkeypatch):
    seen = []
    registry = _make_storage_registry(monkeypatch, ControllableOperation, {"d1": "is in use"}, seen)
    job = registry.create_jobs(["d1"], "op", {}, {"d1": ["k"]})[0]
    assert job.storage_ack is None
    ControllableOperation.instances[0].release()
    wait_until(lambda: job.status == JobStatus.COMPLETED)
    assert seen == []  # never checked: it doesn't write to the drive


def test_a_destructive_job_fails_if_its_drive_changed_while_queued(monkeypatch):
    refusals: dict[str, str] = {}
    seen = []
    registry = _make_storage_registry(monkeypatch, DestructiveOperation, refusals, seen)
    first, queued = registry.create_jobs(["d1", "d2"], "op", {}, {"d2": ["old-key"]})

    refusals["d2"] = "is in use: Mounted filesystem on sdc1 (ext4 mounted at /mnt)"
    ControllableOperation.instances[0].release()
    wait_until(lambda: queued.status == JobStatus.FAILED)

    assert "Mounted filesystem on sdc1" in queued.error
    assert "checked again before running" in queued.error
    assert not ControllableOperation.instances[1].started.is_set()
    assert queued.smart_before is None
    assert ("d2", ["old-key"]) in seen  # checked with what was acknowledged at submit
    wait_for_row(queued.id, JobStatus.FAILED)
    assert first.status == JobStatus.COMPLETED


def test_an_acknowledged_member_still_runs(monkeypatch):
    # The fake refuses with its reason unless that reason is acknowledged.
    registry = _make_storage_registry(monkeypatch, DestructiveOperation, {"d1": "member-key"}, [])
    job = registry.create_jobs(["d1"], "op", {}, {"d1": ["member-key"]})[0]
    ControllableOperation.instances[0].release()
    wait_until(lambda: job.status == JobStatus.COMPLETED)


def test_storage_ack_survives_a_restart(monkeypatch):
    registry = _make_storage_registry(monkeypatch, DestructiveOperation, {}, [])
    _running, queued = registry.create_jobs(["d1", "d1"], "op", {}, {"d1": ["k1", "k2"]})
    row = job_row(queued.id)
    assert job_registry_module._job_from_row(row).storage_ack == ["k1", "k2"]
    for instance in ControllableOperation.instances:
        instance.release()


# ---------------------------------------------------------------------------
# Queue order: moving queued jobs, and keeping the order across a restart
# ---------------------------------------------------------------------------

def _positions(*jobs):
    return [job_row(j.id)["queue_position"] for j in jobs]


def test_moving_a_queued_job_changes_which_runs_next_on_its_drive():
    registry = make_registry()
    running, second, third = (registry.create_jobs(["d1"], "controllable", {})[0] for _ in range(3))
    assert running.status == JobStatus.RUNNING
    assert _positions(running, second, third) == [None, 0, 1]

    assert registry.move_job(third.id, -1) is True
    assert (third.queue_position, second.queue_position) == (0, 1)
    assert _positions(second, third) == [1, 0]

    ControllableOperation.instances[0].release()
    wait_for_row(third.id, JobStatus.RUNNING)
    assert second.status == JobStatus.QUEUED
    assert third.queue_position is None and _positions(second, third) == [0, None]


def test_move_reports_jobs_it_cannot_move():
    registry = make_registry()
    running, first, last = (registry.create_jobs(["d1"], "controllable", {})[0] for _ in range(3))
    assert registry.move_job(first.id, -1) is False
    assert registry.move_job(last.id, 1) is False
    assert registry.move_job(running.id, 1) is None
    assert registry.move_job("nonexistent-id", 1) is None
    with pytest.raises(ValueError):
        registry.move_job(first.id, 2)


def test_move_only_reorders_within_a_drive():
    registry = make_registry(max_parallel=1)
    registry.create_jobs(["d1"], "controllable", {})       # runs, taking the only slot
    [other] = registry.create_jobs(["d2"], "controllable", {})
    [mine] = registry.create_jobs(["d1"], "controllable", {})
    # The d2 job is ahead in the queue, but it is not this drive's job to swap with.
    assert registry.move_job(mine.id, -1) is False
    assert (other.queue_position, mine.queue_position) == (0, 1)


def test_cancelling_a_queued_job_renumbers_the_rest():
    registry = make_registry()
    _running, a, b, c = (registry.create_jobs(["d1"], "controllable", {})[0] for _ in range(4))
    assert registry.cancel_job(b.id) is True
    assert _positions(a, b, c) == [0, None, 1]


def test_recovery_restores_the_saved_queue_order():
    # Created in one order, reordered before the restart: the saved positions win.
    for job_id, created, pos in (("early", datetime(2026, 1, 1, tzinfo=UTC), 1), ("late", datetime(2026, 1, 2, tzinfo=UTC), 0)):
        db.record_job(Job(id=job_id, drive_guid="d1", operation="controllable", category="Test",
                          params={}, created_at=created, queue_position=pos))
    registry = make_registry()
    registry.recover()
    jobs = {j.id: j for j in registry.list_jobs()}
    assert jobs["late"].status == JobStatus.RUNNING
    assert jobs["early"].status == JobStatus.QUEUED and jobs["early"].queue_position == 0


def test_reserve_holds_a_drives_jobs_until_release():
    registry = make_registry()
    assert registry.reserve("d1") is True
    assert registry.reserve("d1") is False
    created = registry.create_jobs(["d1", "d2"], "controllable", {})
    assert [j.status for j in created] == [JobStatus.QUEUED, JobStatus.RUNNING]
    registry.release("d1")
    assert created[0].status == JobStatus.RUNNING
    assert registry.reserve("d1") is False      # running
    for instance in ControllableOperation.instances:
        instance.release()
    wait_until(lambda: all(j.status == JobStatus.COMPLETED for j in created))

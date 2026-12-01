"""When queued jobs should start (jobs.queue_estimate)."""

from jobs.queue_estimate import QueuedJob, estimate_starts


def test_each_drive_runs_its_queue_in_order():
    starts = estimate_starts({"a": 100.0}, [
        QueuedJob("a1", "a", 50), QueuedJob("b1", "b", 30), QueuedJob("a2", "a", 10), QueuedJob("b2", "b", 5),
    ], None)
    assert starts == {"a1": 100, "b1": 0, "a2": 150, "b2": 30}


def test_max_parallel_holds_jobs_for_a_slot_in_run_order():
    # One slot: a's running job, then the queue in order.
    starts = estimate_starts({"a": 100.0}, [
        QueuedJob("a1", "a", 50), QueuedJob("b1", "b", 30), QueuedJob("c1", "c", 10),
    ], 1)
    assert starts == {"a1": 100, "b1": 150, "c1": 180}
    # A job for a busy drive lets the next one, for a free drive, take the slot.
    starts = estimate_starts({"a": 100.0}, [QueuedJob("a1", "a", 50), QueuedJob("c1", "c", 10)], 2)
    assert starts == {"a1": 100, "c1": 0}
    # Two slots: b starts now beside a; c takes b's slot when it ends.
    assert estimate_starts({"a": 100.0}, [QueuedJob("b1", "b", 30), QueuedJob("c1", "c", 10)], 2) == {"b1": 0, "c1": 30}


def test_unknown_times_leave_what_waits_on_them_unknown():
    starts = estimate_starts({"a": None}, [
        QueuedJob("a1", "a", 50), QueuedJob("b1", "b", None), QueuedJob("b2", "b", 10), QueuedJob("c1", "c", 5),
    ], None)
    # b1 starts now even with no estimate itself; b2 waits on it.
    assert starts == {"a1": None, "b1": 0, "b2": None, "c1": 0}


def test_nothing_running():
    assert estimate_starts({}, [QueuedJob("a1", "a", 5)], 1) == {"a1": 0}
    assert estimate_starts({}, [], None) == {}

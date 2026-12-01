"""
jobs.queue_estimate — When each queued job should start.

Replays JobRegistry._dispatch's rules forward in time: queued jobs start in
run order, at most one per drive, at most max_parallel at once, a job for a
busy drive letting later jobs for free drives go first. Each job is taken to
run for its estimate (operations.estimate). A job whose start depends on a
time nobody can estimate gets None: its drive's running job has no time left
to go on, or a job ahead of it on the drive has no estimate.

Pure: no registry, no clock. Times are seconds from now.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class QueuedJob:
    job_id: str
    drive: str
    seconds: float | None   # how long it should run, if known


def estimate_starts(
    running: dict[str, float | None], queued: list[QueuedJob], max_parallel: int | None,
) -> dict[str, float | None]:
    """{job id: seconds from now until it should start, or None} for every
    queued job. running: {drive: seconds until its running job ends, or None
    if unknown}. queued: in run order."""
    ends: dict[str, float | None] = dict(running)   # busy drive → when it frees up
    waiting = list(queued)
    starts: dict[str, float | None] = {}
    now = 0.0
    while waiting:
        for job in list(waiting):
            if job.drive in ends:
                continue
            if max_parallel is not None and len(ends) >= max_parallel:
                break
            starts[job.job_id] = now
            ends[job.drive] = None if job.seconds is None else now + job.seconds
            waiting.remove(job)
        known = [t for t in ends.values() if t is not None]
        if not waiting or not known:
            break
        now = min(known)
        ends = {d: t for d, t in ends.items() if t is None or t > now}
    starts.update({job.job_id: None for job in waiting})
    return starts

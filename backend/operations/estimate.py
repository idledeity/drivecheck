"""
operations.estimate — How long an operation should take on a drive, before it runs.

Worked out on request from facts already stored (never stored itself): the
drive's latest smartctl report and its completed runs. Each operation answers
through OperationBase.estimate(); this module holds the shared pieces.

Surface operations (dd, badblocks, shred) move a known number of bytes, so
their time is those bytes over the drive's speed. The speed comes from, in
order: this operation's last run on the drive; any other run that covered a
good part of the surface (a Long self-test included: it reads all of it); the
drive's own stated Long self-test time over its capacity. Self-tests use their
last run on the drive, else the time the drive states for them.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from drives.drive_models import DriveContext
from drives.tools.smartctl import SelfTestType
from operations.operation import format_bytes

if TYPE_CHECKING:
    from operations.operation import OperationBase

# A past run counts as a speed sample only if it covered at least this share of
# the drive and ran this long: short reads come back from cache, and the
# outer tracks alone are faster than the drive's average.
_MIN_SURFACE_SHARE = 0.1
_MIN_SAMPLE_SECONDS = 60


@dataclass(frozen=True)
class PastRun:
    """A completed run on the drive, as stored."""
    operation: type["OperationBase"]
    params: dict
    result: dict
    seconds: float


@dataclass(frozen=True)
class DriveFacts:
    """What estimates are made from, for one drive."""
    smartctl: dict | None       # latest stored `smartctl -a -j` report
    past_runs: list[PastRun]    # completed runs, newest first


@dataclass(frozen=True)
class Estimate:
    seconds: float
    basis: str      # what it was worked out from, for the (i) next to it

    def to_dict(self) -> dict:
        return {"seconds": round(self.seconds), "basis": self.basis}


def stated_self_test_seconds(smartctl: dict | None, test_type: SelfTestType) -> float | None:
    """How long the drive says a self-test takes: ATA states every type
    (polling_minutes), SCSI only the extended (Long) one."""
    if not smartctl:
        return None
    polling = smartctl.get("ata_smart_data", {}).get("self_test", {}).get("polling_minutes", {})
    minutes = polling.get("extended" if test_type == SelfTestType.LONG else test_type.value)
    if minutes:
        return minutes * 60.0
    if test_type == SelfTestType.LONG:
        return smartctl.get("scsi_extended_self_test_seconds") or None
    return None


def surface_estimate(
    operation: type["OperationBase"], total_bytes: int, context: DriveContext, facts: DriveFacts,
) -> Estimate | None:
    """total_bytes at the drive's speed (see the module docstring), or None
    with no speed to go on."""
    if total_bytes <= 0:
        return None
    capacity = context.traits.capacity_bytes
    samples: list[tuple[PastRun, float]] = []
    for run in facts.past_runs:
        moved = run.operation.bytes_moved(run.result, run.params, capacity)
        if (moved and capacity and moved >= capacity * _MIN_SURFACE_SHARE
                and run.seconds >= _MIN_SAMPLE_SECONDS):
            samples.append((run, moved / run.seconds))
    sample = next((s for s in samples if s[0].operation is operation), None) or next(iter(samples), None)
    work = format_bytes(total_bytes)
    if sample:
        run, rate = sample
        whose = "its last run" if run.operation is operation else f"its last {run.operation.name}"
        return Estimate(total_bytes / rate, f"{work} at {_format_rate(rate)}: this drive's speed in {whose}.")
    stated = stated_self_test_seconds(facts.smartctl, SelfTestType.LONG)
    if stated and capacity:
        rate = capacity / stated
        return Estimate(total_bytes / rate, f"{work} at {_format_rate(rate)}: the drive's capacity over the "
                                            "time it states for a Long self-test, which reads all of it. "
                                            "A rough guide until this drive has run a scan.")
    return None


def _format_rate(bytes_per_second: float) -> str:
    return f"{bytes_per_second / 1e6:.0f} MB/s"

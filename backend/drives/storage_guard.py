"""
drives.storage_guard — the check run right before anything destructive: a fresh
read of the drive's storage facts (with the O_EXCL busy test) judged by
analysis.storage_membership. Used when a destructive job or recipe is
submitted, and again by the job registry right before each such job runs, so a
drive that joined an array, got mounted or was unlocked while the job waited in
the queue is still refused.
"""

from dataclasses import asdict, dataclass

from analysis.storage_layout import storage_layout
from analysis.storage_membership import IN_USE, StorageFinding, classify, refusal_reason, unacknowledged_members, worst_tier
from drives.drive_models import DriveContext
from drives.storage_stack import read_storage_facts
from system_utils import clock


@dataclass
class StorageCheck:
    findings: list[StorageFinding]
    # Why a destructive operation must not run, given the acknowledged keys; None if it may.
    refusal: str | None
    in_use: bool                 # refused whatever is acknowledged
    unacknowledged: list[str]    # member keys still to acknowledge
    read_at: str
    layout: dict | None = None   # analysis.storage_layout, for the confirmation

    def to_dict(self) -> dict:
        return {
            "tier": worst_tier(self.findings),
            "findings": [asdict(f) for f in self.findings],
            "refusal": self.refusal,
            "in_use": self.in_use,
            "unacknowledged": self.unacknowledged,
            "layout": self.layout,
            "read_at": self.read_at,
        }


def check_destructive(context: DriveContext, acknowledged: list[str] | None = None) -> StorageCheck:
    """Read the drive's storage now and judge it for a destructive operation.
    A drive without a block device can't run one (LoggedProcessOperation.supports):
    nothing to find."""
    if context.block_device is None:
        return StorageCheck([], None, False, [], clock.now_iso())
    facts = read_storage_facts(context.block_device, check_exclusive=True)
    findings = classify(facts)
    return StorageCheck(
        findings=findings,
        refusal=refusal_reason(findings, acknowledged),
        in_use=any(f.tier == IN_USE for f in findings),
        unacknowledged=[f.key for f in unacknowledged_members(findings, acknowledged)],
        read_at=clock.iso(facts.read_at),
        layout=storage_layout(facts, findings),
    )

"""
analysis.health.factors.self_test — A self-test the drive failed and hasn't
since passed: the drive found sectors it can't read. Only a pass that covered
as much clears a failure: a long test clears any, a short one only a short
one, as it reads too little of the disk to say a long test's bad sector is
gone. A failure since cleared is left to the sector counts.
"""

from analysis.health.model import DRIVE, Factor, HealthFacts

FAILED = 30
WEIGHT = 0.35


def _is_long(row: dict) -> bool:
    """ATA "Extended offline"/"Extended captive", SCSI "Background long"/
    "Foreground long"."""
    label = row.get("label", "").lower()
    return "extended" in label or "long" in label


def _kind(row: dict) -> str:
    """What a test covers, however it was run (in the background or not)."""
    label = row.get("label", "").lower()
    if _is_long(row):
        return "long"
    return "short" if "short" in label else label


def _passed(row: dict) -> bool:
    # A test still running is logged without a failure, but hasn't passed.
    return row.get("drive_report") == "ok" and "in progress" not in row.get("value", "").lower()


class SelfTest:
    name = "self_test"

    def evaluate(self, facts: HealthFacts) -> list[Factor]:
        cleared: set[str] = set()       # kinds of test passed since
        for i, row in enumerate(facts.self_test_log):      # newest first
            if row.get("drive_report") == "failed" and not cleared & {"long", _kind(row)}:
                return [self._factor(row, latest=i == 0)]
            if _passed(row):
                cleared.add(_kind(row))
        return []

    @staticmethod
    def _factor(row: dict, latest: bool) -> Factor:
        value = f"{row.get('label', 'Self-test')}: {row.get('value', 'failed')}"
        return Factor(
            key="self_test", kind=DRIVE,
            label="Latest self-test failed" if latest else "Failed self-test not passed since",
            value=value, standalone=FAILED, weight=WEIGHT,
        )

    def signal_curves(self) -> dict:
        return {}

    def history_needs(self) -> dict:
        return {}

"""
operations.catalog.smart_self_test_readers — Reading self-test state from smartctl's JSON.

Every drive self-test is started (`smartctl -t`), aborted (`-X`) and polled
(`-a -j`) the same way; only where `smartctl -a -j` reports the test's state
differs by interface. Each reader here answers the same few questions for one
interface, so SmartSelfTestOperation can run one procedure for all of them:

  - ATA (HDD/SSD): `ata_smart_data.self_test.status`, whose `remaining_percent`
    counts down while a test runs, and the `ata_smart_self_test_log` table.
  - SCSI/SAS: `scsi_self_test_0..N`; only a bool while running. smartctl's
    JSON (7.4) has no percent-complete for an in-progress SCSI self-test, but its
    text output does ("Self-test execution status: 13% of test remaining"), so
    the operation reads that from `smartctl -l selftest` while a test runs
    (progress_in_text / percent_from_text). The drive also states how long a
    Long test takes (`scsi_extended_self_test_seconds`), a fallback estimate.
  - NVMe: `nvme_self_test_log`, with the running operation's code and percent
    and a table of finished tests.

Readers are pure functions of smartctl's output: they make no smartctl calls
and hold no state. Not OperationBase subclasses, so operation_registry.discover() ignores
this module.
"""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass

from analysis.self_tests import unwrap_ata_hours
from drives.collector.probes.telemetry.smartctl_self_test_log import SCSI_HOURS_SATURATED
from drives.drive_models import DriveType
from drives.tools.smartctl import SelfTestType


@dataclass(frozen=True)
class Running:
    """A self-test is in progress."""
    percent: float | None   # None when the drive doesn't report it (SAS)
    message: str


@dataclass(frozen=True)
class Finished:
    """No self-test is running; this is the outcome the drive reports."""
    result: str     # the drive's own wording, e.g. "Completed without error"
    passed: bool


class SelfTestReader(ABC):
    """Reads one interface's self-test state from `smartctl -a -j` output."""

    # Self-test types this interface implements (conveyance is ATA-only).
    test_types: frozenset[SelfTestType]
    # True if a running test's percent is only in smartctl's text output, so
    # the operation reads `smartctl -l selftest` for percent_from_text().
    progress_in_text = False

    def drive_offers(self, capabilities: dict | None, test_type: SelfTestType) -> bool:
        """Whether the drive itself says it can run test_type, from its
        DriveContext.smart_capabilities. True when it doesn't say."""
        return True

    def percent_from_text(self, text: str) -> float | None:
        """Percent complete of a running test, from `smartctl -l selftest` text."""
        return None

    def expected_seconds(self, data: dict, test_type: SelfTestType) -> float | None:
        """How long the drive says a test_type test takes, if it says. Only used
        when there is no percent to estimate from."""
        return None

    def reports_status(self, data: dict) -> bool:
        """Whether data holds this interface's self-test state at all. Without
        it, status() would read a missing field as a finished, failed test.
        SCSI can't tell: a drive with an empty log has no scsi_self_test_0."""
        return True

    @abstractmethod
    def status(self, data: dict) -> Running | Finished:
        """The drive's current self-test state. Finished may still be a previous
        test's result; the operation decides whether it belongs to this run."""

    @abstractmethod
    def log(self, data: dict) -> list[dict]:
        """The self-test log entries, newest first. Compared before and after
        the start to see that the drive recorded a new test."""

    @abstractmethod
    def start_hours(self, data: dict) -> int | None:
        """Power-on hours to record at the start, to recognise this test again
        after a backend restart (see running_hours / completed_at)."""

    @abstractmethod
    def running_hours(self, data: dict) -> int | None:
        """Hours stamped on the running test, if the drive reports any: the start
        hour or a later one. 0 or None means unknown; a non-zero value before the
        start means another test is running."""

    @abstractmethod
    def completed_at(self, data: dict, start_hours: int, test_type: SelfTestType,
                     log_before: list[dict] | None = None) -> Finished | None:
        """The finished log entry recorded for a test_type test started at start_hours, if any."""


def log_has_new_entry(before: list[dict], after: list[dict]) -> bool:
    """True if the self-test log gained an entry since `before` was read.

    Entries carry no unique id and the log can hold identical rows (same type,
    result and hour), so a new entry is seen as the log growing, or, once the
    log is full and rotating, as its contents changing.
    """
    if len(after) > len(before):
        return True
    return len(after) == len(before) and after != before


def _ata_scsi_passed(result: str) -> bool:
    # Drives word success differently: "Completed" (SAS), "completed without error" (ATA).
    return "without error" in result.lower() or result == "Completed"


# ATA self-test log type codes per test: offline, then the same test run captive.
_ATA_TYPE_CODES = {SelfTestType.SHORT: (1, 129), SelfTestType.LONG: (2, 130), SelfTestType.CONVEYANCE: (3, 131)}
# ATA log status values whose high nibble is 0xF are a test still running.
_ATA_IN_PROGRESS = 0xF


# The ata_smart_data.capabilities flag that says whether a drive has each test
# type. Conveyance is optional: e.g. HGST/WD Ultrastars (and drives built on
# them) answer a conveyance start with "Conveyance Self-test functions not supported".
_ATA_CAPABILITY_FLAGS = {
    SelfTestType.SHORT: "self_tests_supported",
    SelfTestType.LONG: "self_tests_supported",
    SelfTestType.CONVEYANCE: "conveyance_self_test_supported",
}


class AtaReader(SelfTestReader):
    test_types = frozenset({SelfTestType.SHORT, SelfTestType.LONG, SelfTestType.CONVEYANCE})

    def drive_offers(self, capabilities: dict | None, test_type: SelfTestType) -> bool:
        # Only a flag the drive reports as false rules a test out: one not read
        # yet, or not in the report, is left for the drive to answer.
        return (capabilities or {}).get(_ATA_CAPABILITY_FLAGS[test_type]) is not False

    def reports_status(self, data: dict) -> bool:
        return "status" in data.get("ata_smart_data", {}).get("self_test", {})

    def status(self, data: dict) -> Running | Finished:
        status = data.get("ata_smart_data", {}).get("self_test", {}).get("status", {})
        remaining = status.get("remaining_percent")
        if remaining is None:
            result = status.get("string", "Unknown")
            return Finished(result, _ata_scsi_passed(result))
        return Running(max(0.0, 100.0 - remaining), status.get("string", "In progress"))

    def log(self, data: dict) -> list[dict]:
        return data.get("ata_smart_self_test_log", {}).get("standard", {}).get("table", [])

    def start_hours(self, data: dict) -> int | None:
        # Some ATA drives show the in-progress log entry as "NOW" (JSON:
        # lifetime_hours=0) until the test completes, so the log can't be relied
        # on at start. The top-level power_on_time.hours is always populated; the
        # completed entry is stamped with it or a later hour (see completed_at).
        return data.get("power_on_time", {}).get("hours")

    def running_hours(self, data: dict) -> int | None:
        # Only an in-progress entry is the running test. Some drives (seen on an
        # HP MB3000GCVBT) don't list a running test at all, so table[0] is the
        # previous one. In-progress entries read 0 ("NOW") on some drives; a
        # Seagate Exos X16 stamps the current hour, updated as the test runs.
        table = self.log(data)
        if not table or table[0].get("status", {}).get("value", 0) >> 4 != _ATA_IN_PROGRESS:
            return None
        hours = table[0].get("lifetime_hours")
        return unwrap_ata_hours(hours, _poh(data)) if hours else hours

    def completed_at(self, data: dict, start_hours: int, test_type: SelfTestType,
                     log_before: list[dict] | None = None) -> Finished | None:
        # The newest finished entry of this type, if stamped at or after the start.
        # Not an exact match: an HP MB3000GCVBT stamps the hour the test ended
        # (a long test started at 67443h logged at 67448h), the Exos the start hour.
        # Log hours are 16 bits, so unwrap them against the current hours.
        codes = _ATA_TYPE_CODES[test_type]
        for entry in self.log(data):
            hours = entry.get("lifetime_hours")
            status = entry.get("status", {})
            if (entry.get("type", {}).get("value") not in codes or hours is None
                    or status.get("value", 0) >> 4 == _ATA_IN_PROGRESS):
                continue
            if unwrap_ata_hours(hours, _poh(data)) < start_hours:
                return None
            result = status.get("string", "Unknown")
            return Finished(result, _ata_scsi_passed(result))
        return None


def _poh(data: dict) -> int | None:
    return data.get("power_on_time", {}).get("hours")


# SCSI self-test codes per test: background, then foreground.
_SCSI_TYPE_CODES = {SelfTestType.SHORT: (1, 5), SelfTestType.LONG: (2, 6)}

# smartctl's line for a running SCSI self-test, e.g. "Self-test execution status:\t\t13% of test remaining".
_SCSI_REMAINING = re.compile(r"^Self-test execution status:\s+(\d+)% of test remaining", re.MULTILINE)


class ScsiReader(SelfTestReader):
    test_types = frozenset({SelfTestType.SHORT, SelfTestType.LONG})
    progress_in_text = True

    def percent_from_text(self, text: str) -> float | None:
        match = _SCSI_REMAINING.search(text)
        return max(0.0, 100.0 - int(match.group(1))) if match else None

    def expected_seconds(self, data: dict, test_type: SelfTestType) -> float | None:
        # SCSI only defines a duration for the extended (Long) test.
        if test_type != SelfTestType.LONG:
            return None
        return data.get("scsi_extended_self_test_seconds") or None

    def status(self, data: dict) -> Running | Finished:
        entry = data.get("scsi_self_test_0", {})
        result = entry.get("result", {})
        if entry.get("self_test_in_progress"):
            return Running(None, result.get("string", "In progress"))
        text = result.get("string", "Unknown")
        return Finished(text, _ata_scsi_passed(text))

    def log(self, data: dict) -> list[dict]:
        entries = []
        while (entry := data.get(f"scsi_self_test_{len(entries)}")) is not None:
            entries.append(entry)
        return entries

    def start_hours(self, data: dict) -> int | None:
        # SAS in-progress entries carry no hours, so use the drive's current
        # power-on hours; the finished entry is stamped with the same value.
        return data.get("power_on_time", {}).get("hours")

    def running_hours(self, data: dict) -> int | None:
        # Past 65,535 hours the log stamps 65535, which says nothing about when.
        hours = data.get("scsi_self_test_0", {}).get("power_on_time", {}).get("hours")
        return None if hours is not None and hours >= SCSI_HOURS_SATURATED else hours

    def completed_at(self, data: dict, start_hours: int, test_type: SelfTestType,
                     log_before: list[dict] | None = None) -> Finished | None:
        # The newest entry, if it's a test_type test stamped with the start hour.
        # Past 65,535 hours every entry reads 65535, so there the proof is the
        # log having gained an entry since log_before (read before the start).
        entry = data.get("scsi_self_test_0", {})
        if entry.get("code", {}).get("value") not in _SCSI_TYPE_CODES[test_type]:
            return None
        hours = entry.get("power_on_time", {}).get("hours")
        if hours is not None and hours >= SCSI_HOURS_SATURATED:
            if log_before is None or not log_has_new_entry(log_before, self.log(data)):
                return None
        elif hours != start_hours:
            return None
        result = entry.get("result", {}).get("string", "Unknown")
        return Finished(result, _ata_scsi_passed(result))


# NVMe current_self_test_operation.value when no test is running.
_NVME_OP_NONE = 0
# NVMe self_test_result.value for a test that completed without error.
_NVME_RESULT_PASS = 0


class NvmeReader(SelfTestReader):
    # Field names and meanings are carried over from the previous NVMe
    # operation; no real NVMe self-test output has been captured to test them yet.

    test_types = frozenset({SelfTestType.SHORT, SelfTestType.LONG})

    def reports_status(self, data: dict) -> bool:
        return "nvme_self_test_log" in data

    def status(self, data: dict) -> Running | Finished:
        log = data.get("nvme_self_test_log", {})
        operation = log.get("current_self_test_operation", {})
        if operation.get("value", _NVME_OP_NONE) != _NVME_OP_NONE:
            pct = log.get("current_self_test_completion_percent")
            return Running(float(pct) if pct is not None else None, operation.get("string", "In progress"))
        table = self.log(data)
        if not table:
            return Finished("Unknown (no log entry)", False)
        return self._finished(table[0])

    def log(self, data: dict) -> list[dict]:
        return data.get("nvme_self_test_log", {}).get("table", [])

    def start_hours(self, data: dict) -> int | None:
        # UNVERIFIED: if NVMe drives only add a log entry when a test finishes,
        # table[0] at start is the previous test, and completed_at() after a
        # restart would match that test rather than ours. Needs real output
        # captured before, during and after an NVMe self-test to settle.
        table = self.log(data)
        return table[0].get("power_on_hours") if table else None

    def running_hours(self, data: dict) -> int | None:
        table = self.log(data)
        return table[0].get("power_on_hours") if table else None

    def completed_at(self, data: dict, start_hours: int, test_type: SelfTestType,
                     log_before: list[dict] | None = None) -> Finished | None:
        for entry in self.log(data):
            if entry.get("power_on_hours") == start_hours:
                return self._finished(entry)
        return None

    @staticmethod
    def _finished(entry: dict) -> Finished:
        result = entry.get("self_test_result", {})
        return Finished(result.get("string", "Unknown"), result.get("value", -1) == _NVME_RESULT_PASS)


_READERS: dict[DriveType, SelfTestReader] = {
    DriveType.HDD: AtaReader(),
    DriveType.SSD: AtaReader(),
    DriveType.SAS: ScsiReader(),
    DriveType.NVME: NvmeReader(),
}


def reader_for(drive_type: DriveType) -> SelfTestReader | None:
    """The reader for a drive's interface, or None if it has no self-test support."""
    return _READERS.get(drive_type)

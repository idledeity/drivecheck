import json
import logging
import subprocess
from dataclasses import dataclass
from enum import Enum

from drives.tools.timeout import get_timeout

logger = logging.getLogger(__name__)


class SelfTestType(Enum):
    """Self-test mode passed to `smartctl -t`."""
    SHORT = "short"
    LONG = "long"
    CONVEYANCE = "conveyance"


@dataclass
class SmartctlResult:
    """Result of a smartctl action command (start/abort self-test) run without -j."""
    success: bool
    message: str  # smartctl's own text output, version/copyright banner stripped


def run_smartctl(*args) -> dict:
    """Invoke smartctl -j with the given args and return parsed JSON.

    smartctl uses exit codes as a bitmask to signal drive-level error conditions
    (see smartctl(8) EXIT STATUS). A non-zero exit does not necessarily mean the
    command failed — bits 0-1 indicate command errors, bits 2-6 indicate drive
    health findings. Callers that need to distinguish these should inspect
    result.returncode; this wrapper does not raise on non-zero exits so that
    partial JSON output (still returned on most error codes) is not lost.

    Subject to the ambient timeout set by drives.tools.timeout.ProbeTimeout. If
    exceeded, returns {} — callers read fields via .get() with defaults, so a
    timed-out probe degrades to "unknown" rather than raising.
    """
    logger.debug("smartctl -j %s", " ".join(args))
    try:
        result = subprocess.run(
            ["sudo", "-n", "smartctl", "-j"] + list(args),
            capture_output=True,
            text=True,
            timeout=get_timeout(),
        )
    except subprocess.TimeoutExpired:
        logger.warning("smartctl timed out: %s", " ".join(args))
        return {}
    return json.loads(result.stdout)


# Oldest smartctl whose JSON has what DriveCheck reads. 7.3 added most SCSI/SAS
# fields (the self-test log, start-stop counter, extended self-test duration);
# 7.4 restored SAS drives' "temperature", which 7.3 named "scsi_temperature".
# 7.2 (Ubuntu 22.04, Debian 11, RHEL 9) has none of them, so SAS self-tests fail.
MIN_VERSION = (7, 4)


def version() -> tuple[int, ...] | None:
    """The version of the smartctl `sudo smartctl` runs, or None if unknown."""
    try:
        found = run_smartctl("--version").get("smartctl", {}).get("version")
    except (OSError, ValueError) as e:
        logger.warning("could not read the smartctl version: %s", e)
        return None
    return tuple(found) if found else None


def outdated_version() -> tuple[int, ...] | None:
    """Reads and logs the smartctl version; returns it if older than
    MIN_VERSION, else None (also when the version can't be read)."""
    found = version()
    if found is None:
        logger.warning("could not tell which smartctl version is installed")
        return None
    have, need = ".".join(map(str, found)), ".".join(map(str, MIN_VERSION))
    if found < MIN_VERSION:
        logger.warning("smartctl %s is older than %s: SAS self-tests will fail", have, need)
        return found
    logger.info("smartctl %s", have)
    return None


def scan() -> dict:
    """smartctl --scan-open: discover attached drives with correct access types.

    --scan-open opens each device to detect its real protocol (e.g. SAT for
    SATA drives behind a SAS HBA) instead of guessing from the device path.
    Without this, SATA-over-SAS drives get type=scsi, causing all probes to
    run under -d scsi and return no ATA model/attributes data.
    """
    return run_smartctl("--scan-open")


def info(device_name: str, access_type: str) -> dict:
    """smartctl -i: read static identity fields for a single drive."""
    return run_smartctl("-i", "-d", access_type, device_name)


def attributes_all(device_name: str, access_type: str) -> dict:
    """smartctl -a: read SMART attributes and health status for a single drive."""
    return run_smartctl("-a", "-d", access_type, device_name)


def full_read(device_name: str, access_type: str) -> dict:
    """smartctl -x -a: everything smartctl can read — -a plus the extended logs
    (device statistics, SCT status, PHY event counters, SAS background scan
    and port pages). Plain -x on ATA reports the extended self-test and error
    logs instead of the standard ones; adding -a keeps both, so readers of
    ata_smart_self_test_log.standard still work."""
    return run_smartctl("-x", "-a", "-d", access_type, device_name)


def attributes_and_health(device_name: str, access_type: str, logs: tuple[str, ...] = ()) -> dict:
    """smartctl -A -H: SMART attributes and the drive's health verdict, without
    the logs -a also reads (self-test, error, selective), plus -l <log> for
    each of logs (e.g. "error", which on SCSI/SAS is the read/write error
    counter log, but on ATA the error log)."""
    args = ["-A", "-H"] + [arg for log in logs for arg in ("-l", log)]
    return run_smartctl(*args, "-d", access_type, device_name)


def attributes_only(device_name: str, access_type: str) -> dict:
    """smartctl -A: read SMART attributes only (lighter than -a; no logs)."""
    return run_smartctl("-A", "-d", access_type, device_name)


def sct_temperature(device_name: str, access_type: str) -> dict:
    """smartctl -l scttempsts: an ATA drive's SCT status (current temperature
    and the power cycle's max) and nothing else."""
    return run_smartctl("-l", "scttempsts", "-d", access_type, device_name)


def _run_smartctl_action(*args) -> SmartctlResult:
    """Invoke smartctl without -j and return success plus cleaned human-readable output.

    Action commands like -t/-X sometimes explain a pre-flight failure (e.g.
    refusing to start a test while one's already running) only as plain text on
    stdout — that explanation is entirely absent from -j output (confirmed: -j
    gives exit_status=-1 with no "messages" at all for that case). So unlike
    run_smartctl(), these calls skip JSON and surface smartctl's real message.
    """
    logger.debug("smartctl %s", " ".join(args))
    try:
        result = subprocess.run(
            ["sudo", "-n", "smartctl"] + list(args),
            capture_output=True,
            text=True,
            timeout=get_timeout(),
        )
    except subprocess.TimeoutExpired:
        logger.warning("smartctl timed out: %s", " ".join(args))
        return SmartctlResult(success=False, message="smartctl timed out")

    lines = [
        line.strip() for line in result.stdout.splitlines()
        if line.strip() and not line.startswith("smartctl ") and not line.startswith("Copyright")
    ]
    success = result.returncode == 0
    message = " ".join(lines)
    if not success:
        logger.warning("smartctl action failed (exit %d): %s", result.returncode, message)
    return SmartctlResult(success=success, message=message)


def self_test_start(device_name: str, access_type: str, test_type: SelfTestType) -> SmartctlResult:
    """smartctl -t <test_type>: start a SMART self-test."""
    logger.info("starting %s self-test on %s", test_type.value, device_name)
    return _run_smartctl_action("-t", test_type.value, "-d", access_type, device_name)


def self_test_abort(device_name: str, access_type: str) -> SmartctlResult:
    """smartctl -X: abort whatever SMART self-test is currently running on the drive."""
    logger.info("aborting self-test on %s", device_name)
    return _run_smartctl_action("-X", "-d", access_type, device_name)


def self_test_log_text(device_name: str, access_type: str) -> str | None:
    """smartctl -l selftest, as text: the self-test log plus, on SCSI/SAS, the
    "Self-test execution status: NN% of test remaining" line for a running
    test. smartctl 7.4's -j output leaves that percentage out entirely, so this
    is the only way to read a SAS test's progress. None if smartctl timed out."""
    args = ["-l", "selftest", "-d", access_type, device_name]
    logger.debug("smartctl %s", " ".join(args))
    try:
        result = subprocess.run(
            ["sudo", "-n", "smartctl"] + args,
            capture_output=True,
            text=True,
            timeout=get_timeout(),
        )
    except subprocess.TimeoutExpired:
        logger.warning("smartctl timed out: %s", " ".join(args))
        return None
    return result.stdout

"""
operations.catalog.smart_self_test_base — The self-test procedure for every drive.

ATA, SCSI/SAS and NVMe self-tests are all started with `smartctl -t`, aborted
with `smartctl -X` and polled with `smartctl -a -j`; only where that JSON
reports progress and results differs. That reading is done by the per-interface
readers in smart_self_test_readers, picked from the drive type, so this one
class runs the whole procedure for all of them. SAS is the one exception to
JSON-only polling: its percent is only in smartctl's text output, so while a SAS
test runs each poll also reads `smartctl -l selftest`.

`test_type` is left as an abstract property, so this class still has an
unimplemented abstractmethod and operation_registry.discover() skips it via
inspect.isabstract(), even though it lives in operations/catalog alongside the
concrete short/long/conveyance operations that subclass it and set `test_type`.

Result attribution
------------------
Right after the start, a drive may still report the previous test's result.
A finished-looking status is only accepted with proof that it belongs to this
job's test: the test was seen running, or the self-test log gained an entry
since the start.

Restart reattachment
--------------------
The actual self-test runs on the drive's own firmware — there is no OS process
to track.  After a backend restart we re-query `smartctl -a` and correlate the
in-progress (or just-finished) test against the *power-on-hours* recorded when
the test started.  This guards against misattributing a completely different
test (started by the user or another tool while the backend was down) to the
old DriveCheck job.

Three reattach outcomes:
  1. Test still in progress + hours match → resume polling.
  2. No test in progress, log entry's hours match → test finished during
     downtime; recover the pass/fail result from the log entry.
  3. Hours don't match (or nothing found) → mark job INTERRUPTED.
"""

import logging
import threading
from abc import abstractmethod

from drives.drive_models import DriveContext
from drives.tools import smartctl
from drives.tools.smartctl import SelfTestType
from drives.tools.timeout import ProbeTimeout
from operations.catalog.smart_self_test_readers import Finished, Running, SelfTestReader, reader_for
from operations.estimate import DriveFacts, Estimate, stated_self_test_seconds
from operations.operation import OperationBase, OperationCancelled, OperationProgress, ReattachFailed

logger = logging.getLogger(__name__)

_POLL_INTERVAL_SECONDS = 30
_SMARTCTL_CALL_TIMEOUT_SECONDS = 30
# How many polls a finished-looking status may go unconfirmed (test never seen
# running, no new self-test log entry) before the job fails rather than passes.
_UNCONFIRMED_POLL_LIMIT = 10
# How many polls in a row may get no self-test state back (a smartctl timeout,
# the drive gone or not answering) before the job fails. One missed poll is
# not a result: read as one, it would fail a Long test hours in.
_NO_ANSWER_POLL_LIMIT = 10


def _no_answer(data: dict, reader: SelfTestReader) -> str | None:
    """Why data says nothing about the self-test, or None if it does: smartctl
    timed out (empty), couldn't open the device or parse its arguments (exit
    status bits 0-1), or the drive left its self-test state out."""
    if not data:
        return "smartctl timed out"
    if data.get("smartctl", {}).get("exit_status", 0) & 0b11:
        errors = [m.get("string", "") for m in data["smartctl"].get("messages", []) if m.get("severity") == "error"]
        return errors[0] if errors else "smartctl could not open the drive"
    if not reader.reports_status(data):
        return "the drive did not report its self-test status"
    return None


def _log_has_new_entry(before: list[dict], after: list[dict]) -> bool:
    """True if the self-test log gained an entry since `before` was read.

    Entries carry no unique id and the log can hold identical rows (same type,
    result and hour), so a new entry is seen as the log growing, or, once the
    log is full and rotating, as its contents changing.
    """
    if len(after) > len(before):
        return True
    return len(after) == len(before) and after != before


class SmartSelfTestOperation(OperationBase):
    """Starts a drive self-test and polls smartctl until it finishes."""

    category = "Test"
    tool = "smartctl"

    @property
    @abstractmethod
    def test_type(self) -> SelfTestType:
        """Self-test mode this operation starts. Set by subclasses."""

    def __init__(self):
        self._cancel_event = threading.Event()
        self._percent: float | None = 0.0
        # The drive's stated test duration, reported only while there is no percent.
        self._expected_seconds: float | None = None
        self._message: str | None = "Queued"
        self._start_hours: int | None = None    # power-on-hours at test start (for reattach)
        self._reader: SelfTestReader | None = None
        # Evidence that the result we read belongs to this job's test, not an
        # earlier one: we saw it running, or the log gained an entry since start.
        self._seen_running = False
        self._log_before_start: list[dict] = []

    @classmethod
    def supports(cls, context: DriveContext) -> bool:
        reader = reader_for(context.traits.drive_type)
        return (reader is not None and cls.test_type in reader.test_types
                and reader.drive_offers(context.smart_capabilities, cls.test_type))

    @classmethod
    def estimate(cls, context: DriveContext, params: dict, facts: DriveFacts) -> Estimate | None:
        last = next((r for r in facts.past_runs if r.operation is cls), None)
        if last is not None:
            return Estimate(last.seconds, "How long its last run on this drive took.")
        stated = stated_self_test_seconds(facts.smartctl, cls.test_type)
        if stated:
            return Estimate(stated, "The time the drive states for this test.")
        return None

    @classmethod
    def bytes_moved(cls, result: dict, params: dict, capacity: int | None) -> int | None:
        # A Long test reads the whole surface, so its time gives the drive's speed.
        return capacity if cls.test_type == SelfTestType.LONG else None

    @classmethod
    def summarize(cls, result: dict) -> str | None:
        text = result["result"]
        return f"Self-test: {text[:1].upper()}{text[1:]}"

    def run(self, context: DriveContext, params: dict) -> dict:
        if self._cancel_event.is_set():
            raise OperationCancelled()

        device = context.descriptor.device_name
        access_type = context.descriptor.access_type
        reader = self._use_reader(context)

        self._message = "Starting"
        with ProbeTimeout(_SMARTCTL_CALL_TIMEOUT_SECONDS):
            before = smartctl.attributes_all(device, access_type)
        # The log read here is what a new entry is judged against: an empty
        # read would make any old entry look like this test's.
        if (reason := _no_answer(before, reader)) is not None:
            self._message = "Failed"
            raise RuntimeError(f"could not read the self-test state on {device} before starting: {reason}")
        self._log_before_start = reader.log(before)
        with ProbeTimeout(_SMARTCTL_CALL_TIMEOUT_SECONDS):
            start_result = smartctl.self_test_start(device, access_type, self.test_type)
        if not start_result.success:
            self._message = "Failed"
            raise RuntimeError(start_result.message or "smartctl failed to start self-test")

        # Try to capture start_hours immediately so reattach works even within
        # the first 30-second poll interval.  Some drives take a moment to
        # update their self-test log after the test starts, so if the hours
        # aren't visible yet we fall back to capturing on the first poll.
        with ProbeTimeout(_SMARTCTL_CALL_TIMEOUT_SECONDS):
            initial_data = smartctl.attributes_all(device, access_type)
        self._seen_running = isinstance(reader.status(initial_data), Running)
        self._start_hours = reader.start_hours(initial_data)
        if self._start_hours is not None:
            self._save_reattach()

        return self._poll_until_done(device, access_type, capture_start_hours=self._start_hours is None)

    def reattach(self, context: DriveContext, params: dict, reattach_data: dict) -> dict:
        device = context.descriptor.device_name
        access_type = context.descriptor.access_type
        reader = self._use_reader(context)
        poh_expected = reattach_data.get("start_hours")

        if poh_expected is None:
            raise ReattachFailed("power-on-hours not captured before restart — cannot confirm which self-test to resume")

        self._message = "Checking"
        logger.info("reattaching to self-test on %s (expected start hours: %s)", device, poh_expected)

        with ProbeTimeout(_SMARTCTL_CALL_TIMEOUT_SECONDS):
            data = smartctl.attributes_all(device, access_type)

        if (reason := _no_answer(data, reader)) is not None:
            raise ReattachFailed(f"could not read the self-test state on {device}: {reason}")

        if isinstance(reader.status(data), Running):
            # Stamped before our start means a different test is running. A later
            # stamp is still ours (an Exos X16 stamps its running entry with the
            # current hour), and 0/None can't be verified but is accepted rather
            # than failing a valid reattach (see SelfTestReader.running_hours).
            current_poh = reader.running_hours(data)
            if current_poh and current_poh < poh_expected:
                raise ReattachFailed(
                    f"a different self-test is now in progress on {device} "
                    f"(expected start hours {poh_expected}, found {current_poh})"
                )
            self._start_hours = poh_expected
            self._seen_running = True
            logger.info("reattached to in-progress self-test on %s", device)
            return self._poll_until_done(device, access_type, capture_start_hours=False)

        finished = reader.completed_at(data, poh_expected, self.test_type)
        if finished is not None:
            logger.info("self-test on %s finished during downtime: %s", device, finished.result)
            return self._finalize(device, finished)

        raise ReattachFailed(
            f"could not confirm previous self-test on {device} — it may have completed, "
            "been aborted, or been replaced by a different test while the backend was down"
        )

    def _use_reader(self, context: DriveContext) -> SelfTestReader:
        reader = reader_for(context.traits.drive_type)
        if reader is None:  # supports() keeps these drives from getting the job
            raise RuntimeError(f"no self-test support for {context.traits.drive_type} drives")
        self._reader = reader
        return reader

    def _poll_until_done(self, device: str, access_type: str, capture_start_hours: bool) -> dict:
        """Poll smartctl until the self-test reaches a terminal state."""
        reader = self._reader
        first_poll = True
        unconfirmed_polls = 0
        missed_polls = 0
        log_seen = bool(self._log_before_start)
        while True:
            if self._cancel_event.wait(_POLL_INTERVAL_SECONDS):
                with ProbeTimeout(_SMARTCTL_CALL_TIMEOUT_SECONDS):
                    smartctl.self_test_abort(device, access_type)
                self._message = "Cancelled"
                raise OperationCancelled()

            with ProbeTimeout(_SMARTCTL_CALL_TIMEOUT_SECONDS):
                data = smartctl.attributes_all(device, access_type)

            if (reason := _no_answer(data, reader)) is not None:
                missed_polls += 1
                logger.warning("self-test poll for %s got no answer (%d of %d): %s",
                               device, missed_polls, _NO_ANSWER_POLL_LIMIT, reason)
                if missed_polls >= _NO_ANSWER_POLL_LIMIT:
                    self._message = "Failed"
                    raise RuntimeError(f"lost contact with {device}: no self-test status for "
                                       f"{missed_polls} polls in a row ({reason})")
                self._message = "Drive not answering"
                continue
            missed_polls = 0

            if first_poll and capture_start_hours:
                self._start_hours = reader.start_hours(data)
                self._save_reattach()
                first_poll = False

            status = reader.status(data)
            if isinstance(status, Running):
                percent = status.percent
                if percent is None and reader.progress_in_text:
                    with ProbeTimeout(_SMARTCTL_CALL_TIMEOUT_SECONDS):
                        text = smartctl.self_test_log_text(device, access_type)
                    percent = reader.percent_from_text(text) if text else None
                self._percent, self._message = percent, status.message
                self._expected_seconds = reader.expected_seconds(data, self.test_type) if percent is None else None
                self._seen_running = True
                logger.debug("self-test poll for %s: percent=%s message=%s", device, self._percent, self._message)
                continue

            # A finished-looking status may still be the previous test's result
            # if the drive hasn't registered ours yet — only accept it with proof.
            log = reader.log(data)
            log_seen = log_seen or bool(log)
            if not self._seen_running and not _log_has_new_entry(self._log_before_start, log):
                unconfirmed_polls += 1
                if unconfirmed_polls >= _UNCONFIRMED_POLL_LIMIT:
                    self._message = "Failed"
                    # An empty log throughout is worth saying: the drive may not
                    # be returning its log at all (a failing SAS drive whose log
                    # page fails smartctl's sanity check), not just missing ours.
                    log_text = ("no new self-test log entry appeared" if log_seen else
                                "the drive's self-test log listed no tests at all, old or new")
                    raise RuntimeError(
                        f"could not confirm the self-test ran on {device}: it was never reported "
                        f"in progress and {log_text} (status: {status.result})"
                    )
                self._message = "Waiting for the drive to report the test"
                continue

            return self._finalize(device, status)

    def _finalize(self, device: str, finished: Finished) -> dict:
        """Set terminal progress state and return the result dict (or raise on failure)."""
        self._percent = 100.0
        self._expected_seconds = None
        if finished.passed:
            self._message = "Done"
            logger.info("self-test on %s completed: %s", device, finished.result)
            return {"device": device, "test_type": self.test_type.value, "result": finished.result}
        self._message = "Failed"
        raise RuntimeError(f"self-test ended: {finished.result}")

    def get_reattach_data(self) -> dict | None:
        if self._start_hours is None:
            return None
        return {"start_hours": self._start_hours}

    def get_progress(self) -> OperationProgress:
        return OperationProgress(percent=self._percent, message=self._message, expected_seconds=self._expected_seconds)

    def cancel(self) -> None:
        self._cancel_event.set()

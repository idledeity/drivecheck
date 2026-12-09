"""SMART self-test result attribution.

Right after a self-test is started, the drive may still report the previous
test's result. These tests feed scripted `smartctl -a` responses and check that
a finished-looking status only passes when there is proof it belongs to the
test this job started.
"""

import json
from pathlib import Path

import pytest

from drives.drive_models import DriveContext, DriveDescriptor, DriveTraits, DriveType
from drives.tools.smartctl import SelfTestType, SmartctlResult
from operations.catalog import smart_self_test_base
from operations.catalog.smart_self_test_conveyance import SmartSelfTestConveyanceOperation
from operations.catalog.smart_self_test_long import SmartSelfTestLongOperation
from operations.catalog.smart_self_test_readers import AtaReader, ScsiReader, log_has_new_entry
from operations.catalog.smart_self_test_short import SmartSelfTestShortOperation
from operations.operation import OperationCancelled, ReattachFailed

DEVICE = "/dev/sdz"


# ---------------------------------------------------------------------------
# smartctl JSON builders (shapes taken from real drives)
# ---------------------------------------------------------------------------

def _scsi_entry(result="Completed", hours=48154, code="Background long"):
    return {
        "code": {"value": 2, "string": code},
        "result": {"value": 0, "string": result},
        "power_on_time": {"hours": hours, "aka": "accumulated_power_on_hours"},
    }


def _scsi(entries, in_progress=False, poh=51326):
    data = {"power_on_time": {"hours": poh}}
    for i, entry in enumerate(entries):
        data[f"scsi_self_test_{i}"] = dict(entry)
    if in_progress:
        data["scsi_self_test_0"]["self_test_in_progress"] = True
    return data


def _ata_entry(status="Completed without error", hours=20512):
    return {"type": {"string": "Extended offline"}, "status": {"string": status, "passed": True}, "lifetime_hours": hours}


def _ata(table, remaining=None, status="completed without error", poh=20512):
    st = {"value": 0, "string": status, "passed": True}
    if remaining is not None:
        st = {"value": 240 + remaining // 10, "string": f"in progress, {remaining}% remaining", "remaining_percent": remaining}
    return {
        "power_on_time": {"hours": poh},
        "ata_smart_data": {"self_test": {"status": st}},
        "ata_smart_self_test_log": {"standard": {"revision": 1, "count": len(table), "table": table}},
    }


def _context(drive_type):
    return DriveContext(
        guid="g",
        descriptor=DriveDescriptor(device_name=DEVICE, access_type="sat", info_name=DEVICE),
        traits=DriveTraits(drive_type=drive_type),
    )


@pytest.fixture
def smartctl_script(monkeypatch):
    """Script the successive `smartctl -a` responses; the last one repeats."""
    responses: list[dict] = []
    calls = {"n": 0}

    def attributes_all(_device, _access_type):
        i = min(calls["n"], len(responses) - 1)
        calls["n"] += 1
        return responses[i]

    monkeypatch.setattr(smart_self_test_base, "_POLL_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(smart_self_test_base.smartctl, "attributes_all", attributes_all)
    monkeypatch.setattr(
        smart_self_test_base.smartctl, "self_test_start", lambda *_a: SmartctlResult(success=True, message="")
    )
    monkeypatch.setattr(smart_self_test_base.smartctl, "self_test_abort", lambda *_a: SmartctlResult(True, ""))
    # SAS polls also read `smartctl -l selftest` text; none unless a test sets it.
    monkeypatch.setattr(smart_self_test_base.smartctl, "self_test_log_text", lambda *_a: None)
    return responses


def _run(drive_type):
    op = SmartSelfTestLongOperation()
    op._save_reattach_cb = lambda: None
    return op, op.run(_context(drive_type), {})


# ---------------------------------------------------------------------------
# Which drives offer which test
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("drive_type,short_long,conveyance", [
    (DriveType.HDD, True, True),
    (DriveType.SSD, True, True),
    (DriveType.SAS, True, False),
    (DriveType.NVME, True, False),
])
def test_supported_tests_follow_the_drive_interface(drive_type, short_long, conveyance):
    context = _context(drive_type)
    assert SmartSelfTestShortOperation.supports(context) is short_long
    assert SmartSelfTestLongOperation.supports(context) is short_long
    assert SmartSelfTestConveyanceOperation.supports(context) is conveyance


# ata_smart_data.capabilities as smartctl 7.4 reported it for a WDC WD120EDBZ
# and an Ultrastar DC HC520, which have no conveyance test.
NO_CONVEYANCE_CAPABILITIES = {
    "values": [91, 3], "exec_offline_immediate_supported": True, "offline_is_aborted_upon_new_cmd": False,
    "offline_surface_scan_supported": True, "self_tests_supported": True,
    "conveyance_self_test_supported": False, "selective_self_test_supported": True,
    "attribute_autosave_enabled": True, "error_logging_supported": True, "gp_logging_supported": True,
}


def test_conveyance_is_not_offered_to_an_ata_drive_that_says_it_lacks_it():
    context = _context(DriveType.HDD)
    context.smart_capabilities = NO_CONVEYANCE_CAPABILITIES
    assert SmartSelfTestShortOperation.supports(context)
    assert SmartSelfTestLongOperation.supports(context)
    assert not SmartSelfTestConveyanceOperation.supports(context)


def test_an_ata_drive_saying_it_has_no_self_tests_gets_none():
    context = _context(DriveType.HDD)
    context.smart_capabilities = {"self_tests_supported": False, "conveyance_self_test_supported": False}
    assert not SmartSelfTestShortOperation.supports(context)
    assert not SmartSelfTestLongOperation.supports(context)


def test_drives_without_self_test_support_get_none():
    unsupported = [t for t in DriveType if t not in (DriveType.HDD, DriveType.SSD, DriveType.SAS, DriveType.NVME)]
    for drive_type in unsupported:
        assert not SmartSelfTestShortOperation.supports(_context(drive_type))


# ---------------------------------------------------------------------------
# log_has_new_entry
# ---------------------------------------------------------------------------

def test_new_entry_when_log_grows_even_if_rows_are_identical():
    old = [_scsi_entry()] * 3
    assert log_has_new_entry(old, [_scsi_entry()] * 4) is True


def test_no_new_entry_when_log_is_unchanged():
    old = [_scsi_entry()] * 3
    assert log_has_new_entry(old, list(old)) is False


def test_new_entry_when_full_log_rotates():
    old = [_scsi_entry(hours=h) for h in (3, 2, 1)]
    assert log_has_new_entry(old, [_scsi_entry(hours=h) for h in (4, 3, 2)]) is True


# ---------------------------------------------------------------------------
# SAS — the drives with identical July log rows
# ---------------------------------------------------------------------------

STALE_SCSI = [_scsi_entry(result="Completed")] * 3


def test_sas_stale_completed_result_never_passes(smartctl_script):
    # The drive never registers the new test: the log keeps showing the old,
    # identical "Completed" rows. Old code passed this on the first poll.
    smartctl_script.append(_scsi(STALE_SCSI))
    with pytest.raises(RuntimeError, match="could not confirm.*no new self-test log entry appeared"):
        _run(DriveType.SAS)


def test_sas_log_never_listing_any_test_says_so(smartctl_script):
    # A failing SAS drive whose self-test log page fails smartctl's sanity
    # check: every read comes back with no log at all.
    smartctl_script.append(_scsi([]))
    with pytest.raises(RuntimeError, match="self-test log listed no tests at all, old or new"):
        _run(DriveType.SAS)


def test_sas_test_seen_running_then_completed_passes(smartctl_script):
    running = _scsi([_scsi_entry(result="Self test in progress ...", hours=51326)] + STALE_SCSI, in_progress=True)
    done = _scsi([_scsi_entry(result="Completed", hours=51340)] + STALE_SCSI)
    smartctl_script.extend([_scsi(STALE_SCSI), running, running, done])
    op, result = _run(DriveType.SAS)
    assert result["result"] == "Completed"
    assert op.get_progress().message == "Done"


def test_sas_fast_test_never_seen_running_passes_on_new_log_entry(smartctl_script):
    done = _scsi([_scsi_entry(result="Completed", hours=51326)] + STALE_SCSI)
    smartctl_script.extend([_scsi(STALE_SCSI), done])
    _op, result = _run(DriveType.SAS)
    assert result["result"] == "Completed"


def test_sas_new_failed_entry_fails(smartctl_script):
    done = _scsi([_scsi_entry(result="Failed in read element", hours=51326)] + STALE_SCSI)
    smartctl_script.extend([_scsi(STALE_SCSI), done])
    with pytest.raises(RuntimeError, match="Failed in read element"):
        _run(DriveType.SAS)


# ---------------------------------------------------------------------------
# ATA — e.g. a drive whose status already reads "completed without error"
# ---------------------------------------------------------------------------

def test_ata_stale_status_with_empty_log_never_passes(smartctl_script):
    smartctl_script.append(_ata([]))
    with pytest.raises(RuntimeError, match="could not confirm"):
        _run(DriveType.HDD)


def test_ata_test_seen_running_then_completed_passes(smartctl_script):
    smartctl_script.extend([
        _ata([]),
        _ata([], remaining=90),
        _ata([], remaining=40),
        _ata([_ata_entry()], status="completed without error"),
    ])
    op, result = _run(DriveType.HDD)
    assert "without error" in result["result"]
    assert op.get_progress().message == "Done"


def test_ata_late_registration_is_waited_for(smartctl_script):
    # First polls still show the old status; then the drive reports the test.
    smartctl_script.extend([
        _ata([]),
        _ata([]),
        _ata([]),
        _ata([], remaining=50),
        _ata([_ata_entry(status="Completed: read failure")], status="completed: read failure"),
    ])
    with pytest.raises(RuntimeError, match="read failure"):
        _run(DriveType.HDD)


# ---------------------------------------------------------------------------
# Polls that get no self-test state back: a timeout, or the drive pulled
# ---------------------------------------------------------------------------

# Real `smartctl -j -a -d sat` output for a device node that isn't there.
MISSING_DEVICE = json.loads((Path(__file__).parent / "fixtures" / "smart_missing_device.json").read_text())


def test_one_timed_out_poll_mid_test_is_not_a_result(smartctl_script):
    smartctl_script.extend([
        _ata([]),
        _ata([], remaining=90),
        {},
        _ata([], remaining=40),
        _ata([_ata_entry()], status="completed without error"),
    ])
    _op, result = _run(DriveType.HDD)
    assert "without error" in result["result"]


@pytest.mark.parametrize("drive_type,before,running", [
    (DriveType.HDD, _ata([]), _ata([], remaining=90)),
    (DriveType.SAS, _scsi(STALE_SCSI), _scsi([_scsi_entry(result="Self test in progress ...")] + STALE_SCSI,
                                             in_progress=True)),
])
def test_drive_pulled_mid_test_fails_saying_so(smartctl_script, drive_type, before, running):
    smartctl_script.extend([before, running, MISSING_DEVICE])
    with pytest.raises(RuntimeError, match=r"lost contact with /dev/sdz.*No such device"):
        _run(drive_type)


def test_drive_back_before_the_limit_carries_on(smartctl_script):
    smartctl_script.extend([_ata([]), _ata([], remaining=90)]
                           + [MISSING_DEVICE] * (smart_self_test_base._NO_ANSWER_POLL_LIMIT - 1)
                           + [_ata([], remaining=40), _ata([_ata_entry()], status="completed without error")])
    _op, result = _run(DriveType.HDD)
    assert "without error" in result["result"]


def test_no_answer_before_the_start_refuses_to_start(smartctl_script, monkeypatch):
    started = []
    monkeypatch.setattr(smart_self_test_base.smartctl, "self_test_start",
                        lambda *_a: started.append(1) or SmartctlResult(True, ""))
    smartctl_script.append({})
    with pytest.raises(RuntimeError, match="before starting: smartctl timed out"):
        _run(DriveType.HDD)
    assert not started


def test_reattach_with_no_answer_says_why(smartctl_script):
    smartctl_script.append(MISSING_DEVICE)
    op = SmartSelfTestLongOperation()
    op._save_reattach_cb = lambda: None
    with pytest.raises(ReattachFailed, match="No such device"):
        op.reattach(_context(DriveType.HDD), {}, {"start_hours": 100})


# ---------------------------------------------------------------------------
# Real SAS responses — captured around a short self-test on a real drive
# ---------------------------------------------------------------------------

REAL_SAS = json.loads((Path(__file__).parent / "fixtures" / "smart_sas_short_selftest.json").read_text())
REAL_START_HOURS = REAL_SAS["before_start"]["power_on_time"]["hours"]


def _run_short():
    op = SmartSelfTestShortOperation()
    op._save_reattach_cb = lambda: None
    return op, op.run(_context(DriveType.SAS), {})


def test_real_sas_short_test_passes(smartctl_script):
    smartctl_script.extend([REAL_SAS["before_start"], REAL_SAS["running"], REAL_SAS["running"], REAL_SAS["completed"]])
    op, result = _run_short()
    assert result == {"device": DEVICE, "test_type": "short", "result": "Completed"}
    assert op.get_reattach_data() == {"start_hours": REAL_START_HOURS,
                                      "log_before": _scsi_log(REAL_SAS["before_start"])}


def test_real_sas_drive_that_never_starts_the_test_fails(smartctl_script):
    # Its newest entry is an old "Aborted"; nothing new ever appears.
    smartctl_script.append(REAL_SAS["before_start"])
    with pytest.raises(RuntimeError, match="could not confirm"):
        _run_short()


def test_real_sas_reattach_while_running_then_completes(smartctl_script):
    smartctl_script.extend([REAL_SAS["running"], REAL_SAS["running"], REAL_SAS["completed"]])
    op = SmartSelfTestShortOperation()
    result = op.reattach(_context(DriveType.SAS), {}, {"start_hours": REAL_START_HOURS})
    assert result["result"] == "Completed"


def test_real_sas_finished_during_downtime_is_recovered(smartctl_script):
    # The finished entry is stamped with the power-on-hours of the test's start.
    smartctl_script.append(REAL_SAS["completed"])
    op = SmartSelfTestShortOperation()
    result = op.reattach(_context(DriveType.SAS), {}, {"start_hours": REAL_START_HOURS})
    assert result["result"] == "Completed"


def _scsi_log(data):
    return ScsiReader().log(data)


def _saturated(data, poh=77198):
    """data as from a drive past 65,535 hours: its newest entry, if dated, reads 65535."""
    data = json.loads(json.dumps(data))
    data["power_on_time"]["hours"] = poh
    if "hours" in data["scsi_self_test_0"].get("power_on_time", {}):
        data["scsi_self_test_0"]["power_on_time"]["hours"] = 65535
    return data


SATURATED_SAS = {k: _saturated(REAL_SAS[k]) for k in ("before_start", "running", "completed")}


def test_saturated_sas_short_test_passes_and_saves_the_log_for_reattach(smartctl_script):
    smartctl_script.extend([SATURATED_SAS["before_start"], SATURATED_SAS["running"], SATURATED_SAS["completed"]])
    op, result = _run_short()
    assert result["result"] == "Completed"
    assert op.get_reattach_data() == {"start_hours": 77198, "log_before": _scsi_log(SATURATED_SAS["before_start"])}


def test_saturated_sas_finished_during_downtime_is_recovered_by_the_log_growing(smartctl_script):
    # Stamped 65535, not the start hours: the new log entry is the proof.
    smartctl_script.append(SATURATED_SAS["completed"])
    op = SmartSelfTestShortOperation()
    result = op.reattach(_context(DriveType.SAS), {}, {
        "start_hours": 77198, "log_before": _scsi_log(SATURATED_SAS["before_start"])})
    assert result["result"] == "Completed"


def test_saturated_sas_finished_during_downtime_unconfirmed_without_the_saved_log(smartctl_script):
    # A job saved before log_before was: 65535 can't say it's ours.
    smartctl_script.append(SATURATED_SAS["completed"])
    with pytest.raises(ReattachFailed, match="could not confirm"):
        SmartSelfTestShortOperation().reattach(_context(DriveType.SAS), {}, {"start_hours": 77198})


def test_saturated_sas_unchanged_log_is_not_our_test(smartctl_script):
    smartctl_script.append(SATURATED_SAS["completed"])
    log = _scsi_log(SATURATED_SAS["completed"])
    with pytest.raises(ReattachFailed, match="could not confirm"):
        SmartSelfTestShortOperation().reattach(_context(DriveType.SAS), {}, {"start_hours": 77198, "log_before": log})


def test_sas_finished_entry_of_another_type_is_not_ours(smartctl_script):
    # The newest entry is a short test at the start hour; this job was a long one.
    smartctl_script.append(REAL_SAS["completed"])
    with pytest.raises(ReattachFailed, match="could not confirm"):
        SmartSelfTestLongOperation().reattach(_context(DriveType.SAS), {}, {"start_hours": REAL_START_HOURS})


def test_saturated_sas_running_test_reattaches():
    running = _saturated(REAL_SAS["running"])
    running["scsi_self_test_0"]["power_on_time"] = {"hours": 65535}
    assert ScsiReader().running_hours(running) is None    # 65535 says nothing about when


# ---------------------------------------------------------------------------
# Real ATA responses — captured around a short self-test on a real SATA drive
# ---------------------------------------------------------------------------

REAL_ATA = json.loads((Path(__file__).parent / "fixtures" / "smart_ata_short_selftest.json").read_text())
REAL_ATA_START_HOURS = REAL_ATA["before_start"]["power_on_time"]["hours"]


def _run_short_ata():
    op = SmartSelfTestShortOperation()
    op._save_reattach_cb = lambda: None
    return op, op.run(_context(DriveType.HDD), {})


def test_real_ata_short_test_passes_with_percent_progress(smartctl_script):
    smartctl_script.extend([REAL_ATA["before_start"], REAL_ATA["running"], REAL_ATA["running_later"], REAL_ATA["completed"]])
    op, result = _run_short_ata()
    assert "without error" in result["result"]
    assert op.get_reattach_data() == {
        "start_hours": REAL_ATA_START_HOURS,
        "log_before": AtaReader().log(REAL_ATA["before_start"])}


def test_real_ata_stale_completed_status_is_not_taken_as_the_result(smartctl_script):
    # Before the start this drive already reads "completed without error",
    # with an empty self-test log. If the test never registers, that must not pass.
    smartctl_script.append(REAL_ATA["before_start"])
    with pytest.raises(RuntimeError, match="could not confirm"):
        _run_short_ata()


def test_real_ata_reattach_while_running_then_completes(smartctl_script):
    # The in-progress log entry carries real lifetime_hours (not 0/"NOW") on this drive.
    smartctl_script.extend([REAL_ATA["running_later"], REAL_ATA["completed"]])
    op = SmartSelfTestShortOperation()
    result = op.reattach(_context(DriveType.HDD), {}, {"start_hours": REAL_ATA_START_HOURS})
    assert "without error" in result["result"]


def test_real_ata_finished_during_downtime_is_recovered(smartctl_script):
    smartctl_script.append(REAL_ATA["completed"])
    op = SmartSelfTestShortOperation()
    result = op.reattach(_context(DriveType.HDD), {}, {"start_hours": REAL_ATA_START_HOURS})
    assert result["result"] == "Completed without error"


# ---------------------------------------------------------------------------
# Real ATA responses past 65,535 power-on hours — the log's 16-bit hours wrap
# ---------------------------------------------------------------------------

REAL_WRAPPED = json.loads((Path(__file__).parent / "fixtures" / "smart_ata_wrapped_long_selftest.json").read_text())


@pytest.mark.parametrize("capture,start_hours", [("sdg_completed", 67443), ("sdh_completed", 66296)])
def test_real_ata_wrapped_long_finished_during_downtime_is_recovered(smartctl_script, capture, start_hours):
    # The log stamps the long test with the low 16 bits of the hour it ended
    # (1912 = 67448 - 65536 on sdg), not the full start hour that was saved.
    smartctl_script.append(REAL_WRAPPED[capture])
    op = SmartSelfTestLongOperation()
    result = op.reattach(_context(DriveType.HDD), {}, {"start_hours": start_hours})
    assert result["result"] == "Completed without error"


def test_real_ata_long_logged_before_the_start_is_not_ours(smartctl_script):
    # sdg's newest long entry is at 67448h: a test started later isn't it.
    smartctl_script.append(REAL_WRAPPED["sdg_completed"])
    op = SmartSelfTestLongOperation()
    with pytest.raises(ReattachFailed, match="could not confirm"):
        op.reattach(_context(DriveType.HDD), {}, {"start_hours": 67449})


def test_finished_previous_entry_is_not_taken_as_the_running_test():
    # These drives don't list a running test, so table[0] is the last finished one.
    assert AtaReader().running_hours(REAL_WRAPPED["sdg_completed"]) is None


def test_wrapped_in_progress_entry_matches_the_full_start_hours(smartctl_script):
    running = {"type": {"value": 2, "string": "Extended offline"}, "lifetime_hours": 1907,
               "status": {"value": 249, "string": "Self-test routine in progress", "remaining_percent": 90}}
    done = {"type": {"value": 2, "string": "Extended offline"}, "lifetime_hours": 1912,
            "status": {"value": 0, "string": "Completed without error", "passed": True}}
    smartctl_script.extend([_ata([running], remaining=90, poh=67443), _ata([done], poh=67448)])
    op = SmartSelfTestLongOperation()
    result = op.reattach(_context(DriveType.HDD), {}, {"start_hours": 67443})
    assert "without error" in result["result"]


REAL_EXOS_LONG = json.loads((Path(__file__).parent / "fixtures" / "smart_ata_exos_x16_long_in_progress.json").read_text())


def test_real_exos_long_running_entry_stamped_after_the_start_is_ours(smartctl_script):
    # Seven hours into a long test started at 20959h, the running entry reads 20966h.
    smartctl_script.append(REAL_EXOS_LONG)
    op = SmartSelfTestLongOperation()
    op._cancel_event.set()  # stop at the first poll: getting there means it reattached
    with pytest.raises(OperationCancelled):
        op.reattach(_context(DriveType.HDD), {}, {"start_hours": 20959})


def test_real_exos_long_running_entry_stamped_before_the_start_is_not_ours(smartctl_script):
    smartctl_script.append(REAL_EXOS_LONG)
    op = SmartSelfTestLongOperation()
    with pytest.raises(ReattachFailed, match="different self-test"):
        op.reattach(_context(DriveType.HDD), {}, {"start_hours": 20967})


# ---------------------------------------------------------------------------
# SAS progress — real output captured during a long self-test (13% remaining)
# ---------------------------------------------------------------------------

FIXTURES = Path(__file__).parent / "fixtures"
REAL_SAS_LONG = json.loads((FIXTURES / "smart_sas_long_in_progress.json").read_text())["running"]
REAL_SAS_LONG_TEXT = (FIXTURES / "smart_sas_long_in_progress_selftest_log.txt").read_text()
SAS_FINISHED = _scsi([_scsi_entry(result="Completed")])


def test_sas_percent_is_read_from_the_selftest_log_text():
    assert ScsiReader().percent_from_text(REAL_SAS_LONG_TEXT) == 87.0


def test_sas_text_without_the_status_line_gives_no_percent():
    text = "\n".join(l for l in REAL_SAS_LONG_TEXT.splitlines() if not l.startswith("Self-test execution status"))
    assert ScsiReader().percent_from_text(text) is None


def test_sas_long_duration_comes_from_the_drive_short_has_none():
    reader = ScsiReader()
    assert reader.expected_seconds(REAL_SAS_LONG, SelfTestType.LONG) == 38632
    assert reader.expected_seconds(REAL_SAS_LONG, SelfTestType.SHORT) is None


def _reattach_sas_long_recording_progress(smartctl_script, monkeypatch, log_text):
    """Reattach a SAS long test that runs for two polls, then finishes; returns
    the progress seen at each smartctl -a read, and how often the text was read."""
    smartctl_script.extend([REAL_SAS_LONG, REAL_SAS_LONG, REAL_SAS_LONG, SAS_FINISHED])
    op = SmartSelfTestLongOperation()
    scripted = smart_self_test_base.smartctl.attributes_all
    seen, text_reads = [], []

    def attributes_all(*args):
        seen.append(op.get_progress())
        return scripted(*args)

    def self_test_log_text(*_a):
        text_reads.append(1)
        return log_text

    monkeypatch.setattr(smart_self_test_base.smartctl, "attributes_all", attributes_all)
    monkeypatch.setattr(smart_self_test_base.smartctl, "self_test_log_text", self_test_log_text)
    result = op.reattach(_context(DriveType.SAS), {}, {"start_hours": 51781})
    return op, result, seen, len(text_reads)


def test_sas_running_poll_reports_percent_from_the_text(smartctl_script, monkeypatch):
    op, result, seen, text_reads = _reattach_sas_long_recording_progress(smartctl_script, monkeypatch, REAL_SAS_LONG_TEXT)
    assert result["result"] == "Completed"
    # Reads: reattach check, two running polls, the finished poll. The text is
    # read only on the two polls that found the test running.
    assert text_reads == 2
    assert seen[-1].percent == 87.0 and seen[-1].expected_seconds is None
    assert op.get_progress().percent == 100.0 and op.get_progress().expected_seconds is None


def test_sas_long_without_text_percent_reports_the_drive_duration(smartctl_script, monkeypatch):
    _op, _result, seen, _ = _reattach_sas_long_recording_progress(smartctl_script, monkeypatch, None)
    assert seen[-1].percent is None
    assert seen[-1].expected_seconds == 38632


def test_ata_polls_never_read_the_text(smartctl_script, monkeypatch):
    def fail(*_a):
        raise AssertionError("ATA progress is in the JSON")
    monkeypatch.setattr(smart_self_test_base.smartctl, "self_test_log_text", fail)
    smartctl_script.extend([_ata([]), _ata([], remaining=50), _ata([_ata_entry()])])
    _op, result = _run(DriveType.HDD)
    assert "without error" in result["result"]

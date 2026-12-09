from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace

import pytest

from database import db
from drives.drive_models import DCSignals, DriveHealth
from jobs.job_models import Batch, Job, JobStatus
from notifications import Severity, sources, state
from system_utils import clock


@pytest.fixture(autouse=True)
def _init_db(isolated_data_dir):
    db.init()


@dataclass
class Running:
    """What running_job(guid) gives: the job on each drive."""
    jobs: dict = field(default_factory=dict)

    def __call__(self, guid):
        return self.jobs.get(guid)


class Sent(list):
    """The events sent, plus the running jobs the hooks see."""
    running: Running


@pytest.fixture
def sent():
    events = Sent()
    events.running = Running()
    sources.install(events.append, drive_state=_state, running_job=events.running)
    yield events
    sources.uninstall()


def _state(guid):
    return SimpleNamespace(
        label="Backup-1" if guid == "labelled" else None, bay="3",
        traits=SimpleNamespace(model="ST4000NM0035", serial="ZC1A3H0Z"),
        context=SimpleNamespace(descriptor=SimpleNamespace(device_name="/dev/sdb")),
    )


def _read(status, pct=None, guid="g1", **signals):
    sources.drive_read(guid, DCSignals(**signals),
                       DriveHealth(health_pct=pct, health_status=status,
                                   factors=[{"role": "start", "label": "Pending sectors", "value": "8"}]))


def _kinds(events):
    return [(e.kind, e.severity, e.title) for e in events]


# --- not installed ---------------------------------------------------------------

def test_hooks_do_nothing_until_installed():
    _read("Healthy", 99, pending=0)
    assert db.get_notify_state("health_band:g1") is None


def test_a_failing_hook_never_raises(sent, monkeypatch):
    monkeypatch.setattr(sources.state, "get", lambda *a, **k: 1 / 0)
    _read("Healthy", 99)  # logged, not raised


# --- naming --------------------------------------------------------------------

def test_titles_name_the_drive_by_label_else_model_and_serial_tail(sent):
    _read("Healthy", 99, guid="labelled", smart_passed=True)
    _read("Healthy", 99, guid="g1", smart_passed=True)
    _read("Healthy", 99, guid="labelled", smart_passed=False)
    _read("Healthy", 99, guid="g1", smart_passed=False)
    assert [e.title.split(":")[0] for e in sent] == ["Backup-1", "ST4000NM0035 …1A3H0Z"]
    assert sent[1].body.endswith("Drive: ST4000NM0035, serial ZC1A3H0Z, /dev/sdb, bay 3")
    assert sent[0].facts["drive"]["label"] == "Backup-1"


def test_a_gone_drive_is_named_from_its_record(sent):
    sources._drive_state = lambda guid: None
    db.upsert_drive_record(guid="g1", serial="SN123456789", model="WD40", capacity_bytes=1,
                           drive_type="HDD", first_seen=clock.now_iso())
    name, facts = sources._drive("g1")
    assert name == "WD40 …456789" and facts["device"] is None


# --- health band ---------------------------------------------------------------

def test_first_band_is_a_baseline(sent):
    _read("Degraded", 60)
    assert sent == []


def test_a_band_change_must_hold_for_two_reads(sent):
    _read("Healthy", 97)
    _read("Aging", 90)
    assert sent == []
    _read("Aging", 89)
    assert _kinds(sent) == [("health", Severity.NOTICE, "ST4000NM0035 …1A3H0Z: health Aging (89)")]
    assert sent[0].key == "health_band:g1" and sent[0].facts["previous"] == "Healthy"
    assert "Worst factor: Pending sectors — 8" in sent[0].body


def test_a_flap_back_cancels_the_pending_change(sent):
    _read("Healthy", 96)
    _read("Aging", 94)
    _read("Healthy", 95)
    _read("Aging", 94)
    assert sent == []


def test_a_first_drop_to_failing_or_critical_is_sent_at_once(sent):
    _read("Healthy", 99)
    _read("Critical", 10)
    assert _kinds(sent) == [("health", Severity.CRITICAL, "ST4000NM0035 …1A3H0Z: health Critical (10)")]


def test_degraded_is_a_warning(sent):
    _read("Aging", 85)
    _read("Degraded", 60)
    _read("Degraded", 60)
    assert sent[0].severity == Severity.WARNING


def test_back_to_healthy_is_info_and_resolves(sent):
    _read("Aging", 85)
    _read("Healthy", 97)
    _read("Healthy", 97)
    assert _kinds(sent) == [("health", Severity.INFO, "ST4000NM0035 …1A3H0Z: health back to Healthy (97)")]
    assert sent[0].resolves


def test_improving_but_not_healthy_is_info_and_stays_open(sent):
    _read("Failing", 20)
    _read("Degraded", 60)
    _read("Degraded", 60)
    assert sent[0].severity == Severity.INFO and not sent[0].resolves
    assert "improved to Degraded" in sent[0].title


def test_unrated_reads_are_ignored(sent):
    _read("Healthy", 99)
    _read(None)
    _read(None)
    assert sent == []
    assert state.get("health_band:g1") == "Healthy"


# --- SMART verdict --------------------------------------------------------------

def test_verdict_failing_is_critical_and_passing_again_resolves(sent):
    _read("Healthy", 99, smart_passed=True)
    _read("Healthy", 99, smart_passed=None)    # unknown: no change
    _read("Healthy", 99, smart_passed=False)
    _read("Healthy", 99, smart_passed=True)
    assert [(e.severity, e.resolves) for e in sent] == [(Severity.CRITICAL, False), (Severity.INFO, True)]


# --- sector counts --------------------------------------------------------------

def test_a_rising_count_is_a_warning(sent):
    _read("Healthy", 99, reallocated=0)
    _read("Healthy", 99, reallocated=0)
    _read("Healthy", 99, reallocated=8)
    assert _kinds(sent) == [("sectors", Severity.WARNING, "ST4000NM0035 …1A3H0Z: reallocated sectors 0 → 8")]
    assert sent[0].facts["value"] == 8 and sent[0].key == "reallocated:g1"


def test_pending_rising_again_within_a_week_is_critical(sent):
    _read("Healthy", 99, pending=0)
    _read("Healthy", 99, pending=2)
    _read("Healthy", 99, pending=5)
    assert [e.severity for e in sent] == [Severity.WARNING, Severity.CRITICAL]
    assert "still finding bad sectors" in sent[1].body


def test_reallocated_rising_again_stays_a_warning(sent):
    _read("Healthy", 99, reallocated=0)
    _read("Healthy", 99, reallocated=2)
    _read("Healthy", 99, reallocated=5)
    assert [e.severity for e in sent] == [Severity.WARNING, Severity.WARNING]


def test_an_old_rise_does_not_make_the_next_critical(sent):
    _read("Healthy", 99, pending=0)
    state.put("pending:g1", {"value": 2, "rose_at": clock.iso(clock.now() - timedelta(days=8))})
    _read("Healthy", 99, pending=3)
    assert [e.severity for e in sent] == [Severity.WARNING]


def test_pending_back_to_zero_resolves(sent):
    _read("Healthy", 99, pending=4)
    _read("Healthy", 99, pending=0)
    assert _kinds(sent) == [("sectors", Severity.INFO, "ST4000NM0035 …1A3H0Z: pending sectors cleared (4 → 0)")]
    assert sent[0].resolves


def test_other_drops_are_silent_resets(sent):
    _read("Healthy", 99, reallocated=40)
    _read("Healthy", 99, reallocated=0)
    _read("Healthy", 99, reallocated=1)
    assert _kinds(sent) == [("sectors", Severity.WARNING, "ST4000NM0035 …1A3H0Z: reallocated sectors 0 → 1")]


def test_unknown_counts_leave_the_baseline_alone(sent):
    _read("Healthy", 99, uncorrected=3)
    _read("Healthy", 99, uncorrected=None)
    _read("Healthy", 99, uncorrected=3)
    assert sent == []


# --- self-tests -------------------------------------------------------------------

def _entry(report="failed", poh=1000):
    return {"protocol": "ata", "type_code": 2, "type": "Extended offline", "result_code": 7,
            "result": "Completed: read failure", "drive_report": report, "power_on_hours": poh,
            "lba_first_failure": 12345}


def test_a_drives_existing_log_is_its_baseline(sent):
    sources.self_tests_recorded("g1", [_entry()])
    assert sent == []


def test_a_new_failed_self_test_is_a_warning(sent):
    sources.self_tests_recorded("g1", [])
    sources.self_tests_recorded("g1", [_entry(report="ok", poh=1), _entry()])
    assert _kinds(sent) == [("self_test", Severity.WARNING,
                             "ST4000NM0035 …1A3H0Z: self-test failed (Extended offline)")]
    assert "LBA): 12345" in sent[0].body


def test_a_self_test_driveCheck_is_running_reports_as_its_task(sent):
    sources.self_tests_recorded("g1", [])
    sent.running.jobs["g1"] = SimpleNamespace(category="Test")
    sources.self_tests_recorded("g1", [_entry()])
    assert sent == []


# --- temperature ----------------------------------------------------------------

def _temps(*temps, drive_type="HDD", guid="g1"):
    for t in temps:
        sources.vitals_read(guid, t, drive_type)


def test_over_the_limit_for_three_reads_is_a_warning(sent):
    _temps(40, 55, 56)
    assert sent == []
    _temps(57)
    assert _kinds(sent) == [("temperature", Severity.WARNING, "ST4000NM0035 …1A3H0Z: temperature 57 °C (limit 55 °C)")]


def test_a_dip_restarts_the_count(sent):
    _temps(40, 55, 56, 54, 55, 56)
    assert sent == []


def test_clears_once_under_the_margin_for_three_reads(sent):
    _temps(40, 55, 55, 55)
    _temps(51, 50, 50)    # 51 is above 55 - 5
    assert len(sent) == 1
    _temps(49)
    assert _kinds(sent[1:]) == [("temperature", Severity.INFO, "ST4000NM0035 …1A3H0Z: temperature back to 49 °C")]
    assert sent[1].resolves


def test_limits_follow_the_drive_type(sent):
    assert sources.temp_limit("HDD") == sources.temp_limit("SAS") == 55
    assert sources.temp_limit("SSD") == 70 and sources.temp_limit("NVMe") == 75
    assert sources.temp_limit("Unknown") == sources.temp_limit(None) == 60


def test_hot_at_first_sight_is_a_baseline(sent):
    _temps(65, 65, 65, 65)
    assert sent == []


# --- drives coming and going --------------------------------------------------------

def test_a_drive_never_seen_before_is_news(sent):
    sources.drive_registered("g1", known_before=False)
    assert _kinds(sent) == [("drive", Severity.NOTICE, "ST4000NM0035 …1A3H0Z: new drive found")]


def test_known_drives_at_first_start_are_a_baseline(sent):
    sources.drive_registered("g1", known_before=True)
    sources.drives_present({"g1"})
    assert sent == []


def test_removed_then_back(sent):
    sources.drive_registered("g1", known_before=True)
    sources.drive_registered("g2", known_before=True)
    sources.drives_present({"g1"})
    sources.drives_present({"g1"})       # still gone: said once
    sources.drive_registered("g2", known_before=True)
    assert [(e.drive_guid, e.title.split(": ")[1], e.resolves) for e in sent] == [
        ("g2", "drive removed", False), ("g2", "drive is back", True)]


def test_removed_during_a_task_is_critical(sent):
    sources.drive_registered("g1", known_before=True)
    sent.running.jobs["g1"] = SimpleNamespace(operation="dd_read_test")
    sources.drives_present(set())
    assert sent[0].severity == Severity.CRITICAL and "during a task" in sent[0].title


# --- tasks --------------------------------------------------------------------------

def _job(status, error=None, minutes=95, **kw):
    start = clock.now() - timedelta(minutes=minutes)
    return Job(id="j1", drive_guid="g1", operation="smart_self_test_long", category="Test", params={},
               status=status, error=error, started_at=start, finished_at=clock.now(), **kw)


def test_task_outcomes(sent):
    sources.job_finished(_job(JobStatus.COMPLETED))
    sources.job_finished(_job(JobStatus.FAILED, error="read failure at LBA 42"))
    sources.job_finished(_job(JobStatus.INTERRUPTED))
    sources.job_finished(_job(JobStatus.CANCELLED))
    assert [(e.kind, e.severity) for e in sent] == [
        ("task", Severity.NOTICE), ("task", Severity.WARNING), ("task", Severity.WARNING)]
    assert sent[0].body.startswith("Ran for 1 h 35 min.")
    assert "Error: read failure at LBA 42" in sent[1].body


def _batch():
    return Batch(id="b1", drive_guid="g1", recipe="initial_scan", params={}, stop_on_failure=True)


def _step(i, status, error=None):
    return _job(status, error=error, batch_id="b1", batch_step=i)


def test_batch_all_completed_is_a_notice(sent):
    sources.batch_finished(_batch(), [_step(0, JobStatus.COMPLETED), _step(1, JobStatus.COMPLETED)])
    assert sent[0].severity == Severity.NOTICE and sent[0].body.startswith("All 2 steps completed.")


def test_batch_failure_names_the_step_and_what_it_skipped(sent):
    sources.batch_finished(_batch(), [_step(0, JobStatus.COMPLETED), _step(1, JobStatus.FAILED, "boom"),
                                      _step(2, JobStatus.SKIPPED), _step(3, JobStatus.SKIPPED)])
    assert sent[0].severity == Severity.WARNING and "failed at step 2" in sent[0].title
    assert "Error: boom" in sent[0].body and "2 later steps skipped." in sent[0].body


def test_a_cancelled_batch_says_nothing(sent):
    sources.batch_finished(_batch(), [_step(0, JobStatus.COMPLETED), _step(1, JobStatus.CANCELLED)])
    assert sent == []


def test_backend_started_is_info(sent):
    sources.backend_started(1, 2, 1)
    assert sent[0].severity == Severity.INFO and sent[0].kind == "system"
    assert sent[0].body == "1 running task(s) resumed; 2 queued task(s) kept; 1 task(s) interrupted."


def test_an_outdated_smartctl_is_a_warning(sent):
    sources.smartctl_outdated((7, 2), (7, 4))
    assert sent[0].severity == Severity.WARNING and sent[0].kind == "system"
    assert sent[0].title == "smartctl 7.2 is too old: DriveCheck needs 7.4 or newer"

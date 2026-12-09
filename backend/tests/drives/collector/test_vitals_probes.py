from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from drives.collector.probes.vitals import scsi_temp, smartctl_vitals, sysfs_io
from drives.drive_models import DriveContext, DriveDescriptor, DriveState, DriveVitals
from drives.tools import scsi_temp as scsi_temp_tool


def _state(guid="g1", device="/dev/sdq", access="scsi", block="sdq"):
    context = DriveContext(guid=guid, descriptor=DriveDescriptor(device, access, device), block_device=block)
    return DriveState(context=context)


def _vitals(at=1000.0):
    return DriveVitals(captured_at=datetime.fromtimestamp(at, UTC))


# --- scsi_temp ---------------------------------------------------------------

@pytest.fixture
def helper(monkeypatch):
    """The helper's answers, per call: an int, None, or HelperUnavailable."""
    monkeypatch.setattr(scsi_temp, "_unavailable_until", 0.0)
    monkeypatch.setattr(scsi_temp, "_no_page", set())
    answers, calls = [], []

    def read(device):
        calls.append(device)
        answer = answers.pop(0)
        if answer is scsi_temp_tool.HelperUnavailable:
            raise answer("sudo: a password is required")
        return answer
    monkeypatch.setattr(scsi_temp.scsi_temp, "read_temperature", read)
    return SimpleNamespace(answers=answers, calls=calls)


def test_scsi_temp_reads_a_sas_drive(helper):
    helper.answers.append(44)
    vitals = scsi_temp.run(_vitals(), _state())
    assert (vitals.temp, vitals.temp_source) == (44, "scsi_log")


def test_scsi_temp_leaves_other_drives_to_smartctl(helper):
    scsi_temp.run(_vitals(), _state(access="sat"))
    scsi_temp.run(_vitals(), _state(device="/dev/bus/0", access="megaraid,3"))
    assert helper.calls == []


def test_scsi_temp_keeps_an_earlier_probe_s_reading(helper):
    vitals = _vitals()
    vitals.temp, vitals.temp_source = 40, "hwmon"
    assert scsi_temp.run(vitals, _state()).temp_source == "hwmon"
    assert helper.calls == []


def test_scsi_temp_stops_asking_a_drive_without_the_page(helper):
    helper.answers.append(None)
    assert scsi_temp.run(_vitals(), _state()).temp is None
    scsi_temp.run(_vitals(), _state())
    assert len(helper.calls) == 1
    helper.answers.append(39)
    assert scsi_temp.run(_vitals(), _state(guid="g2", device="/dev/sdr")).temp == 39


def test_scsi_temp_rechecks_a_missing_helper_after_a_while(helper, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(scsi_temp.time, "monotonic", lambda: now[0])
    helper.answers.append(scsi_temp_tool.HelperUnavailable)
    assert scsi_temp.run(_vitals(), _state()).temp is None
    scsi_temp.run(_vitals(), _state(guid="g2", device="/dev/sdr"))
    assert len(helper.calls) == 1  # every drive waits

    now[0] += scsi_temp._RECHECK_S
    helper.answers.append(41)
    assert scsi_temp.run(_vitals(), _state()).temp == 41


# --- smartctl_vitals ---------------------------------------------------------

@pytest.fixture
def smartctl(monkeypatch):
    monkeypatch.setattr(smartctl_vitals, "_no_sct", set())
    calls = []
    replies = {"sct": {"temperature": {"current": 42}}, "A": {"temperature": {"current": 43}}}

    def sct(device, access):
        calls.append("sct")
        return replies["sct"]

    def attributes(device, access):
        calls.append("A")
        return replies["A"]
    monkeypatch.setattr(smartctl_vitals.smartctl, "sct_temperature", sct)
    monkeypatch.setattr(smartctl_vitals.smartctl, "attributes_only", attributes)
    return SimpleNamespace(calls=calls, replies=replies)


def test_an_ata_drive_is_read_from_sct_status(smartctl):
    vitals = smartctl_vitals.run(_vitals(), _state(device="/dev/sdm", access="sat"))
    assert (vitals.temp, smartctl.calls) == (42, ["sct"])


def test_an_ata_drive_without_sct_is_read_with_attributes_from_then_on(smartctl):
    smartctl.replies["sct"] = {"smartctl": {"exit_status": 4}}
    state = _state(device="/dev/sdm", access="sat")
    assert smartctl_vitals.run(_vitals(), state).temp == 43
    assert smartctl_vitals.run(_vitals(), state).temp == 43
    assert smartctl.calls == ["sct", "A", "A"]


def test_an_sct_timeout_isn_t_taken_for_a_drive_without_sct(smartctl):
    smartctl.replies["sct"] = {}
    state = _state(device="/dev/sdm", access="sat")
    assert smartctl_vitals.run(_vitals(), state).temp is None
    smartctl.replies["sct"] = {"temperature": {"current": 42}}
    assert smartctl_vitals.run(_vitals(), state).temp == 42
    assert smartctl.calls == ["sct", "sct"]


def test_a_sas_drive_is_read_with_attributes(smartctl):
    assert smartctl_vitals.run(_vitals(), _state()).temp == 43
    assert smartctl.calls == ["A"]


# --- sysfs_io ----------------------------------------------------------------

def _stat(read_ios=0, io_ticks=0):
    fields = [0] * 17
    fields[0], fields[9] = read_ios, io_ticks
    return fields


def test_sysfs_io_leaves_the_chain_s_own_reads_out_of_the_next_tick(monkeypatch):
    stats = []
    monkeypatch.setattr(sysfs_io, "_read_stat", lambda _dev: stats.pop(0))
    clock_at = [0.0]
    monkeypatch.setattr(sysfs_io.clock, "now", lambda: datetime.fromtimestamp(clock_at[0], UTC))
    state = _state()

    # Tick 1: measured at 1000, then a temperature read sends 14 commands.
    stats += [_stat(100, 5000), _stat(114, 5500)]
    vitals = sysfs_io.run(_vitals(1000.0), state)
    clock_at[0] = 1000.5
    state.vitals = sysfs_io.after_chain(vitals, state)

    # Tick 2: nothing else touched the drive.
    stats += [_stat(114, 5500)]
    vitals = sysfs_io.run(_vitals(1010.5), state)
    assert vitals.io.read_iops == 0
    assert vitals.io.busy_pct == 0


def test_sysfs_io_after_chain_does_nothing_without_a_reading(monkeypatch):
    monkeypatch.setattr(sysfs_io, "_read_stat", lambda _dev: pytest.fail("read"))
    assert sysfs_io.after_chain(_vitals(), _state()).io_raw is None

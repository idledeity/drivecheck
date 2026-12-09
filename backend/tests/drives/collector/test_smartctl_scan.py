"""The smartctl scan probe: --scan-open, plus SCSI disks the scan leaves out
(drives behind an HPE Smart Array in HBA mode), read against a fake /sys/block."""

import pytest

from drives.collector.probes.scan import smartctl_scan
from drives.drive_models import DriveDescriptor

_SCAN = {
    "smartctl": {"version": [7, 2]},
    "devices": [{"name": "/dev/sdm", "info_name": "/dev/sdm [SAT]", "type": "sat", "protocol": "ATA"}],
}


def _info(serial=None, vendor="HGST"):
    data = {"smartctl": {"version": [7, 2]}, "scsi_vendor": vendor}
    if serial:
        data["serial_number"] = serial
    return data


@pytest.fixture
def sysfs(tmp_path, monkeypatch):
    """Builds /sys/block entries: add(name, type=..., raid_level=..., scsi=...)."""
    monkeypatch.setattr(smartctl_scan, "_SYS_BLOCK", str(tmp_path))

    def add(name, type="0", raid_level=None, scsi=True, physical=True):
        entry = tmp_path / name
        entry.mkdir()
        if not physical:
            return
        device = entry / "device"
        device.mkdir()
        if scsi:
            (device / "scsi_device").mkdir()
            (device / "type").write_text(f"{type}\n")
        if raid_level is not None:
            (device / "raid_level").write_text(f"{raid_level}\n")
    return add


@pytest.fixture
def smartctl(monkeypatch):
    """Stands in for smartctl: scan output, and -i answers by device."""
    answers = {}
    calls = []
    monkeypatch.setattr(smartctl_scan.smartctl, "scan", lambda: _SCAN)

    def info(device, access_type):
        calls.append((device, access_type))
        return answers.get(device, _info())
    monkeypatch.setattr(smartctl_scan.smartctl, "info", info)
    return answers, calls


def test_disks_the_scan_lists_are_not_probed_again(sysfs, smartctl):
    _, calls = smartctl
    sysfs("sdm")
    assert smartctl_scan.run() == [DriveDescriptor("/dev/sdm", "sat", "/dev/sdm [SAT]")]
    assert calls == []


def test_an_unscanned_hba_mode_drive_is_added_as_scsi(sysfs, smartctl):
    answers, calls = smartctl
    sysfs("sdm")
    sysfs("sda", raid_level="N/A")
    answers["/dev/sda"] = _info("1EJ1R2SF")
    assert smartctl_scan.run()[1:] == [DriveDescriptor("/dev/sda", "scsi", "/dev/sda")]
    assert calls == [("/dev/sda", "scsi")]


def test_a_sata_drive_behind_the_hba_is_added_as_sat(sysfs, smartctl):
    answers, _ = smartctl
    sysfs("sdb", raid_level="N/A")
    answers["/dev/sdb"] = _info("WD-123", vendor="ATA     ")
    assert smartctl_scan.run()[1:] == [DriveDescriptor("/dev/sdb", "sat", "/dev/sdb [SAT]")]


def test_a_disk_without_a_serial_is_left_out(sysfs, smartctl):
    sysfs("sdc")
    assert smartctl_scan.run()[1:] == []


@pytest.mark.parametrize("kwargs", [
    {"raid_level": "RAID 5"},         # a Smart Array logical volume, not a drive
    {"type": "5"},                    # a CD drive
    {"scsi": False},                  # an NVMe namespace: the scan lists its controller
    {"physical": False},              # a virtual device (md, dm, loop)
])
def test_what_is_not_a_physical_scsi_disk_is_not_probed(sysfs, smartctl, kwargs):
    answers, calls = smartctl
    sysfs("sdx", **kwargs)
    answers["/dev/sdx"] = _info("SERIAL")
    assert smartctl_scan.run()[1:] == []
    assert calls == []


def test_a_timed_out_read_raises_so_the_drive_list_is_kept(sysfs, smartctl):
    answers, _ = smartctl
    sysfs("sda", raid_level="N/A")
    answers["/dev/sda"] = {}
    with pytest.raises(RuntimeError, match="/dev/sda"):
        smartctl_scan.run()


def test_an_unreadable_sys_block_adds_nothing(monkeypatch, smartctl):
    monkeypatch.setattr(smartctl_scan, "_SYS_BLOCK", "/nonexistent/sys/block")
    assert len(smartctl_scan.run()) == 1

import errno
import importlib.machinery
import importlib.util
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from drives import spindown
from drives.spindown import SpinDown, SpinDownError

HELPER_SOURCE = Path(__file__).resolve().parents[3] / "scripts" / "drivecheck-spindown"


def _load_helper():
    loader = importlib.machinery.SourceFileLoader("spindown_helper", str(HELPER_SOURCE))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("spindown_helper", loader))
    loader.exec_module(module)
    return module


def _add_disk(sysfs: Path, name: str, address: str, wwid: str) -> Path:
    device = sysfs / "devices" / address
    device.mkdir(parents=True)
    (device / "wwid").write_text(wwid + "\n")
    (sysfs / "block" / name).mkdir(parents=True)
    (sysfs / "block" / name / "device").symlink_to(device)
    return device


def _detach(sysfs: Path, name: str) -> None:
    (sysfs / "block" / name / "device").unlink()
    (sysfs / "block" / name).rmdir()


def _state(disk="sdb", bay=None):
    return SimpleNamespace(
        context=SimpleNamespace(guid="g1", block_device=disk),
        traits=SimpleNamespace(model="ST6000NM0034", serial="S1"), label=None, bay=bay)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A SpinDown on a fake sysfs holding sdb, with a helper that detaches it."""
    r = SimpleNamespace(sysfs=tmp_path / "sys", calls=[], released=[], busy=False, in_use=None, resolved="sdb",
                        result=(0, json.dumps({"stopped": True, "problems": []}), ""))
    _add_disk(r.sysfs, "sdb", "7:0:1:0", "naa.1")
    helper = tmp_path / "helper"
    helper.touch()
    monkeypatch.setattr(spindown, "HELPER", str(helper))
    monkeypatch.setattr(spindown, "resolve_block_device", lambda serial: r.resolved)

    def run(args, **_kw):
        r.calls.append(args[3:])
        code, out, err = r.result
        if code == 0 and args[3] == "stop":
            _detach(r.sysfs, args[4])
        return subprocess.CompletedProcess(args, code, out, err)
    monkeypatch.setattr(spindown.subprocess, "run", run)
    r.spin = SpinDown(lambda g: not r.busy, r.released.append, lambda c: r.in_use, sysfs=r.sysfs, appear_s=0)
    return r


def test_stops_the_drive_and_remembers_it(rig):
    entry = rig.spin.stop(_state(bay="3"))
    assert rig.calls == [["stop", "sdb"]]
    assert (entry["device"], entry["serial"], entry["location"], entry["stopped"]) == ("sdb", "S1", "bay 3", True)
    assert rig.spin.removed() == [entry]
    assert not any(k.startswith("_") for k in entry)
    assert rig.released == ["g1"]


@pytest.mark.parametrize("setup, message", [
    (dict(busy=True), "tasks"),
    (dict(in_use="is in use: mounted"), "in use: mounted"),
    (dict(resolved="sdc"), "no longer be this drive"),
])
def test_refuses_without_touching_the_drive(rig, setup, message):
    for k, v in setup.items():
        setattr(rig, k, v)
    with pytest.raises(SpinDownError, match=message):
        rig.spin.stop(_state())
    assert rig.calls == [] and rig.spin.removed() == []
    assert rig.released == ([] if rig.busy else ["g1"])


@pytest.mark.parametrize("disk", [None, "nvme0n1", "sdb1"])
def test_refuses_what_isnt_an_sd_disk(rig, disk):
    with pytest.raises(SpinDownError, match="Only SATA and SAS"):
        rig.spin.stop(_state(disk))
    assert rig.calls == []


def test_refuses_a_drive_with_a_second_path(rig):
    _add_disk(rig.sysfs, "sdc", "7:0:2:0", "naa.1")
    with pytest.raises(SpinDownError, match="also attached as sdc"):
        rig.spin.stop(_state())
    assert rig.calls == []


@pytest.mark.parametrize("result, message", [
    ((3, "", "sdb is in use"), "in use"),
    ((1, "", "sudo: a password is required"), "install-spindown.sh"),
    ((1, "", "couldn't detach sdb"), "couldn't detach"),
])
def test_a_failed_helper_is_never_safe_to_remove(rig, result, message):
    rig.result = result
    with pytest.raises(SpinDownError, match=message):
        rig.spin.stop(_state())
    assert rig.spin.removed() == [] and rig.released == ["g1"]


def test_says_to_install_a_missing_helper(rig, monkeypatch):
    monkeypatch.setattr(spindown, "HELPER", "/nonexistent")
    with pytest.raises(SpinDownError, match="install-spindown.sh"):
        rig.spin.stop(_state())


def test_detached_without_a_confirmed_stop_says_so(rig):
    rig.result = (0, json.dumps({"stopped": False, "problems": ["Start/Stop Unit failed"]}), "")
    entry = rig.spin.stop(_state())
    assert entry["stopped"] is False and entry["problems"] == ["Start/Stop Unit failed"]


def test_a_drive_that_is_back_under_any_name_is_dropped(rig):
    rig.spin.stop(_state())
    _add_disk(rig.sysfs, "sdz", "7:0:9:0", "naa.1")
    assert rig.spin.removed() == []


def test_restore_rescans_the_drives_address(rig, monkeypatch):
    rig.spin.stop(_state())
    run = spindown.subprocess.run

    def run_and_attach(args, **kw):
        _add_disk(rig.sysfs, "sdz", "7:0:9:0", "naa.1")
        return run(args, **kw)
    monkeypatch.setattr(spindown.subprocess, "run", run_and_attach)
    rig.spin.restore("g1")
    assert rig.calls[-1] == ["restore", "7:0:1:0"]
    assert rig.spin.removed() == []


def test_restore_that_brings_nothing_back_keeps_the_entry(rig):
    rig.spin.stop(_state())
    with pytest.raises(SpinDownError, match="hasn't come back"):
        rig.spin.restore("g1")
    assert len(rig.spin.removed()) == 1


def test_dismiss(rig):
    rig.spin.stop(_state())
    rig.spin.dismiss("g1")
    assert rig.spin.removed() == []
    with pytest.raises(SpinDownError):
        rig.spin.restore("g1")


# --- the root helper (scripts/drivecheck-spindown) ---------------------------

@pytest.fixture
def helper(tmp_path, monkeypatch):
    h = _load_helper()
    monkeypatch.setattr(h, "SYS", str(tmp_path / "sys"))
    monkeypatch.setattr(h, "DEV", str(tmp_path / "dev"))
    monkeypatch.setattr(h, "KMSG", str(tmp_path / "kmsg"))
    (tmp_path / "dev").mkdir()
    (tmp_path / "dev" / "sdb").touch()
    device = tmp_path / "sys/block/sdb/device"
    (device / "scsi_disk/7:0:1:0").mkdir(parents=True)
    (device / "scsi_disk/7:0:1:0/manage_start_stop").write_text("0")
    h.device = device
    return h


def test_helper_sets_stop_on_removal_then_removes(helper, capsys):
    order = []
    real = helper.write
    helper.write = lambda path, text: (order.append((os.path.basename(path), text)), real(path, text))
    helper.stop("sdb")
    assert order == [("manage_start_stop", "1"), ("delete", "1")]
    # No kernel log to confirm it from: not claimed as stopped.
    assert json.loads(capsys.readouterr().out) == {"stopped": False, "problems": []}


def test_helper_refuses_a_disk_in_use(helper, monkeypatch):
    def busy(*_a):
        raise OSError(errno.EBUSY, "busy")
    monkeypatch.setattr(helper.os, "open", busy)
    with pytest.raises(SystemExit) as e:
        helper.stop("sdb")
    assert e.value.code == 3
    assert not (helper.device / "delete").exists()


def test_helper_wont_detach_after_a_failed_flush(helper, monkeypatch):
    def fail(_fd):
        raise OSError(errno.EIO, "I/O error")
    monkeypatch.setattr(helper.os, "fsync", fail)
    with pytest.raises(SystemExit):
        helper.stop("sdb")
    assert not (helper.device / "delete").exists()


def test_helper_puts_the_switch_back_if_the_removal_fails(helper):
    (helper.device / "delete").mkdir()   # so writing it fails
    with pytest.raises(SystemExit):
        helper.stop("sdb")
    assert (helper.device / "scsi_disk/7:0:1:0/manage_start_stop").read_text() == "0"


@pytest.mark.parametrize("bad", ["sdb1", "../sdb", "nvme0n1", "sdb\n", ""])
def test_helper_takes_only_a_disk_name(helper, bad):
    with pytest.raises(SystemExit) as e:
        helper.stop(bad)
    assert e.value.code == 2


@pytest.mark.parametrize("bad", ["- - -", "7:0:1", "7:0:1:0/..", "x:0:0:0"])
def test_helper_restores_only_a_full_address(helper, bad):
    with pytest.raises(SystemExit) as e:
        helper.restore(bad)
    assert e.value.code == 2


def test_helper_restore_scans_one_target(helper, tmp_path):
    host = tmp_path / "sys/class/scsi_host/host7"
    host.mkdir(parents=True)
    helper.restore("7:0:1:0")
    assert (host / "scan").read_text() == "0 1 0"


SYNC, STOPPING = "sd 7:0:1:0: [sdb] Synchronizing SCSI cache", "sd 7:0:1:0: [sdb] Stopping disk"
REFUSED = "sd 7:0:1:0: [sdb] Start/Stop Unit failed: Result: hostbyte=DID_OK"
NO_FLUSH = "sd 7:0:1:0: [sdb] Synchronize Cache(10) failed: Result: hostbyte=DID_OK"


@pytest.mark.parametrize("lines, expected", [
    ([SYNC, STOPPING], (True, [])),
    ([SYNC, STOPPING, REFUSED], (False, [REFUSED])),
    ([SYNC, NO_FLUSH, STOPPING], (True, [NO_FLUSH])),
    ([STOPPING.replace("[sdb]", "[sdc]")], (False, [])),
])
def test_helper_reads_the_outcome_from_the_kernel_log(helper, lines, expected):
    assert helper.judge("sdb", lines) == expected

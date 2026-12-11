from datetime import timedelta
from types import SimpleNamespace

import pytest

from database import db
from drives.removed_drives import RemovedDrives
from system_utils import clock


def _state(disk="sdb", guid="g1"):
    return SimpleNamespace(context=SimpleNamespace(guid=guid, block_device=disk))


@pytest.fixture
def rig(tmp_path):
    db.init()
    r = SimpleNamespace(sysfs=tmp_path / "sys")

    def attach(name="sdb", wwid="naa.1", address="7:0:1:0"):
        device = r.sysfs / "devices" / address
        device.mkdir(parents=True, exist_ok=True)
        (device / "wwid").write_text(wwid)
        (r.sysfs / "block" / name).mkdir(parents=True)
        (r.sysfs / "block" / name / "device").symlink_to(device)

    def detach(name="sdb"):
        (r.sysfs / "block" / name / "device").unlink()
        (r.sysfs / "block" / name).rmdir()

    r.attach, r.detach = attach, detach
    r.new = lambda: RemovedDrives(lambda s: {"guid": s.context.guid, "model": "M"}, sysfs=r.sysfs)
    r.removed = r.new()
    attach()
    r.removed.scanned([_state()], [])
    return r


def _vanish(rig):
    rig.detach()
    rig.removed.scanned([], [_state()])


def _spin_down(rig):
    facts = rig.removed.describe(_state())
    rig.detach()
    rig.removed.spun_down("g1", facts, True, [])


def test_a_vanished_drive_is_kept_as_last_seen(rig):
    _vanish(rig)
    [drive] = rig.removed.served(set())
    assert (drive["guid"], drive["model"]) == ("g1", "M")
    assert drive["removed"]["spun_down"] is False and drive["removed"]["returning"] is False
    assert rig.removed.get("g1")["wwid"] == "naa.1"    # from while it was there


def test_the_scan_that_drops_a_spun_down_drive_keeps_how_it_left(rig):
    _spin_down(rig)
    rig.removed.scanned([], [_state()])
    assert rig.removed.served(set())[0]["removed"]["spun_down"] is True


def test_a_spun_down_drive_still_registered_is_not_back(rig):
    _spin_down(rig)
    assert len(rig.removed.served({"g1"})) == 1
    rig.removed.scanned([_state()], [])     # a scan that began before the spin-down
    assert len(rig.removed.served({"g1"})) == 1


def test_a_drive_attached_again_is_returning_until_registered(rig):
    _spin_down(rig)
    rig.attach("sdz")
    assert rig.removed.served(set())[0]["removed"]["returning"] is True
    assert rig.removed.served({"g1"}) == []
    assert db.get_removed_drives() == {}


def test_one_that_returns_then_vanishes_is_no_longer_safe_to_pull(rig):
    _spin_down(rig)
    rig.attach()
    rig.removed.scanned([_state()], [])
    _vanish(rig)
    assert rig.removed.served(set())[0]["removed"]["spun_down"] is False


def test_without_a_block_device_registering_is_being_back(rig):
    rig.removed.scanned([], [_state(None, "raid")])
    assert len(rig.removed.served(set())) == 1
    assert rig.removed.served({"raid"}) == []


def test_entries_outlive_a_restart(rig):
    _spin_down(rig)
    again = rig.new()
    again.load()
    assert again.served(set())[0]["removed"]["spun_down"] is True


def test_dismissed_for_good(rig):
    _vanish(rig)
    rig.removed.dismiss("g1")
    assert rig.removed.served(set()) == [] and db.get_removed_drives() == {}


def test_old_entries_go(rig, monkeypatch):
    _vanish(rig)
    now = clock.now()
    monkeypatch.setattr(clock, "now", lambda: now + timedelta(hours=23))
    assert len(rig.removed.served(set())) == 1
    monkeypatch.setattr(clock, "now", lambda: now + timedelta(hours=25))
    assert rig.removed.served(set()) == []

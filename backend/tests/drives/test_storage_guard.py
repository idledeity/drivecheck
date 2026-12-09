"""drives.storage_guard — the fresh check before a destructive operation,
against the real lab captures (tests/drives/fixtures/storage)."""

from pathlib import Path

import pytest

from drives import storage_guard
from drives.drive_models import DriveContext, DriveDescriptor
from drives.storage_stack import read_storage_facts
from settings import cfg

LAB = Path(__file__).parent / "fixtures" / "storage"


@pytest.fixture
def lab(monkeypatch):
    """Point the guard's reader at a captured state."""
    def use(state: str):
        root = LAB / state

        def read(device, check_exclusive=False):
            facts = read_storage_facts(device, sys_root=root / "sys", udev_root=root / "udev",
                                       proc_root=root / "proc", dev_root=root / "dev")
            facts.exclusive_busy = False if check_exclusive else None
            return facts
        monkeypatch.setattr(storage_guard, "read_storage_facts", read)
    return use


def _context(block_device):
    descriptor = DriveDescriptor(device_name=f"/dev/{block_device}", access_type="scsi", info_name="d1")
    return DriveContext(guid="d1", descriptor=descriptor, block_device=block_device)


def test_dormant_members_refuse_until_every_key_is_acknowledged(lab):
    lab("lab_dormant")
    check = storage_guard.check_destructive(_context("sdi"))
    assert not check.in_use
    assert check.refusal.startswith("belongs to md RAID array 'hdd-diag:dclab' on sdi1")
    keys = check.unacknowledged
    assert len(keys) == 3  # md, LVM, multi-device btrfs; the swap signature is only data

    partly = storage_guard.check_destructive(_context("sdi"), keys[:2])
    assert partly.unacknowledged == keys[2:] and partly.refusal is not None
    assert storage_guard.check_destructive(_context("sdi"), keys).refusal is None


def test_in_use_refuses_whatever_is_acknowledged(lab):
    lab("lab_active")
    check = storage_guard.check_destructive(_context("sdi"))
    assert check.in_use
    every_key = [f.key for f in check.findings]
    again = storage_guard.check_destructive(_context("sdi"), every_key)
    assert again.refusal.startswith("is in use: md RAID array 'md127' on sdi1")


def test_protected_members_refuse_whatever_is_acknowledged(lab, monkeypatch):
    monkeypatch.setitem(cfg._values, "jobs.protect_array_members", True)
    lab("lab_dormant")
    keys = storage_guard.check_destructive(_context("sdi")).unacknowledged
    check = storage_guard.check_destructive(_context("sdi"), keys)
    assert check.members_protected and not check.in_use
    assert "array members are protected on this host" in check.refusal


def test_in_use_is_not_reported_as_protected(lab, monkeypatch):
    monkeypatch.setitem(cfg._values, "jobs.protect_array_members", True)
    lab("lab_active")
    check = storage_guard.check_destructive(_context("sdi"))
    assert check.in_use and not check.members_protected


def test_to_dict_shape(lab):
    lab("lab_dormant")
    d = storage_guard.check_destructive(_context("sdb")).to_dict()
    assert d["tier"] == "member"
    assert set(d) == {"tier", "findings", "refusal", "in_use", "members_protected", "unacknowledged", "layout", "read_at"}
    assert [e["device"] for e in d["layout"]["entries"] if e["kind"] == "partition"] == [f"sdb{i}" for i in range(1, 7)]
    assert d["findings"][0]["kind"] == "md RAID array"


def test_no_block_device_has_nothing_to_find():
    check = storage_guard.check_destructive(_context(None))
    assert check.findings == [] and check.refusal is None

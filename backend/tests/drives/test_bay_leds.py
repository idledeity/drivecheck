import os
from pathlib import Path

import pytest

from drives.bay_leds import BayLedError, bay_leds, set_bay_led

# The sysfs layout the ses driver builds: the disk's SCSI device links to its
# slot element (enclosure_device:<name>), which has locate and fault files.


def _slot(tmp_path: Path, leds=("locate", "fault")) -> tuple[Path, Path]:
    sysfs = tmp_path / "sys"
    disk = sysfs / "devices/pci0000:00/0000:87:00.0/host7/port-7:0/expander-7:0/port-7:0:5/end_device-7:0:5/target7:0:4/7:0:4:0"
    disk.mkdir(parents=True)
    (sysfs / "block" / "sdd").mkdir(parents=True)
    os.symlink(disk, sysfs / "block" / "sdd" / "device")
    element = sysfs / "devices/pci0000:00/0000:87:00.0/host7/port-7:0/expander-7:0/port-7:0:14/end_device-7:0:14/" \
                      "target7:0:13/7:0:13:0/enclosure/7:0:13:0/ArrayElement0003"
    element.mkdir(parents=True)
    (element / "slot").write_text("4\n")
    for led in leds:
        (element / led).write_text("0\n")
    os.symlink(element, disk / "enclosure_device:ArrayElement0003")
    return sysfs, element


def test_reads_the_slots_leds(tmp_path):
    sysfs, element = _slot(tmp_path)
    (element / "locate").write_text("1\n")
    assert bay_leds("sdd", sysfs) == {"locate": True, "fault": False, "writable": True}


def test_not_writable_without_the_group_permission(tmp_path):
    sysfs, element = _slot(tmp_path)
    (element / "fault").chmod(0o444)
    assert bay_leds("sdd", sysfs)["writable"] is False
    with pytest.raises(BayLedError, match="install-bay-leds.sh"):
        set_bay_led("sdd", "fault", True, sysfs)


def test_a_slot_without_a_fault_control(tmp_path):
    sysfs, _ = _slot(tmp_path, leds=("locate",))
    assert bay_leds("sdd", sysfs) == {"locate": False, "fault": None, "writable": True}
    with pytest.raises(BayLedError, match="no LED"):
        set_bay_led("sdd", "fault", True, sysfs)


def test_no_enclosure_no_leds(tmp_path):
    sysfs = tmp_path / "sys"
    disk = sysfs / "devices/pci0000:00/0000:00:1f.2/ata5/host5/target5:0:0/5:0:0:0"
    disk.mkdir(parents=True)
    (sysfs / "block" / "sdm").mkdir(parents=True)
    os.symlink(disk, sysfs / "block" / "sdm" / "device")
    assert bay_leds("sdm", sysfs) is None
    assert bay_leds(None, sysfs) is None
    with pytest.raises(BayLedError):
        set_bay_led("sdm", "locate", True, sysfs)


def test_sets_and_clears(tmp_path):
    sysfs, element = _slot(tmp_path)
    assert set_bay_led("sdd", "locate", True, sysfs)["locate"] is True
    assert (element / "locate").read_text() == "1"
    assert set_bay_led("sdd", "locate", False, sysfs)["locate"] is False
    assert set_bay_led("sdd", "fault", True, sysfs) == {"locate": False, "fault": True, "writable": True}


def test_unknown_led(tmp_path):
    sysfs, _ = _slot(tmp_path)
    with pytest.raises(ValueError):
        set_bay_led("sdd", "power", True, sysfs)

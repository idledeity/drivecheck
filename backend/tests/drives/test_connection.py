import os
from pathlib import Path

from drives import connection
from drives.connection import connection_facts, parse_lspci_mm

_LSPCI = ('00:10.0 "RAID bus controller" "Broadcom / LSI" "MegaRAID SAS 2008 [Falcon]" -r03 -p00 '
          '"Dell" "PERC H310 Mini Monolithics"\n')


def _sysfs(tmp_path: Path, device_rel: str, pci: str, host: str) -> Path:
    """A minimal sysfs: block/<dev>/device -> devices/..., the host's proc_name
    and the PCI function's driver link and PCIe link files."""
    sysfs = tmp_path / "sys"
    target = sysfs / device_rel
    target.mkdir(parents=True)
    (sysfs / "block" / "sdb").mkdir(parents=True)
    os.symlink(target, sysfs / "block" / "sdb" / "device")
    (sysfs / "class" / "scsi_host" / host).mkdir(parents=True)
    (sysfs / "class" / "scsi_host" / host / "proc_name").write_text("megaraid_sas\n")
    pci_dir = sysfs / "bus" / "pci" / "devices" / pci
    pci_dir.mkdir(parents=True)
    (sysfs / "bus" / "pci" / "drivers" / "megaraid_sas").mkdir(parents=True)
    os.symlink(sysfs / "bus" / "pci" / "drivers" / "megaraid_sas", pci_dir / "driver")
    (pci_dir / "current_link_speed").write_text("5.0 GT/s PCIe\n")
    (pci_dir / "current_link_width").write_text("8\n")
    return sysfs


def test_reads_scsi_address_host_and_controller(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "_lspci_names", lambda pci: parse_lspci_mm(_LSPCI))
    sysfs = _sysfs(tmp_path, "devices/pci0000:00/0000:00:10.0/host1/target1:0:3/1:0:3:0", "0000:00:10.0", "host1")
    facts = connection_facts("sdb", sysfs)
    assert facts == {
        "device_path": "devices/pci0000:00/0000:00:10.0/host1/target1:0:3/1:0:3:0",
        "scsi_address": "1:0:3:0",
        "scsi_host": "host1",
        "scsi_host_driver": "megaraid_sas",
        "pci_address": "0000:00:10.0",
        "pci_driver": "megaraid_sas",
        "pci_name": "Broadcom / LSI MegaRAID SAS 2008 [Falcon]",
        "pci_subsystem": "Dell PERC H310 Mini Monolithics",
        "pci_link_speed": "5.0 GT/s PCIe",
        "pci_link_width": "8",
    }


def test_ata_port_from_path(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "_lspci_names", lambda pci: (None, None))
    sysfs = _sysfs(tmp_path, "devices/pci0000:00/0000:00:17.0/ata3/host2/target2:0:0/2:0:0:0", "0000:00:17.0", "host2")
    assert connection_facts("sdb", sysfs)["ata_port"] == "ata3"


def test_unknown_or_missing_block_device(tmp_path):
    assert connection_facts(None) == {}
    assert connection_facts("sdz", tmp_path) == {}


def test_parse_lspci_mm():
    assert parse_lspci_mm(_LSPCI) == ("Broadcom / LSI MegaRAID SAS 2008 [Falcon]", "Dell PERC H310 Mini Monolithics")
    assert parse_lspci_mm('00:01.1 "IDE interface" "Intel Corporation" "82371SB PIIX3 IDE" -p80 "" ""\n') \
        == ("Intel Corporation 82371SB PIIX3 IDE", None)
    assert parse_lspci_mm("") == (None, None)


# bay_facts: sysfs layouts as the kernel builds them — ses links the disk's
# SCSI device to its element (enclosure_device:<element name> ->
# /sys/class/enclosure/<SES H:C:T:L>/<element>), the SAS transport class has
# /sys/class/sas_device/end_device-*/{bay,enclosure}_identifier, PCI slots
# /sys/bus/pci/slots/<name>/address.

def _disk(sysfs: Path, device_rel: str) -> Path:
    target = sysfs / device_rel
    target.mkdir(parents=True)
    (sysfs / "block" / "sdb").mkdir(parents=True)
    os.symlink(target, sysfs / "block" / "sdb" / "device")
    return target


def test_bay_from_ses_enclosure(tmp_path):
    sysfs = tmp_path / "sys"
    disk = _disk(sysfs, "devices/pci0000:00/0000:00:01.0/0000:01:00.0/host0/port-0:0/expander-0:0/"
                        "port-0:0:6/end_device-0:0:6/target0:0:6/0:0:6:0")
    enclosure = sysfs / "devices/pci0000:00/0000:00:01.0/0000:01:00.0/host0/port-0:0/expander-0:0/" \
                        "port-0:0:12/end_device-0:0:12/target0:0:12/0:0:12:0/enclosure/0:0:12:0"
    element = enclosure / "SLOT 06"
    element.mkdir(parents=True)
    (element / "slot").write_text("6\n")
    (element / "locate").write_text("0\n")
    (enclosure / "id").write_text("0x500605b0000272bf\n")
    ses_dev = enclosure.parent.parent
    (ses_dev / "vendor").write_text("LSI     \n")
    (ses_dev / "model").write_text("SAS2X36         \n")
    os.symlink(ses_dev, enclosure / "device")
    os.symlink(element, disk / "enclosure_device:SLOT 06")

    assert connection.bay_facts("sdb", sysfs) == {
        "enclosure_slot_name": "SLOT 06",
        "enclosure_slot": "6",
        "enclosure_id": "0x500605b0000272bf",
        "enclosure_vendor": "LSI",
        "enclosure_model": "SAS2X36",
        "enclosure_locate": True,
    }


def test_bay_from_sas_end_device(tmp_path):
    sysfs = tmp_path / "sys"
    _disk(sysfs, "devices/pci0000:00/0000:00:01.0/0000:01:00.0/host0/port-0:3/end_device-0:3/target0:0:3/0:0:3:0")
    sas = sysfs / "class" / "sas_device" / "end_device-0:3"
    sas.mkdir(parents=True)
    (sas / "bay_identifier").write_text("3\n")
    (sas / "enclosure_identifier").write_text("0x5b8ca3a0e6e2d800\n")
    assert connection.bay_facts("sdb", sysfs) == {"sas_bay": "3", "sas_enclosure_id": "0x5b8ca3a0e6e2d800"}

    # Outside an enclosure the driver reports id 0: no bay.
    (sas / "enclosure_identifier").write_text("0x0000000000000000\n")
    assert connection.bay_facts("sdb", sysfs) == {}


def test_bay_from_nvme_pcie_slot(tmp_path):
    sysfs = tmp_path / "sys"
    _disk(sysfs, "devices/pci0000:00/0000:00:1d.0/0000:03:00.0/nvme/nvme0/nvme0n1")
    pci_dir = sysfs / "bus" / "pci" / "devices" / "0000:03:00.0"
    pci_dir.mkdir(parents=True)
    (sysfs / "bus" / "pci" / "drivers" / "nvme").mkdir(parents=True)
    os.symlink(sysfs / "bus" / "pci" / "drivers" / "nvme", pci_dir / "driver")
    for name, address in (("1", "0000:02:00"), ("4", "0000:03:00")):
        (sysfs / "bus" / "pci" / "slots" / name).mkdir(parents=True)
        (sysfs / "bus" / "pci" / "slots" / name / "address").write_text(address + "\n")
    assert connection.bay_facts("sdb", sysfs) == {"pcie_slot": "4"}


def test_usb_port(tmp_path):
    sysfs = tmp_path / "sys"
    _disk(sysfs, "devices/pci0000:00/0000:00:14.0/usb2/2-1/2-1.3/2-1.3:1.0/host6/target6:0:0/6:0:0:0")
    assert connection.bay_facts("sdb", sysfs) == {"usb_port": "2-1.3"}


def test_no_bay_behind_raid_controller(tmp_path):
    sysfs = tmp_path / "sys"
    _disk(sysfs, "devices/pci0000:00/0000:00:10.0/host1/target1:0:3/1:0:3:0")
    assert connection.bay_facts("sdb", sysfs) == {}
    assert connection.bay_facts(None, sysfs) == {}
    assert connection.bay_facts("sdz", sysfs) == {}

import subprocess

import pytest

from drives.tools import scsi_temp


def _page(*params: tuple[int, bytes], page_code: int = 0x0D) -> bytes:
    body = b"".join(code.to_bytes(2, "big") + b"\x03" + bytes([len(v)]) + v for code, v in params)
    return bytes([page_code, 0]) + len(body).to_bytes(2, "big") + body


def test_reads_the_current_temperature_parameter():
    page = _page((0x0000, b"\x00\x2f"), (0x0001, b"\x00\x3c"))
    assert scsi_temp.parse_temperature_page(page) == 47


def test_finds_the_current_temperature_after_other_parameters():
    page = _page((0x0001, b"\x00\x3c"), (0x0000, b"\x00\x1e"))
    assert scsi_temp.parse_temperature_page(page) == 30


def test_ff_means_the_drive_has_no_reading():
    assert scsi_temp.parse_temperature_page(_page((0x0000, b"\x00\xff"))) is None


def test_a_page_that_isn_t_the_temperature_page_gives_nothing():
    assert scsi_temp.parse_temperature_page(_page((0x0000, b"\x00\x2f"), page_code=0x2F)) is None
    assert scsi_temp.parse_temperature_page(b"") is None


def test_a_page_cut_short_gives_nothing():
    page = _page((0x0001, b"\x00\x3c"), (0x0000, b"\x00\x2f"))
    assert scsi_temp.parse_temperature_page(page[:-3]) is None


def _fake_run(monkeypatch, returncode=0, stdout=b"", stderr=b""):
    calls = []

    def run(args, **_kw):
        calls.append(args)
        return subprocess.CompletedProcess(args, returncode, stdout, stderr)
    monkeypatch.setattr(scsi_temp.subprocess, "run", run)
    return calls


def test_runs_the_helper_through_sudo(monkeypatch):
    calls = _fake_run(monkeypatch, stdout=_page((0x0000, b"\x00\x2b")))
    assert scsi_temp.read_temperature("/dev/sdq") == 43
    assert calls == [["sudo", "-n", scsi_temp.HELPER, "/dev/sdq"]]


def test_a_sudo_refusal_means_the_helper_is_unavailable(monkeypatch):
    _fake_run(monkeypatch, returncode=1, stderr=b"sudo: a password is required\n")
    with pytest.raises(scsi_temp.HelperUnavailable):
        scsi_temp.read_temperature("/dev/sdq")


def test_an_sg_logs_failure_is_no_reading(monkeypatch):
    _fake_run(monkeypatch, returncode=5, stderr=b"Illegal request, invalid opcode\n")
    assert scsi_temp.read_temperature("/dev/sdq") is None


@pytest.mark.parametrize("name", ["/dev/sda1", "/dev/nvme0", "/dev/bus/0", "/dev/sda --reset", "sda"])
def test_only_whole_sd_devices_are_passed_to_sudo(monkeypatch, name):
    calls = _fake_run(monkeypatch)
    with pytest.raises(ValueError):
        scsi_temp.read_temperature(name)
    assert calls == []

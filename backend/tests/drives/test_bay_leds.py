import os
import threading
import time
from pathlib import Path

import pytest

from drives import bay_leds
from drives.bay_leds import BACKOFF, HOTPLUG_QUIET, REFRESH_INTERVAL, STUCK_AFTER, BayLedError, BayLedMonitor

# The sysfs layout the ses driver builds: /sys/class/enclosure/<name> links to
# the enclosure's directory under its SES device; each bay is an element
# directory with type, slot, locate and fault files, and a device link to the
# disk in it, whose SCSI device links back (enclosure_device:<element>).

HOST = "devices/pci0000:00/0000:87:00.0/host0/port-0:0/expander-0:0"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Enclosure:
    """A fake enclosure: bays with LED files, disks linked into some."""

    def __init__(self, tmp_path: Path, name="0:0:19:0"):
        self.sysfs = tmp_path / "sys"
        self.name = name
        self.dir = self.sysfs / HOST / f"port-0:0:24/end_device-0:0:24/target0:0:19/{name}/enclosure/{name}"
        self.dir.mkdir(parents=True)
        (self.sysfs / HOST / f"port-0:0:24/end_device-0:0:24/target0:0:19/{name}/vendor").write_text("EMC     \n")
        (self.sysfs / HOST / f"port-0:0:24/end_device-0:0:24/target0:0:19/{name}/model").write_text("ESES Enclosure  \n")
        os.symlink(self.dir.parent.parent, self.dir / "device")
        (self.sysfs / "class" / "enclosure").mkdir(parents=True)
        os.symlink(self.dir, self.sysfs / "class" / "enclosure" / name)
        (self.sysfs / "block").mkdir(parents=True)

    def bay(self, element: str, slot: int, leds=("locate", "fault"), disk: str | None = None) -> Path:
        el = self.dir / element
        el.mkdir()
        (el / "type").write_text("array device\n")
        (el / "slot").write_text(f"{slot}\n")
        for led in leds:
            (el / led).write_text("0\n")
        if disk:
            self.insert(element, disk, slot)
        return el

    def insert(self, element: str, disk: str, target: int) -> None:
        scsi = self.sysfs / HOST / f"port-0:0:{target}/end_device-0:0:{target}/target0:0:{target}/0:0:{target}:0"
        (scsi / "block" / disk).mkdir(parents=True)
        (self.sysfs / "block" / disk).mkdir()
        os.symlink(scsi, self.sysfs / "block" / disk / "device")
        os.symlink(self.dir / element, scsi / f"enclosure_device:{element}")
        os.symlink(scsi, self.dir / element / "device")


class Files:
    """The LED file I/O the monitor does, counted, and blockable or failable."""

    def __init__(self):
        self.reads = 0
        self.writes: list[tuple[str, str]] = []
        self.gate = threading.Event()
        self.gate.set()
        self.fail: OSError | None = None
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def read(self, path: Path) -> str:
        with self._lock:
            self.reads += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            self.gate.wait(10)
            if self.fail:
                raise self.fail
            return path.read_text()
        finally:
            with self._lock:
                self.in_flight -= 1

    def write(self, path: Path, text: str) -> None:
        self.gate.wait(10)
        if self.fail:
            raise self.fail
        self.writes.append((path.name, text))
        path.write_text(text)


@pytest.fixture
def setup(tmp_path):
    enc = Enclosure(tmp_path)
    files = Files()
    clock = Clock()
    mon = BayLedMonitor(enc.sysfs, read_file=files.read, write_file=files.write, clock=clock)
    yield enc, files, clock, mon
    files.gate.set()
    mon.stop()


def settle(mon: BayLedMonitor, timeout=5.0) -> None:
    """Wait for every enclosure's worker to go idle."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with mon._lock:
            if all(not e.queue and e.op_started is None for e in mon._enclosures.values()):
                return
        time.sleep(0.005)
    raise AssertionError("workers still busy")


def started(mon: BayLedMonitor, timeout=5.0) -> None:
    """Wait until some worker has an op running."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with mon._lock:
            if any(e.op_started is not None for e in mon._enclosures.values()):
                return
        time.sleep(0.005)
    raise AssertionError("no op started")


def refreshed(mon: BayLedMonitor) -> None:
    mon.tick()
    settle(mon)


# -- reading ------------------------------------------------------------------

def test_serves_the_slots_leds_from_the_cache(setup):
    enc, files, _, mon = setup
    el = enc.bay("ArrayElement0003", 4, disk="sdd")
    (el / "locate").write_text("1\n")
    assert mon.leds_for("sdd") == {"locate": None, "fault": None, "writable": True, "status": "reading"}
    refreshed(mon)
    assert mon.leds_for("sdd") == {"locate": True, "fault": False, "writable": True, "status": "ok"}


def test_serving_never_touches_the_led_files(setup):
    enc, files, _, mon = setup
    enc.bay("ArrayElement0003", 4, disk="sdd")
    refreshed(mon)
    before = files.reads
    for _ in range(50):
        mon.leds_for("sdd")
        mon.enclosures()
    assert files.reads == before


def test_rereads_only_when_the_refresh_is_due(setup):
    enc, files, clock, mon = setup
    el = enc.bay("ArrayElement0003", 4, disk="sdd")
    refreshed(mon)
    (el / "locate").write_text("1\n")
    clock.t += REFRESH_INTERVAL - 1
    refreshed(mon)
    assert mon.leds_for("sdd")["locate"] is False
    clock.t += 1
    refreshed(mon)
    assert mon.leds_for("sdd")["locate"] is True


def test_a_slot_without_a_fault_control(setup):
    enc, _, _, mon = setup
    enc.bay("ArrayElement0003", 4, leds=("locate",), disk="sdd")
    refreshed(mon)
    assert mon.leds_for("sdd") == {"locate": False, "fault": None, "writable": True, "status": "ok"}
    with pytest.raises(BayLedError, match="no LED"):
        mon.set_led("sdd", "fault", True)


def test_no_enclosure_no_leds(tmp_path):
    sysfs = tmp_path / "sys"
    disk = sysfs / "devices/pci0000:00/0000:00:1f.2/ata5/host5/target5:0:0/5:0:0:0"
    disk.mkdir(parents=True)
    (sysfs / "block" / "sdm").mkdir(parents=True)
    os.symlink(disk, sysfs / "block" / "sdm" / "device")
    mon = BayLedMonitor(sysfs)
    mon.tick()
    assert mon.leds_for("sdm") is None
    assert mon.leds_for(None) is None
    assert mon.enclosures() == []
    with pytest.raises(BayLedError):
        mon.set_led("sdm", "locate", True)


def test_lists_every_bay_including_empty_ones(setup):
    enc, _, _, mon = setup
    enc.bay("ArrayElement0003", 4, disk="sdd")
    empty = enc.bay("ArrayElement0011", 12)
    (empty / "locate").write_text("1\n")
    refreshed(mon)
    [listed] = mon.enclosures()
    assert listed["name"] == "0:0:19:0"
    assert listed["label"] == "EMC ESES Enclosure"
    assert listed["status"] == "ok"
    assert [(s["slot"], s["device"], s["locate"]) for s in listed["slots"]] == [("4", "sdd", False), ("12", None, True)]


# -- setting ------------------------------------------------------------------

def test_sets_and_clears_through_the_worker(setup):
    enc, files, _, mon = setup
    el = enc.bay("ArrayElement0003", 4, disk="sdd")
    refreshed(mon)
    assert mon.set_led("sdd", "locate", True)["locate"] is True
    assert (el / "locate").read_text() == "1"
    assert mon.set_led("sdd", "locate", False)["locate"] is False
    assert mon.set_led("sdd", "fault", True) == {"locate": False, "fault": True, "writable": True, "status": "ok"}
    assert files.writes == [("locate", "1"), ("locate", "0"), ("fault", "1")]


def test_turns_off_an_empty_bays_light(setup):
    enc, _, _, mon = setup
    empty = enc.bay("ArrayElement0011", 12)
    (empty / "locate").write_text("1\n")
    refreshed(mon)
    slot = mon.set_slot_led("0:0:19:0", "ArrayElement0011", "locate", False)
    assert slot["locate"] is False and slot["device"] is None
    assert (empty / "locate").read_text() == "0"
    with pytest.raises(BayLedError):
        mon.set_slot_led("0:0:19:0", "ArrayElement0099", "locate", False)


def test_a_new_drive_in_a_lit_bay_shows_it_lit(setup):
    enc, _, clock, mon = setup
    el = enc.bay("ArrayElement0011", 12)
    (el / "locate").write_text("1\n")
    refreshed(mon)
    enc.insert("ArrayElement0011", "sdq", 12)
    clock.t += HOTPLUG_QUIET
    mon.tick()                      # notices the new disk: quiet
    clock.t += HOTPLUG_QUIET
    refreshed(mon)
    assert mon.leds_for("sdq")["locate"] is True
    assert mon.enclosures()[0]["slots"][0]["device"] == "sdq"


def test_not_writable_without_the_group_permission(setup):
    enc, _, _, mon = setup
    el = enc.bay("ArrayElement0003", 4, disk="sdd")
    (el / "fault").chmod(0o444)
    refreshed(mon)
    assert mon.leds_for("sdd")["writable"] is False
    with pytest.raises(BayLedError, match="install-bay-leds.sh"):
        mon.set_led("sdd", "fault", True)


def test_unknown_led(setup):
    enc, _, _, mon = setup
    enc.bay("ArrayElement0003", 4, disk="sdd")
    with pytest.raises(ValueError):
        mon.set_led("sdd", "power", True)
    with pytest.raises(ValueError):
        mon.set_slot_led("0:0:19:0", "ArrayElement0003", "power", True)


def test_disabled_sends_nothing(tmp_path):
    enc = Enclosure(tmp_path)
    enc.bay("ArrayElement0003", 4, disk="sdd")
    files = Files()
    mon = BayLedMonitor(enc.sysfs, enabled=False, read_file=files.read, write_file=files.write)
    mon.start()
    assert mon.leds_for("sdd") is None
    assert mon.enclosures() == []
    with pytest.raises(BayLedError):
        mon.set_led("sdd", "locate", True)
    assert files.reads == 0 and files.writes == []


# -- an enclosure that stops answering -------------------------------------------

def test_a_hung_enclosure_holds_one_thread_and_answers_stay_instant(setup):
    enc, files, clock, mon = setup
    enc.bay("ArrayElement0003", 4, disk="sdd")
    enc.bay("ArrayElement0004", 5, disk="sde")
    refreshed(mon)
    files.gate.clear()              # the enclosure stops answering
    clock.t += REFRESH_INTERVAL
    mon.tick()
    started(mon)
    clock.t += STUCK_AFTER + 1
    for _ in range(20):             # polls keep coming
        mon.tick()
        t0 = time.monotonic()
        leds = mon.leds_for("sdd")
        assert time.monotonic() - t0 < 0.5
    assert leds == {"locate": None, "fault": None, "writable": True, "status": "unresponsive"}
    t0 = time.monotonic()
    with pytest.raises(BayLedError, match="isn't answering"):
        mon.set_led("sdd", "locate", False)
    assert time.monotonic() - t0 < 0.5
    assert files.max_in_flight == 1
    [listed] = mon.enclosures()
    assert listed["status"] == "unresponsive" and "no answer" in listed["error"]


def test_a_stuck_write_gives_up_without_hanging_the_request(setup, monkeypatch):
    monkeypatch.setattr(bay_leds, "WRITE_WAIT", 0.2)
    enc, files, _, mon = setup
    enc.bay("ArrayElement0003", 4, disk="sdd")
    refreshed(mon)
    files.gate.clear()
    t0 = time.monotonic()
    with pytest.raises(BayLedError, match="didn't answer"):
        mon.set_led("sdd", "locate", True)
    assert time.monotonic() - t0 < 2


def test_comes_back_after_the_rest_once_it_answers(setup):
    enc, files, clock, mon = setup
    enc.bay("ArrayElement0003", 4, disk="sdd")
    refreshed(mon)
    files.gate.clear()
    clock.t += REFRESH_INTERVAL
    mon.tick()
    started(mon)
    clock.t += STUCK_AFTER + 1
    mon.tick()
    files.gate.set()                # the stuck command finally returns
    settle(mon)
    clock.t += BACKOFF[0]
    refreshed(mon)
    assert mon.leds_for("sdd")["status"] == "ok"


def test_failures_back_off_longer_each_time_and_a_good_read_resets(setup):
    enc, files, clock, mon = setup
    enc.bay("ArrayElement0003", 4, disk="sdd")
    files.fail = OSError(5, "Input/output error")
    rests = []
    for _ in range(4):
        refreshed(mon)
        assert mon.leds_for("sdd")["status"] == "unresponsive"
        rest = mon._enclosures["0:0:19:0"].retry_at - clock.t
        rests.append(rest)
        reads = files.reads
        clock.t += rest - 1
        refreshed(mon)
        assert files.reads == reads         # resting: nothing sent
        clock.t += 1
    assert rests == [BACKOFF[0], BACKOFF[1], BACKOFF[2], BACKOFF[2]]
    files.fail = None
    refreshed(mon)
    assert mon.leds_for("sdd")["status"] == "ok"
    assert mon._enclosures["0:0:19:0"].failures == 0


def test_quiet_after_a_hot_plug(setup):
    enc, files, clock, mon = setup
    enc.bay("ArrayElement0003", 4, disk="sdd")
    enc.bay("ArrayElement0004", 5)
    refreshed(mon)
    enc.insert("ArrayElement0004", "sde", 5)
    clock.t += REFRESH_INTERVAL
    reads = files.reads
    refreshed(mon)
    assert files.reads == reads
    with pytest.raises(BayLedError, match="just added or removed"):
        mon.set_led("sdd", "locate", True)
    clock.t += HOTPLUG_QUIET
    refreshed(mon)
    assert files.reads > reads
    assert mon.set_led("sde", "locate", True)["locate"] is True


def test_a_vanished_enclosure_fails_its_queue_and_drops_out(setup):
    enc, _, clock, mon = setup
    enc.bay("ArrayElement0003", 4, disk="sdd")
    refreshed(mon)
    (enc.sysfs / "class" / "enclosure" / enc.name).unlink()
    clock.t += 1
    mon.tick()
    assert mon.enclosures() == []

import os
import signal
import time

import pytest

from drives import locate
from drives.locate import LocateError, Locator, pulse_schedule

# S = 0.05 s, L = 0.15 s, 0.05 s between, 0.1 s before the repeat.
FAST = dict(short_s=0.05, long_s=0.15, gap_s=0.05, pause_s=0.1, chunk_bytes=64 * 1024)


@pytest.fixture(autouse=True)
def _alarm():
    """No test may hang on a reader thread."""
    signal.signal(signal.SIGALRM, lambda *_: pytest.fail("timed out"))
    signal.alarm(10)
    yield
    signal.alarm(0)


@pytest.fixture
def disk(tmp_path):
    path = tmp_path / "disk.img"
    path.write_bytes(os.urandom(4 * 1024 * 1024))
    return str(path)


@pytest.fixture
def reads(monkeypatch):
    """Monotonic time of every read the locator makes."""
    times = []
    real = os.preadv

    def spy(fd, buffers, offset):
        times.append(time.monotonic())
        return real(fd, buffers, offset)

    monkeypatch.setattr(locate.os, "preadv", spy)
    return times


def _wait_until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            pytest.fail("condition not met")
        time.sleep(0.01)


def test_pulse_schedule():
    assert pulse_schedule("SSL", 0.3, 0.9, 0.4, 1.6) == ([(0.0, 0.3), (0.7, 0.3), (1.4, 0.9)], 3.9)


def test_reads_only_in_the_patterns_pulses_then_ends(disk, reads):
    loc = Locator(**FAST, pattern="SL", duration_s=0.7)
    t0 = time.monotonic()   # before start: its first read may come before start() returns
    status = loc.start("g1", disk)
    assert status["active"] is True
    assert status["pattern"] == "SL"
    assert status["pulses"] == [[0.0, 0.05], [0.1, 0.15]] and status["cycle_s"] == 0.35
    _wait_until(lambda: loc.status("g1") is None)

    assert reads, "no reads"
    # Every read starts inside a pulse (allow a little scheduling slack).
    slack = 0.02
    pulses = [(0.0, 0.05), (0.1, 0.15)]
    for t in reads:
        into = (t - t0) % 0.35
        assert any(at - slack < into < at + length + slack for at, length in pulses) or into > 0.35 - slack, into
    # Both cycles in 0.7 s, both pulses of each.
    hit = {(int((t - t0) // 0.35), 0 if (t - t0) % 0.35 < 0.075 else 1) for t in reads}
    assert hit == {(0, 0), (0, 1), (1, 0), (1, 1)}


def test_drives_located_together_stay_aligned(disk):
    from datetime import datetime
    at = lambda st: datetime.fromisoformat(st["started_at"])
    loc = Locator(**FAST, pattern="SL", duration_s=30)     # a 0.35 s cycle
    a = loc.start("a", disk)
    b = loc.start("b", disk)                     # right after (the menu's next request)
    assert a["pattern"] == b["pattern"] == "SL" and a["pulses"] == b["pulses"]
    assert at(b) == at(a)                        # same cycle, both from the start
    loc.stop("b")
    time.sleep(0.3)                              # past the join slack: wait for the next cycle
    c = loc.start("c", disk)
    assert (at(c) - at(a)).total_seconds() == pytest.approx(0.35, abs=0.001)
    loc.stop_all()
    d = loc.start("d", disk)                     # none blinking: a fresh grid, now
    assert (at(d) - at(a)).total_seconds() > 0.3
    loc.stop_all()


def test_stop_ends_it_and_clears_status(disk, reads):
    loc = Locator(**FAST, duration_s=30)
    loc.start("g1", disk)
    _wait_until(lambda: len(reads) > 0)
    loc.stop("g1")
    assert loc.status("g1") is None
    n = len(reads)
    time.sleep(0.3)
    assert len(reads) == n


def test_busy_drive_refused_and_a_task_starting_stops_it(disk, reads):
    loc = Locator(**FAST, duration_s=30)
    with pytest.raises(LocateError, match="DD Read Test is running"):
        loc.start("g1", disk, busy=lambda: "DD Read Test")

    task = {"name": None}
    loc.start("g1", disk, busy=lambda: task["name"])
    _wait_until(lambda: len(reads) > 0)
    task["name"] = "Badblocks"
    _wait_until(lambda: not loc.status("g1")["active"])
    status = loc.status("g1")
    assert status["error"] == "Stopped: Badblocks started on this drive."
    assert "ended_at" in status and not any(k.startswith("_") for k in status)


def test_cant_start_without_device_or_access(tmp_path):
    loc = Locator()
    with pytest.raises(LocateError, match="No block device"):
        loc.start("g1", None)
    with pytest.raises(LocateError, match="Can't open"):
        loc.start("g1", str(tmp_path / "missing"))
    if os.geteuid() != 0:
        unreadable = tmp_path / "unreadable"
        unreadable.write_bytes(b"\0" * 4096)
        unreadable.chmod(0)
        with pytest.raises(LocateError, match="permission denied"):
            loc.start("g1", str(unreadable))
    # Why it didn't start shows in the status, like a run that ended early.
    assert loc.status("g1")["active"] is False
    assert "Can't" in loc.status("g1")["error"]


def test_restart_replaces_the_run(disk, reads):
    loc = Locator(**FAST, duration_s=30)
    first = loc.start("g1", disk)["started_at"]
    time.sleep(0.05)
    second = loc.start("g1", disk)["started_at"]
    assert second > first
    loc.stop_all()
    assert loc.status("g1") is None


def test_reads_are_paced_small_and_in_bounds(tmp_path, monkeypatch):
    path = tmp_path / "small.img"
    size = 64 * 4096
    path.write_bytes(os.urandom(size))
    calls = []
    real = os.preadv
    monkeypatch.setattr(locate.os, "preadv",
                        lambda fd, b, off: (calls.append((time.monotonic(), off, len(b[0]))), real(fd, b, off))[1])
    loc = Locator(short_s=0.2, gap_s=0.1, pause_s=0.1, pattern="S", duration_s=0.2, chunk_bytes=4096, pace_s=0.02)
    loc.start("g1", str(path))
    _wait_until(lambda: loc.status("g1") is None)

    # 0.2 s at one read per 20 ms: about ten, never a flood.
    assert 5 <= len(calls) <= 12, len(calls)
    gaps = [b[0] - a[0] for a, b in zip(calls, calls[1:])]
    assert min(gaps) > 0.015, gaps
    for _, off, n in calls:
        assert n == 4096 and off % 4096 == 0 and off + 4096 <= size
    assert len({off for _, off, _ in calls}) > 1, "offsets should vary"

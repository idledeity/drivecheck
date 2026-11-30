"""Pass/fail verdicts for the badblocks write test.

The verdict comes from badblocks' whole log file. The "reattached" cases run
_watch_and_wait with no Popen object and an already-exited PID, the same state
a job is in when the backend restarted mid-run and then saw badblocks exit.
"""

import signal
import subprocess
from pathlib import Path

import pytest

from drives.drive_models import DriveContext, DriveDescriptor, DriveTraits
from operations import logged_process
from operations.catalog import badblocks_write_test
from operations.catalog.badblocks_write_test import (
    BadblocksWriteTestOperation,
    _read_badblocks_outcome,
    _summarize_badblocks_log,
)
from operations.operation import ParamError, ReattachFailed

DEVICE = "/dev/sdz"

# Real stderr of `badblocks -w -s -v -b 4096 -c 1024 -p 1` (e2fsprogs) on a
# 300 MB file, slowed so progress lines appear. Test logs are cut from it so
# their format can't drift from what badblocks actually prints.
REAL_LOG = (Path(__file__).parent / "fixtures" / "badblocks_w_s_v_one_clean_pass.log").read_bytes()
_FIRST_PHASE = REAL_LOG.index(b"Testing with pattern 0xaa:")
_SUMMARY = REAL_LOG.index(b"Pass completed,")
HEADER = REAL_LOG[:_FIRST_PHASE]
_PHASES = REAL_LOG[_FIRST_PHASE:_SUMMARY]   # 4 patterns × (write + read/compare)


def _pattern(name: str) -> bytes:
    """One pattern's write + read/compare phases, as badblocks printed them."""
    start = _PHASES.index(f"Testing with pattern {name}:".encode())
    nxt = _PHASES.find(b"Testing with pattern", start + 1)
    return _PHASES[start:nxt if nxt != -1 else len(_PHASES)]


def _pass(bad: int) -> bytes:
    """A full pass ending in badblocks' -v summary line (format from the real log)."""
    return _PHASES + f"Pass completed, {bad} bad blocks found. (0/0/{bad} errors)\n".encode()


def _write_log(tmp_path, data: bytes):
    path = tmp_path / "job.log"
    path.write_bytes(data)
    return path


def _reattached(log_path, passes=1):
    proc = subprocess.Popen(["true"])
    proc.wait()
    op = BadblocksWriteTestOperation()
    op._proc = None
    op._pid = proc.pid
    op._device = DEVICE
    op._log_path = log_path
    op._passes = passes
    return op


# ---------------------------------------------------------------------------
# _read_badblocks_outcome
# ---------------------------------------------------------------------------

def test_outcome_counts_passes_and_sums_bad_blocks(tmp_path):
    path = _write_log(tmp_path, HEADER + _pass(3) + _pass(0))
    assert _read_badblocks_outcome(path) == (2, 3)


def test_outcome_no_completed_pass(tmp_path):
    path = _write_log(tmp_path, HEADER + _pattern("0xaa"))
    assert _read_badblocks_outcome(path) == (0, 0)


def test_outcome_counts_summary_split_across_chunks_exactly_once(tmp_path, monkeypatch):
    data = HEADER + _pass(2) + _pass(1)
    path = _write_log(tmp_path, data)
    real_open = open

    class _SmallReads:
        def __init__(self, f):
            self._f = f

        def read(self, _n):
            return self._f.read(7)  # forces "Pass completed" lines across chunk edges

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._f.close()

    monkeypatch.setattr(badblocks_write_test, "open", lambda p, m: _SmallReads(real_open(p, m)), raising=False)
    assert _read_badblocks_outcome(path) == (2, 3)


def test_outcome_missing_log(tmp_path):
    assert _read_badblocks_outcome(tmp_path / "nope.log") == (0, 0)


# ---------------------------------------------------------------------------
# Reattached runs — the false-pass scenarios
# ---------------------------------------------------------------------------

def test_reattached_killed_mid_pass_fails(tmp_path):
    op = _reattached(_write_log(tmp_path, HEADER + _pattern("0xaa")))
    with pytest.raises(RuntimeError, match="0 of 1 pass"):
        op._watch_and_wait()
    assert op.get_progress().message == "Failed"


def test_reattached_bad_blocks_from_before_restart_still_fail(tmp_path):
    # Pass 1 found bad blocks before the restart; badblocks then ran a clean
    # pass 2 after it. Only the clean pass is in the tail we watched.
    log = HEADER + _pass(5)
    path = _write_log(tmp_path, log)
    op = _reattached(path)
    with open(path, "ab") as f:
        f.write(_pass(0))
    with pytest.raises(RuntimeError, match="5 bad block"):
        op._watch_and_wait(start_offset=len(log))


def test_reattached_run_that_finished_clean_passes(tmp_path):
    op = _reattached(_write_log(tmp_path, HEADER + _pass(0)))
    result = op._watch_and_wait()
    assert result == {"device": DEVICE, "bad_blocks": 0, "passes": 1}
    assert op.get_progress().message == "Done"


def test_requested_passes_must_all_complete(tmp_path):
    op = _reattached(_write_log(tmp_path, HEADER + _pass(0)), passes=2)
    with pytest.raises(RuntimeError, match="1 of 2 pass"):
        op._watch_and_wait()


# ---------------------------------------------------------------------------
# Finished while the backend was down — reattach() finds the process gone
# ---------------------------------------------------------------------------

_CONTEXT = DriveContext(guid="g", descriptor=DriveDescriptor(device_name=DEVICE, access_type="sat", info_name=DEVICE))
_PARAMS = {"block_size": 4096, "passes": 1}


def _reattach_data(log_path):
    proc = subprocess.Popen(["true"])
    proc.wait()
    return {"pid": proc.pid, "log_path": str(log_path), "device": DEVICE}


def test_finished_clean_during_downtime_recovers_pass(tmp_path):
    op = BadblocksWriteTestOperation()
    result = op.reattach(_CONTEXT, _PARAMS, _reattach_data(_write_log(tmp_path, HEADER + _pass(0))))
    assert result == {"device": DEVICE, "bad_blocks": 0, "passes": 1}
    assert op.get_progress().message == "Done"


def test_bad_blocks_found_before_downtime_kill_still_fails(tmp_path):
    # Pass 1 reported bad blocks; badblocks was then killed during its repeat pass.
    log = _write_log(tmp_path, HEADER + _pass(4) + _pattern("0xaa"))
    with pytest.raises(RuntimeError, match="4 bad block"):
        BadblocksWriteTestOperation().reattach(_CONTEXT, _PARAMS, _reattach_data(log))


def test_killed_mid_pass_during_downtime_stays_interrupted(tmp_path):
    log = _write_log(tmp_path, HEADER + _pattern("0xaa"))
    with pytest.raises(ReattachFailed, match="stopped before finishing"):
        BadblocksWriteTestOperation().reattach(_CONTEXT, _PARAMS, _reattach_data(log))


# ---------------------------------------------------------------------------
# A real badblocks run on a small file
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("patterns", ["standard", "random"])
def test_real_badblocks_run_on_a_clean_file_passes(tmp_path, monkeypatch, patterns):
    # Catches command-line problems the canned logs can't: before -v was added,
    # badblocks never printed its pass summary and a clean drive failed.
    monkeypatch.setattr(logged_process, "is_device_mounted", lambda _d: False)
    img = tmp_path / "drive.img"
    img.write_bytes(b"\x00" * (4 * 1024 * 1024))
    context = DriveContext(guid="g", descriptor=DriveDescriptor(str(img), "sat", str(img)))

    def _timeout(_signum, _frame):
        raise TimeoutError("badblocks run did not finish")

    previous = signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(30)
    try:
        result = BadblocksWriteTestOperation().run(context, _PARAMS | {"patterns": patterns})
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert result == {"device": str(img), "bad_blocks": 0, "passes": 1}


# ---------------------------------------------------------------------------
# Progress — fed the real log, so the phase structure is badblocks' own
# ---------------------------------------------------------------------------

# Log up to "25.33% done" in the 0x55 write phase (the 3rd of 8 phases).
_P55 = _pattern("0x55")
MID_0X55_WRITE = HEADER + _pattern("0xaa") + _P55[:_P55.index(b"25.33% done") + len(b"25.33% done")]

def _progress_while_feeding(op, data: bytes, chunk_size: int) -> list[float]:
    seen = []
    for i in range(0, len(data), chunk_size):
        op._on_log_bytes(data[i:i + chunk_size])
        if op._percent is not None:
            seen.append(op._percent)
    return seen


def test_progress_rises_steadily_through_all_eight_phases():
    op = BadblocksWriteTestOperation()
    seen = _progress_while_feeding(op, REAL_LOG, chunk_size=40)
    assert seen == sorted(seen), "progress went backwards"
    assert seen[-1] > 85  # last phase reached 94.67%: (7 * 100 + 94.67) / 8
    assert seen[-1] <= 99.0
    assert op._phases_started == 8


def test_progress_is_the_same_however_the_log_is_chunked():
    whole = BadblocksWriteTestOperation()
    whole._on_log_bytes(REAL_LOG)
    bytewise = BadblocksWriteTestOperation()
    _progress_while_feeding(bytewise, REAL_LOG, chunk_size=1)
    assert (bytewise._percent, bytewise._message) == (whole._percent, whole._message)


def test_progress_message_names_pass_pattern_and_phase():
    op = BadblocksWriteTestOperation()
    op._on_log_bytes(MID_0X55_WRITE)
    # 0x55's write phase is the 3rd phase: 2 done + 25.33% of the 3rd, over 8.
    assert op._message == "pass 1/1 · 0x55 write · 25.3%"
    assert op._percent == round((2 * 100 + 25.33) / 8, 1)


def test_progress_counts_across_passes():
    op = BadblocksWriteTestOperation()
    op._passes = 2
    op._on_log_bytes(HEADER + _pass(0) + _pattern("0xaa")[:200])
    assert op._message.startswith("pass 2/2 · 0xaa write")
    assert 50 <= op._percent < 60


def test_progress_marks_repeat_passes_and_stays_below_100():
    op = BadblocksWriteTestOperation()
    op._on_log_bytes(HEADER + _pass(3) + _pass(0))  # -p 1 repeated after finding bad blocks
    assert op._message.startswith("pass 2 (repeat after bad blocks)")
    assert op._percent == 99.0


def test_reattach_rebuilds_progress_from_the_whole_log(tmp_path):
    path = _write_log(tmp_path, MID_0X55_WRITE)
    op = BadblocksWriteTestOperation()
    op._log_path = path
    op._restore_reattach_data({})
    assert op._message == "pass 1/1 · 0x55 write · 25.3%"


# ---------------------------------------------------------------------------
# Summary log — the real log's lines, each phase collapsed to its last update
# ---------------------------------------------------------------------------

def test_summary_of_a_real_clean_pass(tmp_path):
    lines = list(_summarize_badblocks_log(_write_log(tmp_path, REAL_LOG)))
    assert lines == [
        "Checking for bad blocks in read-write mode",
        "From block 0 to 76799",
        "Testing with pattern 0xaa: 96.00% done, 0:06 elapsed. (0/0/0 errors) \u2026 done",
        "Reading and comparing: 50.67% done, 0:08 elapsed. (0/0/0 errors) \u2026 done",
        "Testing with pattern 0x55: 65.33% done, 0:12 elapsed. (0/0/0 errors) \u2026 done",
        "Reading and comparing: 42.67% done, 0:14 elapsed. (0/0/0 errors) \u2026 done",
        "Testing with pattern 0xff: 78.67% done, 0:19 elapsed. (0/0/0 errors) \u2026 done",
        "Reading and comparing: 84.00% done, 0:22 elapsed. (0/0/0 errors) \u2026 done",
        "Testing with pattern 0x00: 69.33% done, 0:25 elapsed. (0/0/0 errors) \u2026 done",
        "Reading and comparing: 94.67% done, 0:29 elapsed. (0/0/0 errors) \u2026 done",
        "Pass completed, 0 bad blocks found. (0/0/0 errors)",
    ]


def test_summary_of_a_run_killed_mid_phase_ends_at_its_last_update(tmp_path):
    lines = list(_summarize_badblocks_log(_write_log(tmp_path, MID_0X55_WRITE)))
    assert lines[-1] == "Testing with pattern 0x55: 25.33% done"


def test_summary_of_a_phase_with_no_update_before_done(tmp_path):
    # The first update shares the label's segment; with no later one it is the last.
    log = b"Reading and comparing:   0.00% done, 0:06 elapsed. (0/0/0 errors)\x08\x08\x08done   \n"
    assert list(_summarize_badblocks_log(_write_log(tmp_path, log))) == [
        "Reading and comparing: 0.00% done, 0:06 elapsed. (0/0/0 errors) \u2026 done",
    ]


def test_summary_is_the_same_however_the_log_is_chunked(tmp_path, monkeypatch):
    # Chunk boundaries fall inside updates and inside backspace runs.
    whole = list(_summarize_badblocks_log(_write_log(tmp_path, REAL_LOG)))
    real_open = open

    class _Tiny:
        def __init__(self, f):
            self._f = f

        def read(self, _n):
            return self._f.read(7)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._f.close()

    monkeypatch.setattr("builtins.open", lambda *a, **k: _Tiny(real_open(*a, **k)))
    assert list(_summarize_badblocks_log(tmp_path / "job.log")) == whole


def test_summary_keeps_error_lines(tmp_path):
    log = HEADER + b"badblocks: Input/output error during test data write, block 1234\n" + _pass(1)
    lines = list(_summarize_badblocks_log(_write_log(tmp_path, log)))
    assert "badblocks: Input/output error during test data write, block 1234" in lines
    assert lines[-1] == "Pass completed, 1 bad blocks found. (0/0/1 errors)"


# ---------------------------------------------------------------------------
# One random pattern (-t random) — fed a real log of
# `badblocks -w -s -v -b 4096 -c 1024 -p 1 -t random` on a 300 MB file, slowed
# (SIGSTOP/SIGCONT) so progress lines appear
# ---------------------------------------------------------------------------

REAL_RANDOM_LOG = (Path(__file__).parent / "fixtures" / "badblocks_w_s_v_t_random_one_clean_pass.log").read_bytes()
_RANDOM_PARAMS = {"patterns": "random", "block_size": 4096, "passes": 1, "max_bad_blocks": 0}


def _random_op() -> BadblocksWriteTestOperation:
    op = BadblocksWriteTestOperation()
    op._configure(_CONTEXT, _RANDOM_PARAMS)
    return op


def test_random_progress_has_two_phases_per_pass():
    op = _random_op()
    seen = _progress_while_feeding(op, REAL_RANDOM_LOG, chunk_size=40)
    assert seen == sorted(seen), "progress went backwards"
    assert op._phases_started == 2
    assert seen[-1] == round((100 + 92.0) / 2, 1)  # read-back's last update: 92.00%


def test_random_progress_message_names_the_random_pattern():
    op = _random_op()
    write_phase = REAL_RANDOM_LOG[:REAL_RANDOM_LOG.index(b"50.67% done") + len(b"50.67% done")]
    op._on_log_bytes(write_phase)
    assert op._message == "pass 1/1 · random write · 50.7%"
    assert op._percent == round(50.67 / 2, 1)


def test_random_clean_pass_passes(tmp_path):
    op = _reattached(_write_log(tmp_path, REAL_RANDOM_LOG))
    op._configure(_CONTEXT, _RANDOM_PARAMS)
    assert op._watch_and_wait() == {"device": DEVICE, "bad_blocks": 0, "passes": 1}


def test_random_summary_collapses_both_phases(tmp_path):
    lines = list(_summarize_badblocks_log(_write_log(tmp_path, REAL_RANDOM_LOG)))
    assert lines[2:] == [
        "Testing with random pattern: 76.00% done, 0:07 elapsed. (0/0/0 errors) … done",
        "Reading and comparing: 92.00% done, 0:12 elapsed. (0/0/0 errors) … done",
        "Pass completed, 0 bad blocks found. (0/0/0 errors)",
    ]


@pytest.mark.parametrize("patterns, full_drive_passes", [("standard", 8), ("random", 2)])
def test_surface_bytes_follow_the_patterns(patterns, full_drive_passes):
    context = DriveContext(guid="g", descriptor=_CONTEXT.descriptor, traits=DriveTraits(capacity_bytes=1000))
    params = {"patterns": patterns, "block_size": 4096, "passes": 2, "max_bad_blocks": 0}
    assert BadblocksWriteTestOperation.surface_bytes(context, params) == 1000 * full_drive_passes * 2
    assert BadblocksWriteTestOperation.bytes_moved({"passes": 2}, params, 1000) == 1000 * full_drive_passes * 2


def test_jobs_from_before_the_patterns_option_count_four_patterns():
    assert BadblocksWriteTestOperation.bytes_moved({"passes": 1}, {"block_size": 4096, "passes": 1}, 1000) == 8000


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def _command(monkeypatch, **params):
    monkeypatch.setattr(badblocks_write_test, "_find_badblocks", lambda: "badblocks")
    op = BadblocksWriteTestOperation()
    merged = {"patterns": "standard", "block_size": 4096, "passes": 1, "max_bad_blocks": 0} | params
    op._configure(_CONTEXT, merged)
    return op._build_command(_CONTEXT, merged)


def test_command_defaults_to_badblocks_own_patterns_and_no_limit(monkeypatch):
    assert _command(monkeypatch) == ["badblocks", "-w", "-s", "-v", "-b", "4096", "-c", "1024", "-p", "1", DEVICE]


def test_command_with_random_pattern_and_limit(monkeypatch):
    cmd = _command(monkeypatch, patterns="random", max_bad_blocks=64)
    assert cmd[-5:] == ["-t", "random", "-e", "64", DEVICE]


# ---------------------------------------------------------------------------
# Stop after N bad blocks (-e). The abort line is badblocks' own text from
# e2fsprogs 1.47.2 misc/badblocks.c; it can't be produced on a file, which has
# no bad blocks. After it, the cut-short pass still prints its summary.
# ---------------------------------------------------------------------------

_ABORT = b"Too many bad blocks, aborting test\n"
_LIMIT_PASS = (HEADER + _pattern("0xaa")[:300] + _ABORT
               + b"Pass completed, 64 bad blocks found. (0/64/0 errors)\n")


def _limited(op: BadblocksWriteTestOperation, limit: int = 64) -> list[int]:
    op._configure(_CONTEXT, {"block_size": 4096, "passes": 1, "max_bad_blocks": limit})
    stops = []
    op._terminate = lambda: stops.append(1)
    return stops


def test_limit_stops_badblocks_once_the_cut_short_pass_ends():
    op = BadblocksWriteTestOperation()
    stops = _limited(op)
    op._on_log_bytes(HEADER + _pattern("0xaa")[:300] + _ABORT)
    assert stops == []          # its summary is still to come
    op._on_log_bytes(b"Pass completed, 64 bad blocks found. (0/64/0 errors)\n")
    assert stops == [1]
    op._on_log_bytes(_pattern("0xaa"))   # the repeat pass, if it got going
    assert stops == [1]


def test_limit_found_split_across_chunks():
    op = BadblocksWriteTestOperation()
    stops = _limited(op)
    for i in range(0, len(_LIMIT_PASS), 5):
        op._on_log_bytes(_LIMIT_PASS[i:i + 5])
    assert stops == [1]


def test_stopped_at_limit_fails_naming_the_limit_despite_sigterm_exit(tmp_path):
    op = _reattached(_write_log(tmp_path, _LIMIT_PASS))
    _limited(op)
    op._on_log_bytes(_LIMIT_PASS)
    with pytest.raises(RuntimeError, match="64 bad block.*stopped at the limit of 64"):
        op._verdict(-signal.SIGTERM)
    assert op.get_progress().message == "Stopped — 64 bad block(s) found"


def test_reattach_after_the_limit_stops_a_repeat_pass_still_running(tmp_path, monkeypatch):
    # The limit's pass ended before the restart; badblocks went on to repeat
    # it. Replaying the log can't stop it (no pid yet), so following it must.
    path = _write_log(tmp_path, _LIMIT_PASS + _pattern("0xaa")[:300])
    op = BadblocksWriteTestOperation()
    stops = _limited(op)
    op._log_path = path
    op._restore_reattach_data({})
    assert op._stopped_at_limit
    stops.clear()
    followed = []
    monkeypatch.setattr(logged_process.LoggedProcessOperation, "_watch_and_wait",
                        lambda self, start_offset=0, startup_timeout=None: followed.append(list(stops)))
    op._watch_and_wait(start_offset=len(_LIMIT_PASS))
    assert followed == [[1]]   # stopped before following the log


# ---------------------------------------------------------------------------
# Block size against the drive (check_params)
# ---------------------------------------------------------------------------

def _sized(capacity: int | None, logical: int = 512) -> DriveContext:
    return DriveContext(guid="g", descriptor=_CONTEXT.descriptor, block_device="sdz",
                        traits=DriveTraits(capacity_bytes=capacity, logical_block_size=logical))


@pytest.mark.parametrize("capacity, logical, block_size", [
    (14 * 10**12, 512, 4096),        # Exos X16: 3.4e9 blocks, fits
    (20 * 10**12, 512, 8192),
    (None, 512, 4096),               # capacity unknown: nothing to check
])
def test_block_size_that_fits_is_accepted(capacity, logical, block_size):
    BadblocksWriteTestOperation.check_params(_sized(capacity, logical), {"block_size": block_size})


@pytest.mark.parametrize("capacity, logical, block_size, message", [
    (20 * 10**12, 512, 4096, "/dev/sdz (20.0 TB) needs 8192 or larger"),
    (8 * 10**12, 4096, 512, "needs 4096 or larger"),       # 4Kn: never below a sector
    (500 * 10**12, 512, 65536, "too many blocks for badblocks even at 65536"),
])
def test_block_size_too_small_for_the_drive_is_refused(capacity, logical, block_size, message):
    with pytest.raises(ParamError) as exc:
        BadblocksWriteTestOperation.check_params(_sized(capacity, logical), {"block_size": block_size})
    assert exc.value.field == "block_size"
    assert message in exc.value.message

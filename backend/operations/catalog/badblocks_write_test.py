"""
operations.catalog.badblocks_write_test — destructive bad-block scan using badblocks -w.

Writes a series of test patterns to every block of the device and reads them
back, flagging any that don't match. This is the definitive test for bad
sectors that a read-only scan cannot find. Process handling and restart
reattachment live in LoggedProcessOperation (operations.logged_process).

THIS OPERATION DESTROYS ALL DATA ON THE TARGET DEVICE. It refuses to run if any
partition of the device is currently mounted, checked via /proc/mounts at startup.

badblocks updates progress using backspace characters (\\b) to overwrite the
percentage in-place on the same stderr line — no \\r or \\n between updates until
the pattern completes — so progress is parsed from the raw bytes rather than
from lines.

Output routing:
  stderr: progress updates, plus "Pass completed, N bad blocks found." at the
          end of each pass — printed only with -v, and the verdict relies on it
  stdout: bad block numbers (one per line); discarded since we parse the count
          from the stderr summary line

Real -w -s -v output (e2fsprogs; \\b-overwritten progress shown as "|"):
    Checking for bad blocks in read-write mode
    From block 0 to 76799
    Testing with pattern 0xaa:   0.00% done, 0:00 elapsed. (0/0/0 errors)| 48.00% done, ...|done
    Reading and comparing:   0.00% done, 0:06 elapsed. (0/0/0 errors)| 50.67% done, ...|done
    ... the same for 0x55, 0xff, 0x00 (8 phases per pass, each 0-100%) ...
    Pass completed, 0 bad blocks found. (0/0/0 errors)
With -t random there is one pattern, so 2 phases per pass, and its write
phase reads "Testing with random pattern:".

-p N is not a pass count: badblocks repeats the whole test until N passes in
a row find no new bad blocks, so on a clean drive it runs exactly N passes.

-e N ("Too many bad blocks, aborting test") only cuts the current pass
short: the pass still ends with its summary, and since it found bad blocks
-p starts another (e2fsprogs 1.47.2 misc/badblocks.c). So once the limit is
hit, this operation stops badblocks itself after that pass's summary.
"""

import logging
import re
import shutil
from collections.abc import Iterator
from pathlib import Path

from drives.drive_models import DriveContext
from operations.logged_process import LoggedProcessOperation
from operations.operation import ParamError, ParamOption, ParamSpec, format_bytes

logger = logging.getLogger(__name__)

# Progress events, in the order badblocks prints them. Each pass has 8 phases
# (write + read/compare for each of 4 patterns) and each phase counts 0-100%.
_PROGRESS_EVENT_RE = re.compile(
    rb"Testing with (?:pattern (?P<pattern>0x[0-9a-fA-F]+)|(?P<random>random) pattern):"  # write phase starts
    rb"|(?P<readback>Reading and comparing:)"               # read/compare phase starts
    rb"|(?P<pct>\d+\.\d+)% done"                            # progress within the phase
    rb"|(?P<limit>Too many bad blocks, aborting test)"       # -e limit reached
    rb"|(?P<passdone>Pass completed,)"                       # a pass's summary line
)
# Matches "Pass completed, N bad blocks found." on stderr at end of each pass
_DONE_RE = re.compile(rb"Pass completed,\s+(\d+) bad block")

# Longest event text; a chunk tail this long may hold an event split across reads.
_EVENT_CARRY_BYTES = 64

# The "patterns" param: badblocks' four default patterns, or one random one.
_PATTERNS_STANDARD = "standard"
_PATTERNS_RANDOM = "random"
_PATTERN_COUNT = {_PATTERNS_STANDARD: 4, _PATTERNS_RANDOM: 1}


def _pattern_count(params: dict) -> int:
    """Patterns per pass. Jobs from before the option ran the four defaults."""
    return _PATTERN_COUNT[params.get("patterns", _PATTERNS_STANDARD)]


# badblocks counts blocks in 32 bits, so a drive must have fewer than 2^32
# blocks at the chosen size: 4096-byte blocks cover drives up to ~17.6 TB.
_MAX_BLOCKS = 2**32
_MIN_BLOCK_SIZE = 4096      # a 4K-sector drive must not be tested in smaller blocks
_MAX_BLOCK_SIZE = 65536     # the block_size param's own limit


def smallest_block_size(context: DriveContext) -> int:
    """The smallest block size badblocks can use on this drive: 4096 (or the
    drive's logical block size, if larger), doubled until the drive has fewer
    than 2^32 blocks. 4096 if the capacity isn't known."""
    size = max(_MIN_BLOCK_SIZE, context.traits.logical_block_size or 0)
    capacity = context.traits.capacity_bytes
    if capacity:
        while capacity // size >= _MAX_BLOCKS and size < _MAX_BLOCK_SIZE:
            size *= 2
    return size

_SBIN_PATH = "/usr/sbin:/usr/local/sbin:/sbin"


def _find_badblocks() -> str:
    """Locate the badblocks binary, checking PATH then common sbin locations."""
    found = shutil.which("badblocks") or shutil.which("badblocks", path=_SBIN_PATH)
    if not found:
        raise RuntimeError(
            "badblocks not found — install e2fsprogs (e.g. apt install e2fsprogs)"
        )
    return found


def _read_badblocks_outcome(path: Path) -> tuple[int, int]:
    """Scan a whole badblocks log; return (passes completed, bad blocks found).

    Each finished pass prints "Pass completed, N bad blocks found." where N is
    the blocks newly found in that pass, so they are summed. The log can be
    tens of MB (backspace progress for days), so it is streamed: each chunk is
    searched together with a short tail of the previous one, starting after the
    last match so a line split across chunks is found exactly once.
    """
    passes = 0
    bad_blocks = 0
    carry = b""
    try:
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                buf = carry + chunk
                last_end = 0
                for m in _DONE_RE.finditer(buf):
                    passes += 1
                    bad_blocks += int(m.group(1))
                    last_end = m.end()
                carry = buf[max(last_end, len(buf) - 256):]
    except OSError:
        pass
    return passes, bad_blocks


# A run of backspaces (one progress update overwriting the last) or a line end.
_SUMMARY_SPLIT_RE = re.compile(rb"(\x08+|\n)")
# Longest text kept from one progress update; real ones are ~60 bytes.
_SEGMENT_CAP = 4096


def _summarize_badblocks_log(path: Path) -> Iterator[str]:
    """The log's lines with each phase's progress collapsed to its last update.

    A phase line is "<label>: <update>" followed by many "\\b...<update>"
    overwrites and a final "\\b...done". It becomes
    "<label>: <last update> … done", keeping badblocks' own text, e.g.
        Testing with pattern 0xaa: 96.00% done, 0:06 elapsed. (0/0/0 errors) … done
    A phase cut short (killed, cancelled) ends at its last update, possibly
    itself cut short. Other lines
    (header, "Pass completed, ...", error messages) pass through unchanged.
    Streamed: one phase line can be tens of MB after days of progress.
    """
    head: bytes | None = None   # text before the first backspace run
    last = b""                  # most recent complete update after the head
    cur = bytearray()           # text since the last backspace run / line end

    def emit() -> str | None:
        if head is None:
            line = bytes(cur).rstrip()
        else:
            label, _, first_update = head.partition(b":")
            update = (last or first_update).strip()
            final = bytes(cur).strip()
            if b"%" in final:  # cut off mid-update (killed): that is the last update
                update, final = final, b""
            line = label + b": " + update
            if final:
                line += b" \xe2\x80\xa6 " + final  # " … "
        text = line.decode("utf-8", errors="replace")
        return text if text.strip() else None

    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            for token in _SUMMARY_SPLIT_RE.split(chunk):
                if not token:
                    continue
                if token == b"\n":
                    if (line := emit()) is not None:
                        yield line
                    head, last, cur = None, b"", bytearray()
                elif token[0] == 0x08:
                    if cur.strip():
                        if head is None:
                            head = bytes(cur)
                        else:
                            last = bytes(cur)
                    cur = bytearray()
                elif len(cur) < _SEGMENT_CAP:
                    cur += token[:_SEGMENT_CAP - len(cur)]
    if cur or head is not None:
        if (line := emit()) is not None:
            yield line


class BadblocksWriteTestOperation(LoggedProcessOperation):
    name = "Bad Block Scan (badblocks)"
    category = "Scan"
    tool = "badblocks"
    program = "badblocks"
    destructive = True
    params = [
        ParamSpec(name="patterns",   label="Patterns",            type="choice",  default=_PATTERNS_STANDARD,
                  options=[ParamOption(_PATTERNS_STANDARD, "Four patterns (0xaa, 0x55, 0xff, 0x00)"),
                           ParamOption(_PATTERNS_RANDOM, "One random pattern")],
                  tooltip="What badblocks writes and reads back over the whole drive (-t). Four patterns take about eight full-drive passes of time per pass; one random pattern takes two, and still checks every block can be written and read back."),
        ParamSpec(name="block_size", label="Block size (bytes)",  type="number",  default=4096, min=512, max=_MAX_BLOCK_SIZE,
                  tooltip="Block size badblocks tests in (-b). Match the drive's physical sector size (often 4096) for accurate bad-block numbers. badblocks can't count 2^32 or more blocks, so drives over about 17.6 TB need 8192 or larger; a size that's too small for a drive is refused."),
        ParamSpec(name="passes",     label="Clean passes required", type="number", default=1, min=1, max=4,
                  tooltip="badblocks repeats the whole test until this many passes in a row find no new bad blocks (-p). On a healthy drive that's exactly this many passes; each pass that finds bad blocks adds another."),
        ParamSpec(name="max_bad_blocks", label="Stop after bad blocks", type="number", default=0, min=0, max=1_000_000,
                  tooltip="Stop the test once this many bad blocks are found (-e), instead of finishing the pass and repeating it. A drive with this many is failing either way. 0 never stops early."),
    ]

    def __init__(self):
        super().__init__()
        self._passes = 1
        self._phases_per_pass = 2 * _PATTERN_COUNT[_PATTERNS_STANDARD]
        self._max_bad_blocks = 0
        self._limit_hit = False         # badblocks printed "Too many bad blocks"
        self._stopped_at_limit = False  # ...and its pass ended, so it was told to stop
        self._phases_started = 0
        self._phase_pct = 0.0
        self._phase_label = ""      # e.g. "0x55 write" | "0x55 read-back"
        self._current_pattern: str | None = None
        self._progress_carry = b""

    @classmethod
    def summarize(cls, result: dict) -> str | None:
        passes = result["passes"]
        return f"No bad blocks found in {passes} pass{'es' if passes != 1 else ''}"

    # Each pass writes and reads back each pattern over the whole drive.
    @classmethod
    def surface_bytes(cls, context: DriveContext, params: dict) -> int | None:
        capacity = context.traits.capacity_bytes
        return capacity * 2 * _pattern_count(params) * int(params["passes"]) if capacity else None

    @classmethod
    def bytes_moved(cls, result: dict, params: dict, capacity: int | None) -> int | None:
        return capacity * 2 * _pattern_count(params) * int(result["passes"]) if capacity else None

    @classmethod
    def check_params(cls, context: DriveContext, params: dict) -> None:
        block_size = int(params["block_size"])
        smallest = smallest_block_size(context)
        capacity = context.traits.capacity_bytes
        drive = context.block_device_path or context.guid
        if capacity:
            drive += f" ({format_bytes(capacity)})"
        if capacity and capacity // smallest >= _MAX_BLOCKS:
            raise ParamError("block_size", f"{drive} has too many blocks for badblocks even at {smallest}")
        if block_size < smallest:
            raise ParamError("block_size", f"{drive} needs {smallest} or larger")

    def _configure(self, context: DriveContext, params: dict) -> None:
        self._passes = int(params["passes"])
        self._phases_per_pass = 2 * _pattern_count(params)
        self._max_bad_blocks = int(params.get("max_bad_blocks", 0))

    def _build_command(self, context: DriveContext, params: dict) -> list[str]:
        cmd = [
            _find_badblocks(),
            "-w",
            "-s",
            "-v",  # required: without it badblocks never prints "Pass completed, N bad blocks found."
            "-b", str(int(params["block_size"])),
            "-c", "1024",
            "-p", str(self._passes),
        ]
        if params.get("patterns", _PATTERNS_STANDARD) == _PATTERNS_RANDOM:
            cmd += ["-t", "random"]
        if self._max_bad_blocks:
            cmd += ["-e", str(self._max_bad_blocks)]
        return cmd + [context.block_device_path]

    def _on_log_bytes(self, chunk: bytes) -> None:
        """Track the current phase and its percentage from badblocks' progress output.

        Events are handled in order; the unmatched tail after the last one is
        carried into the next chunk so an event split across reads is seen once.
        """
        buf = self._progress_carry + chunk
        last_end = 0
        for m in _PROGRESS_EVENT_RE.finditer(buf):
            last_end = m.end()
            if m.group("pattern") or m.group("random"):
                self._current_pattern = (m.group("pattern") or m.group("random")).decode("ascii")
                self._start_phase("write")
            elif m.group("readback"):
                self._start_phase("read-back")
            elif m.group("pct"):
                self._phase_pct = float(m.group("pct"))
            elif m.group("limit"):
                self._limit_hit = True
            elif self._limit_hit and not self._stopped_at_limit:
                # The cut-short pass has printed its summary; without this,
                # -p would start the test over.
                self._stopped_at_limit = True
                self._terminate()
        self._progress_carry = buf[max(last_end, len(buf) - _EVENT_CARRY_BYTES):]
        if self._phases_started:
            self._update_progress()

    def _watch_and_wait(self, start_offset: int = 0, startup_timeout: float | None = None) -> dict:
        # A reattach rebuilt state from the log: if the limit's pass had already
        # ended before the restart, badblocks may have gone on to repeat it.
        if self._stopped_at_limit:
            self._terminate()
        return super()._watch_and_wait(start_offset, startup_timeout)

    def _start_phase(self, kind: str) -> None:
        self._phases_started += 1
        self._phase_pct = 0.0
        self._phase_label = f"{self._current_pattern or '?'} {kind}"

    def _update_progress(self) -> None:
        phases_done = self._phases_started - 1
        total_phases = self._passes * self._phases_per_pass
        # Capped below 100 until the verdict: badblocks repeats passes after
        # finding bad blocks (-p), so it can run past the requested count.
        self._percent = round(min(99.0, (phases_done * 100 + self._phase_pct) / total_phases), 1)
        current_pass = phases_done // self._phases_per_pass + 1
        pass_label = (
            f"pass {current_pass}/{self._passes}" if current_pass <= self._passes
            else f"pass {current_pass} (repeat after bad blocks)"
        )
        self._message = f"{pass_label} · {self._phase_label} · {self._phase_pct:.1f}%"

    def _summarize_log(self, raw_log: Path) -> Iterator[str]:
        return _summarize_badblocks_log(raw_log)

    def _restore_reattach_data(self, reattach_data: dict) -> None:
        # Rebuild the progress position from everything logged so far; the base
        # class then follows only what is written after the restart.
        try:
            with open(self._log_path, "rb") as f:
                while chunk := f.read(1 << 20):
                    self._on_log_bytes(chunk)
        except OSError:
            pass

    def _finished_in_log(self) -> bool:
        # Finished all requested passes, or got far enough to report bad blocks
        # (real evidence about the drive even if it was killed afterwards).
        passes_done, bad_blocks = _read_badblocks_outcome(self._log_path)
        return passes_done >= self._passes or bad_blocks > 0

    def _verdict(self, returncode: int | None) -> dict:
        device = self._device
        passes = self._passes
        passes_done, bad_blocks = _read_badblocks_outcome(self._log_path)
        if self._stopped_at_limit and bad_blocks > 0:
            # Stopped by us (SIGTERM), so the exit code says nothing.
            self._percent = 100.0
            self._message = f"Stopped — {bad_blocks} bad block(s) found"
            logger.warning("badblocks write test on %s: stopped at the limit, %d bad block(s) found", device, bad_blocks)
            raise RuntimeError(
                f"{bad_blocks} bad block(s) found on {device} — stopped at the limit of {self._max_bad_blocks}"
            )
        if returncode not in (0, 1, None):
            self._message = "Failed"
            raise RuntimeError(f"badblocks exited with code {returncode}")

        self._percent = 100.0
        if bad_blocks == 0 and passes_done < passes:
            self._message = "Failed"
            raise RuntimeError(
                f"badblocks exited after {passes_done} of {passes} pass(es) — "
                "the run did not finish (process killed?)"
            )
        if bad_blocks > 0:
            self._message = f"Done — {bad_blocks} bad block(s) found"
            logger.warning("badblocks write test on %s: %d bad block(s) found", device, bad_blocks)
            raise RuntimeError(f"{bad_blocks} bad block(s) found on {device}")

        self._message = "Done"
        logger.info("badblocks write test on %s: no bad blocks found", device)
        return {"device": device, "bad_blocks": 0, "passes": passes}

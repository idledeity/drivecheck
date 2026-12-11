#!/usr/bin/env python3
"""
score_backblaze.py — How well the health score predicts drive failures, judged
on Backblaze's Drive Stats (real drives, with the day each one failed).

Scores every hard drive as DriveCheck would have on each observation date,
then counts which failed in the days after. Reports, per status and per
signal, the observed failure rate and its lift: failures over the number
expected if each drive failed at its own model's average rate, so a signal
isn't credited for merely being common on a bad model.

Usage (from backend/, any Python 3.11+ with no extra packages):

    .venv/bin/python ../scripts/score_backblaze.py --cache <dir> <quarter.zip>...

Quarterly zips: https://www.backblaze.com/cloud-storage/resources/hard-drive-test-data
(1-2 GB each). The first run extracts what it needs into --cache.

What the data can't judge: the drive's own verdict and thresholds, self-tests
(not in it), and SAS or NVMe drives. Data-center drives also have their
failures partly *decided* by SMART values, as Backblaze pulls drives early.
"""

import argparse
import csv
import io
import json
import sys
import zipfile
from bisect import bisect_left, bisect_right
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from analysis.health import score_health          # noqa: E402
from drives.drive_models import DCSignals          # noqa: E402

ATTRS = (5, 9, 10, 184, 187, 188, 193, 194, 196, 197, 198, 199)
GROWING = (("reallocated", 5), ("uncorrected", 198), ("reported_uncorrect", 187), ("pending", 197))
HISTORY_DAYS = (28, 21, 14, 7)      # reads before the observation date, for growth
# Too small to be hard drives in this fleet, or known SSD / virtual models.
_NOT_HDD = ("SSD", "DELLBOSS", "MTFD", "SSDSC", "CT250", "WDS", "ZA", "MZ7", "Micron")
MAX_HOURS = 1_000_000


def day_members(zips):
    days = {}
    for z in zips:
        with zipfile.ZipFile(z) as archive:
            for name in archive.namelist():
                stem = Path(name).stem
                if name.endswith(".csv") and "MACOSX" not in name and len(stem) == 10:
                    days[stem] = (str(z), name)
    return days


def _rows(where):
    with zipfile.ZipFile(where[0]) as archive, archive.open(where[1]) as raw:
        yield from csv.reader(io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline=""))


def extract_failures(args):
    """Serials of the drives that failed on a day."""
    day, where = args
    rows = _rows(where)
    col = {n: i for i, n in enumerate(next(rows))}
    f, s = col["failure"], col["serial_number"]
    return day, [r[s] for r in rows if len(r) > f and r[f] == "1"]


def extract_day(args):
    """{serial: [model, attr raw values…]} of a day's hard drives."""
    day, where, out = args
    if out.exists():
        return day
    rows = _rows(where)
    col = {n: i for i, n in enumerate(next(rows))}
    idx = [col.get(f"smart_{a}_raw") for a in ATTRS]
    drives = {}
    for r in rows:
        model = r[col["model"]]
        if any(x in model for x in _NOT_HDD):
            continue
        values = [int(float(r[i])) if i is not None and i < len(r) and r[i] else None for i in idx]
        if values[ATTRS.index(9)] is not None:
            drives[r[col["serial_number"]]] = [model, *values]
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(drives))
    tmp.rename(out)
    return day


def signals_of(a):
    hours = a[9] if a[9] is not None and a[9] <= MAX_HOURS else None
    return DCSignals(smart_passed=True, power_on_hours=hours, temp=a[194] & 0xFF if a[194] is not None else None,
                     reallocated=a[5], pending=a[197], uncorrected=a[198], crc_errors=a[199],
                     reported_uncorrect=a[187], reallocated_events=a[196], load_unload_cycles=a[193])


class Drive:
    __slots__ = ("serial", "model", "a", "failed", "score", "status", "factors", "grown", "expected")


def observe(cache, obs, horizon, failures):
    """Every drive on an observation date, scored, with whether it failed."""
    load = lambda d: json.loads((cache / f"{d.isoformat()}.json").read_text())   # noqa: E731
    now = load(obs)
    past = [(obs - timedelta(days=n), load(obs - timedelta(days=n))) for n in HISTORY_DAYS]
    at = datetime(obs.year, obs.month, obs.day, tzinfo=UTC)
    end = obs + timedelta(days=horizon)
    out = []
    for serial, (model, *values) in now.items():
        d = Drive()
        d.serial, d.model, d.a = serial, model, dict(zip(ATTRS, values))
        fail = failures.get(serial)
        if fail and fail <= obs:
            continue
        d.failed = bool(fail and fail <= end)
        hist = {sig: [] for sig, _ in GROWING}
        d.grown = {}
        olds = [(day, dict(zip(ATTRS, rows[serial][1:]))) for day, rows in past if serial in rows]
        for day, old in olds:
            t = datetime(day.year, day.month, day.day, tzinfo=UTC)
            for sig, attr in GROWING:
                if old[attr] is not None:
                    hist[sig].append((t, old[attr]))
        if olds:
            first = olds[0][1]
            d.grown = {k: max(0, d.a[k] - first[k]) for k in ATTRS if d.a[k] is not None and first[k] is not None}
        health = score_health(signals_of(d.a), None, at, hist)
        d.score, d.status = health.health_pct, health.health_status
        d.factors = {f["key"] for f in health.factors}
        out.append(d)
    base, n = Counter(), Counter()
    for d in out:
        n[d.model] += 1
        base[d.model] += d.failed
    for d in out:
        d.expected = base[d.model] / n[d.model]
    return out


def line(label, group, horizon):
    n, f = len(group), sum(d.failed for d in group)
    exp = sum(d.expected for d in group)
    rate = f / n if n else 0
    lo, hi = wilson(f, n)
    lift = f"{f / exp:6.1f}x" if exp else "     –"
    print(f"  {label:34}{n:>9,}{f:>7,}{rate:>9.2%}  [{lo:.2%}–{hi:.2%}]{lift:>9}")


def wilson(k, n, z=1.96):
    if not n:
        return 0, 0
    p = k / n
    mid, half = p + z * z / (2 * n), z * ((p * (1 - p) + z * z / (4 * n)) / n) ** .5
    return max(0, (mid - half) / (1 + z * z / n)), (mid + half) / (1 + z * z / n)


def auc(drives, key):
    """Chance a drive that failed is ranked worse than one that didn't."""
    good = sorted(key(d) for d in drives if not d.failed)
    bad = [key(d) for d in drives if d.failed]
    wins = sum(len(good) - bisect_right(good, b) + (bisect_right(good, b) - bisect_left(good, b)) / 2 for b in bad)
    return wins / (len(good) * len(bad)) if good and bad else float("nan")


BUCKETS = ((1, 1), (2, 9), (10, 99), (100, 999), (1000, None))
_low16 = lambda v: v & 0xFFFF   # noqa: E731


def report(drives, horizon):
    head = f"  {'':34}{'drives':>9}{'failed':>7}{'rate':>9}  {'95% range':15}{'lift':>9}"
    total = sum(d.failed for d in drives)
    print(f"\n{len(drives):,} hard drives, {total:,} failed within {horizon} days. AUC {auc(drives, lambda d: d.score):.3f}")
    print("\nBy status\n" + head)
    for s in ("Healthy", "Aging", "Degraded", "Failing", "Critical"):
        line(s, [d for d in drives if d.status == s], horizon)
    print("\nBy score\n" + head)
    for lo, hi in ((100, 100), (95, 99), (80, 94), (70, 79), (60, 69), (50, 59), (40, 49), (30, 39), (15, 29), (1, 14)):
        line(f"{lo}–{hi}", [d for d in drives if lo <= d.score <= hi], horizon)
    ranked = sorted(drives, key=lambda d: d.score)
    print("\nFailures caught by the worst-scored drives")
    for pct in (.5, 1, 2, 5):
        k = int(len(ranked) * pct / 100)
        print(f"  worst {pct}% : {sum(d.failed for d in ranked[:k]) / total:.0%} of failures")
    signals = ((5, "reallocated"), (197, "pending"), (198, "uncorrected"), (187, "reported uncorrect"),
               (188, "command timeout (unscored)"), (184, "end-to-end (unscored)"), (10, "spin retry (unscored)"), (199, "CRC"))
    for attr, name in signals:
        get = lambda d, a=attr: None if d.a[a] is None else _low16(d.a[a]) if a == 188 else d.a[a]   # noqa: E731
        print(f"\n{name}\n" + head)
        line("0", [d for d in drives if get(d) == 0], horizon)
        for lo, hi in BUCKETS:
            line(f"{lo}–{hi or ''}", [d for d in drives if (v := get(d)) is not None and v >= lo and (hi is None or v <= hi)], horizon)
    print(f"\nGrown over the last {HISTORY_DAYS[0]} days vs. settled (count > 0)\n" + head)
    for attr, name in signals:
        have = [d for d in drives if d.a[attr]]
        if attr == 188:
            continue
        line(f"{name}: settled", [d for d in have if d.grown.get(attr) == 0], horizon)
        line(f"{name}: grew", [d for d in have if d.grown.get(attr, 0) > 0], horizon)
    clean = [d for d in drives if d.score >= 80]
    print("\nUnscored signals on drives scored Healthy or Aging\n" + head)
    line("all Healthy/Aging", clean, horizon)
    for attr, name in signals[4:7]:
        line(f"{name} > 0", [d for d in clean if d.a[attr] and (attr != 188 or _low16(d.a[attr]))], horizon)
    print("\nPower-on hours (drives with no media errors)\n" + head)
    no_media = [d for d in drives if not (d.a[5] or d.a[197] or d.a[198] or d.a[187])]
    for lo, hi in ((0, 1000), (1000, 10_000), (10_000, 20_000), (20_000, 30_000), (30_000, 40_000), (40_000, 50_000), (50_000, 70_000), (70_000, 100_000), (100_000, 10**7)):
        line(f"{lo:,}–{hi:,} h", [d for d in no_media if d.a[9] is not None and lo <= d.a[9] < hi], horizon)
    print("\nTemperature (drives with no media errors)\n" + head)
    for lo, hi in ((0, 25), (25, 30), (30, 35), (35, 40), (40, 45), (45, 50), (50, 100)):
        line(f"{lo}–{hi} °C", [d for d in no_media if d.a[194] is not None and lo <= (d.a[194] & 255) < hi], horizon)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("zips", nargs="+", type=Path)
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--observe", nargs="+", default=["2026-01-30", "2026-04-01"])
    ap.add_argument("--horizon", type=int, default=90)
    ap.add_argument("--jobs", type=int, default=10)
    args = ap.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    days = day_members(args.zips)
    obs = [date.fromisoformat(o) for o in args.observe]
    need = {(o - timedelta(days=n)).isoformat() for o in obs for n in (0, *HISTORY_DAYS)}
    if missing := need - days.keys():
        ap.error(f"not in the zips: {sorted(missing)}")
    if max(obs) + timedelta(days=args.horizon) > date.fromisoformat(max(days)):
        ap.error("the horizon runs past the last day in the zips")
    with ProcessPoolExecutor(args.jobs) as pool:
        fail_file = args.cache / f"failures_{min(days)}_{max(days)}.json"
        if not fail_file.exists():
            by_serial = {}
            for day, serials in pool.map(extract_failures, sorted(days.items())):
                for s in serials:
                    by_serial.setdefault(s, day)
            fail_file.write_text(json.dumps(by_serial))
        list(pool.map(extract_day, [(d, days[d], args.cache / f"{d}.json") for d in sorted(need)]))
    failures = {s: date.fromisoformat(d) for s, d in json.loads(fail_file.read_text()).items()}
    for o in obs:
        print(f"\n{'=' * 30} {o} {'=' * 30}")
        report(observe(args.cache, o, args.horizon, failures), args.horizon)


if __name__ == "__main__":
    main()

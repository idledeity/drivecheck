"""
analysis.health.factors.counts_growing — Media counts that rose recently. A
count still rising is the clearest sign a drive is failing, more than how many
it has (judged by signal_curves): reallocations mean the drive is still
finding sectors it must replace, uncorrected errors that it recently couldn't
read data at all, pending sectors that it can't now. Every rise in the window
counts; a count that stops rising loses this factor once the window passes.
Pending sectors count as growing only while some are still pending: once
rewritten or remapped they're dealt with (and a remap counts as a
reallocation).

The curves follow Backblaze's drives (scripts/score_backblaze.py): of those
whose count had risen in the last month, the share failing within 90 days was
8-9% for a single reallocation, about 12% for a few pending sectors, 11-14%
for a few reported uncorrectable errors, against 0.4% of all drives.

Uncorrected counts are often lifetime totals (SAS, NVMe) that never go down,
so their standing count weighs no more than reallocations: recent ones carry
the weight here.
"""

from dataclasses import dataclass
from datetime import timedelta

from analysis.health.curves import Curve, log_curve
from analysis.health.model import MEDIA, Factor, HealthFacts

WINDOW = timedelta(days=30)


@dataclass(frozen=True)
class Growth:
    signal: str
    key: str
    label: str
    curve: Curve
    weight: float
    while_nonzero: bool = False     # only growing while the count isn't back to 0


_UNREADABLE = log_curve([(1, 50), (10, 37), (100, 24), (1000, 12), (10_000, 6)])

GROWTH = (
    # Even one new reallocation is a drive still losing sectors.
    Growth("reallocated", "reallocations_growing", "Reallocations growing",
           log_curve([(1, 60), (10, 50), (100, 35), (1000, 20), (10_000, 10)]), 0.35),
    # Data the drive couldn't read, recently: judged as pending sectors are.
    Growth("uncorrected", "uncorrected_growing", "Uncorrected errors growing", _UNREADABLE, 0.35),
    Growth("reported_uncorrect", "reported_uncorrect_growing", "Reported uncorrectable errors growing",
           _UNREADABLE, 0.35),
    Growth("pending", "pending_growing", "Pending sectors growing", _UNREADABLE, 0.35, while_nonzero=True),
)


class CountsGrowing:
    name = "counts_growing"

    def evaluate(self, facts: HealthFacts) -> list[Factor]:
        if facts.at is None:
            return []
        since = facts.at - WINDOW
        factors = []
        for g in GROWTH:
            current = getattr(facts.signals, g.signal)
            changes = facts.history.get(g.signal) or []
            if current is None or not changes or (g.while_nonzero and not current):
                continue
            # The value at the window's start (or the first reading, if the
            # drive was first read within it), every value since, this read's.
            values = [v for t, v in changes if t <= since][-1:]
            values += [v for t, v in changes if since < t <= facts.at] + [current]
            grown = sum(max(0, b - a) for a, b in zip(values, values[1:]))
            if grown > 0:
                factors.append(Factor(
                    key=g.key, kind=MEDIA, label=g.label, signal=g.signal,
                    value=f"+{grown:,.0f} in {WINDOW.days} days ({values[0]:,.0f} → {current:,.0f})",
                    standalone=g.curve(grown), weight=g.weight,
                ))
        return factors

    def signal_curves(self) -> dict:
        return {}

    def history_needs(self) -> dict[str, timedelta]:
        return {g.signal: WINDOW for g in GROWTH}

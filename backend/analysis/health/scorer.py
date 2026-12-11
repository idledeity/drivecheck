"""
analysis.health.scorer — A scorer: factor tests plus a combiner, and the rules
every scorer shares (Unrated without a SMART verdict, or with nothing read to
back a passing one; per-signal flags from the factor that judged the signal).
"""

import logging
from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property

from analysis.health.curves import first_where
from analysis.health.model import DRIVE, MEDIA, Combiner, Factor, FactorTest, HealthFacts
from drives.drive_models import DriveHealth

logger = logging.getLogger(__name__)

_FLAG_RANK = ("ok", "warn", "crit")

# Attribute metrics the drive measures against its own limit.
_LIMIT_METRICS = ("normalized_value", "available_spare", "percentage_used")


def _has_evidence(facts: HealthFacts, factors: list[Factor]) -> bool:
    """Whether the read says anything about the drive's condition beyond "SMART
    passed": a sector or error count (even 0), an attribute with a limit, or a
    failure the drive reported. Age and temperature don't count: a drive whose
    error counts weren't read could be in any state."""
    return (any(f.kind in (DRIVE, MEDIA) for f in factors)
            or any((row.get("metric") or {}).get("kind") in _LIMIT_METRICS for row in facts.attributes))


@dataclass(frozen=True)
class Scorer:
    name: str
    tests: tuple[FactorTest, ...]
    combiner: Combiner

    def score(self, facts: HealthFacts) -> DriveHealth:
        factors = [f for test in self.tests for f in test.evaluate(facts)]

        # A signal more than one factor judges (its count, and its count
        # rising) is flagged by the worst of them.
        flags = {key: "ok" for key in self.signal_thresholds}
        for f in factors:
            if f.signal in flags:
                flags[f.signal] = max(flags[f.signal], self.combiner.flag(f.standalone), key=_FLAG_RANK.index)
        flags["smart_passed"] = "crit" if facts.signals.smart_passed is False else "ok"

        if facts.signals.smart_passed is None:
            logger.debug("not scored: no SMART verdict; flags=%s", flags)
            return DriveHealth(signal_flags=flags)
        if not _has_evidence(facts, factors):
            logger.debug("not scored: a SMART verdict but nothing else read; flags=%s", flags)
            return DriveHealth(signal_flags=flags)

        combined = self.combiner.combine(factors)
        status = self.combiner.status_for(combined.score)
        logger.debug("scored health (%s): %s %s factors=%s", self.name, combined.score, status, combined.factors)
        return DriveHealth(health_pct=combined.score, health_status=status, signal_flags=flags,
                           factors=combined.factors, floor=combined.floor)

    @cached_property
    def history_needs(self) -> dict[str, timedelta]:
        """Each signal any test reads earlier values of, and the furthest
        back one asks for: what callers fetch into HealthFacts.history."""
        needs: dict[str, timedelta] = {}
        for test in self.tests:
            # Optional: a test that judges no change over time needn't have it.
            for signal, back in getattr(test, "history_needs", dict)().items():
                needs[signal] = max(back, needs.get(signal, back))
        return needs

    @cached_property
    def signal_thresholds(self) -> dict[str, dict[str, int | None]]:
        """Value at or above which each curve-judged signal is flagged warn /
        crit, for charts and the SMART page to draw the same lines."""
        flag = self.combiner.flag
        return {
            key: {"warn_gte": first_where(curve, lambda s: flag(s) != "ok"),
                  "crit_gte": first_where(curve, lambda s: flag(s) == "crit")}
            for test in self.tests for key, curve in test.signal_curves().items()
        }

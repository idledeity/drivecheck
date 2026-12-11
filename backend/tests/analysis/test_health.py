from datetime import UTC, datetime, timedelta

import pytest

from analysis.health import DEFAULT_SCORER, active_scorer, health_thresholds, score_health, score_signals
from analysis.health.combiners.worst_first import WorstFirst
from analysis.health.factors.signal_curves import SIGNAL_FACTORS, SignalCurves
from analysis.health.model import STATUSES, Combined, Factor, HealthFacts
from analysis.health.scorer import Scorer
from drives.drive_models import DCSignals

HEALTH_BANDS = WorstFirst.bands
SIGNAL_THRESHOLDS = DEFAULT_SCORER.signal_thresholds


def _ok(**kw):
    """A passing drive whose error counts were read (else it's Unrated)."""
    return DCSignals(**{"smart_passed": True, "reallocated": 0, **kw})


def _factor(health, key):
    return next(f for f in health.factors if f["key"] == key)


# ── bands ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("score,status", [
    (100, "Healthy"), (95, "Healthy"), (94, "Aging"), (80, "Aging"), (79, "Degraded"),
    (40, "Degraded"), (39, "Failing"), (15, "Failing"), (14, "Critical"), (1, "Critical"),
])
def test_status_bands(score, status):
    assert WorstFirst().status_for(score) == status


def test_no_verdict_is_unrated():
    health = score_health(DCSignals(reallocated=5))
    assert (health.health_pct, health.health_status, health.factors) == (None, None, [])
    assert health.signal_flags["reallocated"] == "warn"


@pytest.mark.parametrize("signals", [{}, {"temp": 22}, {"temp": 60, "power_on_hours": 70_000}])
def test_passing_with_no_error_counts_read_is_unrated(signals):
    health = score_health(DCSignals(smart_passed=True, **signals))
    assert (health.health_pct, health.health_status, health.factors) == (None, None, [])


@pytest.mark.parametrize("signals", [{"reallocated": 0}, {"pending": 0}, {"uncorrected": 0}])
def test_a_zero_error_count_is_enough_to_score(signals):
    assert score_health(DCSignals(smart_passed=True, **signals)).health_pct == 100


def test_an_attribute_with_a_limit_is_enough_to_score():
    extras = {"smart_attributes": [{"key": "ata_1", "label": "Raw Read Error Rate", "value": "0",
                                    "metric": {"kind": "normalized_value", "measured": 100, "drive_threshold": 16}}]}
    assert score_health(DCSignals(smart_passed=True), extras).health_pct == 100


def test_clean_drive_is_100_with_no_factors():
    health = score_health(_ok(reallocated=0, pending=0, power_on_hours=20_000, temp=30))
    assert (health.health_pct, health.health_status, health.factors) == (100, "Healthy", [])
    assert set(health.signal_flags.values()) == {"ok"}


# ── the drive's own verdict ─────────────────────────────────────────────────

def test_drive_saying_it_is_failing_is_critical():
    health = score_health(DCSignals(smart_passed=False))
    assert health.health_status == "Critical"
    assert health.signal_flags["smart_passed"] == "crit"
    assert _factor(health, "drive_verdict")["role"] == "start"


def test_sas_verdict_names_the_drives_reason_once():
    extras = {"smart_attributes": [{
        "key": "smart_status", "label": "SMART Overall Status", "value": "FAILED",
        "detail": "Data channel impending failure data error rate too high", "drive_report": "failed",
    }]}
    health = score_health(DCSignals(smart_passed=False), extras)
    verdicts = [f for f in health.factors if f["kind"] == "drive"]
    assert [f["value"] for f in verdicts] == ["Data channel impending failure data error rate too high"]


def test_attribute_failing_now_is_critical_even_with_a_passing_verdict():
    extras = {"smart_attributes": [{
        "key": "ata_3", "label": "Spin Up Time", "value": "0", "drive_report": None,
        "metric": {"kind": "normalized_value", "measured": 20, "drive_threshold": 21},
    }]}
    health = score_health(_ok(), extras)
    assert health.health_status == "Critical"
    assert "Spin Up Time" in _factor(health, "drive_verdict")["value"]


def test_attribute_failed_in_the_past_is_degraded_but_old_heat_is_not():
    past = {"key": "ata_3", "label": "Spin Up Time", "value": "0", "drive_report": "past"}
    heat = {"key": "ata_190", "label": "Airflow Temperature Cel", "value": "30", "drive_report": "past", "signal": "temp"}
    assert score_health(_ok(), {"smart_attributes": [past]}).health_status == "Degraded"
    assert score_health(_ok(), {"smart_attributes": [heat]}).health_status == "Healthy"


def _test(label, report, value="x"):
    return {"key": "t", "label": label, "value": value, "drive_report": report}


@pytest.mark.parametrize("log, counts", [     # newest first
    ([("Short offline", "ok"), ("Extended offline", "failed")], True),
    ([("Conveyance offline", "ok"), ("Extended offline", "failed")], True),
    ([("Extended offline", "marginal"), ("Extended offline", "failed")], True),    # aborted
    ([("Extended offline", "ok"), ("Extended offline", "failed")], False),
    ([("Extended captive", "ok"), ("Extended offline", "failed")], False),
    ([("Extended offline", "ok"), ("Short offline", "failed")], False),
    ([("Short offline", "ok"), ("Short offline", "failed")], False),
    ([("Short offline", "ok"), ("Extended offline", "ok"), ("Extended offline", "failed")], False),
    ([("Background short", "ok"), ("Background long", "failed")], True),           # SAS
    ([("Foreground long", "ok"), ("Background long", "failed")], False),
])
def test_a_failed_self_test_counts_until_one_that_covers_as_much_passes(log, counts):
    health = score_health(_ok(), {"self_test_log": [_test(*entry) for entry in log]})
    assert [f["key"] for f in health.factors] == (["self_test"] if counts else [])


def test_a_self_test_still_running_has_not_cleared_a_failure():
    log = [_test("Extended offline", "ok", "Self-test routine in progress"), _test("Extended offline", "failed")]
    assert score_health(_ok(), {"self_test_log": log}).health_status == "Failing"


def test_only_a_self_test_failure_not_passed_since_counts():
    failed = {"key": "t0", "label": "Extended offline", "value": "Completed: read failure", "drive_report": "failed"}
    passed = {"key": "t0", "label": "Extended offline", "value": "Completed without error", "drive_report": "ok"}
    assert score_health(_ok(), {"self_test_log": [failed, passed]}).health_status == "Failing"
    assert score_health(_ok(), {"self_test_log": [passed, failed]}).health_status == "Healthy"


# ── media ───────────────────────────────────────────────────────────────────

def test_one_reallocated_sector_is_degraded():
    health = score_health(_ok(reallocated=1))
    assert (health.health_pct, health.health_status) == (79, "Degraded")
    assert health.signal_flags["reallocated"] == "warn"


@pytest.mark.parametrize("signal", ["pending", "uncorrected", "reported_uncorrect", "reallocated"])
def test_media_counts_fall_with_each_tenfold(signal):
    scores = [score_health(_ok(**{signal: n})).health_pct for n in (1, 10, 100, 1000)]
    assert scores == sorted(scores, reverse=True) and len(set(scores)) == 4
    assert scores[0] < HEALTH_BANDS["aging_gte"]


def test_heavy_pending_is_failing_and_thousands_critical():
    assert score_health(_ok(pending=108)).health_status == "Failing"
    assert score_health(_ok(pending=5000)).health_status == "Critical"
    assert score_health(_ok(pending=108)).signal_flags["pending"] == "crit"


# ── combining ───────────────────────────────────────────────────────────────

def test_worst_factor_starts_and_others_lower_it():
    health = score_health(_ok(pending=108, uncorrected=7, reallocated=5, power_on_hours=53_647))
    start, *rest = health.factors
    assert (start["key"], start["role"]) == ("pending", "start")
    assert health.health_pct < start["standalone"]
    assert all(f["role"] == "adds" and f["points"] <= 0 for f in rest)
    assert health.health_status == "Failing"


def test_a_comorbidity_takes_its_weights_share_of_its_lost_health():
    alone = score_health(_ok(reallocated=1)).health_pct
    both = score_health(_ok(reallocated=1, power_on_hours=70_000))
    poh = _factor(both, "power_on_hours")
    expected = alone * (1 - SIGNAL_FACTORS["power_on_hours"].weight * (100 - poh["standalone"]) / 100)
    assert both.health_pct == round(expected)


def test_score_never_reaches_zero_for_a_drive_that_answers():
    health = score_health(DCSignals(smart_passed=False, pending=50_000, uncorrected=50_000, reallocated=50_000))
    assert health.health_pct >= 1


# ── wear and environment ────────────────────────────────────────────────────

def test_old_clean_drive_is_aging_not_degraded():
    health = score_health(_ok(power_on_hours=67_000, reallocated=0))
    assert health.health_status == "Aging"
    assert health.signal_flags["power_on_hours"] == "warn"


def test_age_and_wear_alone_never_go_below_aging():
    health = score_health(_ok(power_on_hours=200_000, load_unload_cycles=5_000_000, temp=70))
    assert (health.health_pct, health.floor) == (80, 80)


def test_heat_alone_stays_healthy():
    health = score_health(_ok(temp=60))
    assert (health.health_status, health.floor) == ("Healthy", 95)
    assert health.signal_flags["temp"] == "warn"


def test_wear_is_never_flagged_crit():
    flags = score_health(_ok(power_on_hours=500_000, load_unload_cycles=9_000_000)).signal_flags
    assert (flags["power_on_hours"], flags["load_unload_cycles"]) == ("warn", "warn")


def test_rated_cycle_count_is_judged_against_the_drives_own_rating():
    extras = {"smart_attributes": [{
        "key": "load_unload_cycles", "label": "Load/Unload Cycles", "value": "300,000 / 300,000",
        "signal": "load_unload_cycles",
        "metric": {"kind": "rated_lifetime", "measured": 300_000, "drive_threshold": 300_000},
    }]}
    health = score_health(_ok(load_unload_cycles=300_000), extras)
    assert _factor(health, "load_unload_cycles")["value"] == "100% of rated"
    assert health.signal_flags["load_unload_cycles"] == "warn"
    # Without the rating, 300k is under the generic curve.
    assert score_health(_ok(load_unload_cycles=300_000)).signal_flags["load_unload_cycles"] == "ok"


# ── thresholds ──────────────────────────────────────────────────────────────

def test_thresholds_are_where_the_curves_cross():
    assert SIGNAL_THRESHOLDS["reallocated"] == {"warn_gte": 1, "crit_gte": 1001}
    assert SIGNAL_THRESHOLDS["power_on_hours"]["crit_gte"] is None
    for key, limits in SIGNAL_THRESHOLDS.items():
        if limits["warn_gte"] is not None:
            assert score_health(_ok(**{key: limits["warn_gte"]})).signal_flags[key] != "ok"
            assert score_health(_ok(**{key: limits["warn_gte"] - 1})).signal_flags[key] == "ok"


# ── stored facts ────────────────────────────────────────────────────────────

def test_score_signals_judges_a_stored_dict_like_the_live_drive():
    stored = {"smart_passed": True, "reallocated": 1, "power_on_hours": 70_000}
    live = score_health(_ok(reallocated=1, power_on_hours=70_000))
    assert score_signals(stored) == live


def test_score_signals_ignores_fields_dcsignals_no_longer_has():
    assert score_signals({"temp": 50, "retired_field": 7}).signal_flags["temp"] == "warn"
    assert score_signals(None).health_status is None


# ── the parts ───────────────────────────────────────────────────────────────

def test_the_default_scorer_is_active_and_publishes_its_thresholds_and_bands():
    assert active_scorer() is DEFAULT_SCORER
    assert health_thresholds() == {"signals": SIGNAL_THRESHOLDS, "health": HEALTH_BANDS}


class _OneFactor:
    name = "one"

    def evaluate(self, facts):
        return [Factor(key="x", kind="media", label="X", value="?", standalone=50, weight=1, signal="pending")]

    def signal_curves(self):
        return {"pending": lambda v: 100 if v < 7 else 10}


class _Halver:
    name = "halver"
    bands = {}

    def combine(self, factors):
        return Combined(score=max(1, round(min(f.standalone for f in factors) / 2)), factors=[])

    def status_for(self, score):
        return STATUSES[-1]

    def flag(self, standalone):
        return "crit" if standalone < 20 else "ok"


def test_a_scorer_takes_any_tests_and_combiner():
    scorer = Scorer(name="other", tests=(_OneFactor(),), combiner=_Halver())
    health = scorer.score(HealthFacts(signals=_ok()))
    assert (health.health_pct, health.health_status) == (25, "Critical")
    assert health.signal_flags == {"pending": "ok", "smart_passed": "ok"}
    assert scorer.signal_thresholds == {"pending": {"warn_gte": 7, "crit_gte": 7}}


# ── reallocations growing ────────────────────────────────────────────────────

_AT = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _days_ago(days):
    return _AT - timedelta(days=days)


def _growing(current, changes, at=_AT):
    """Score a drive whose reallocated count is `current` now, after `changes`
    ((days ago, value), oldest first)."""
    history = {"reallocated": [(_days_ago(d), float(v)) for d, v in changes]}
    return score_health(_ok(reallocated=current), at=at, history=history)


def test_growth_in_the_window_lowers_the_score_below_the_count_alone():
    health = _growing(8, [(40, 6), (2, 7)])
    growing = _factor(health, "reallocations_growing")
    assert growing["value"] == "+2 in 30 days (6 → 8)"
    assert growing["role"] == "start" and growing["kind"] == "media"
    assert _factor(health, "reallocated")["role"] == "adds"
    assert health.health_pct < score_health(_ok(reallocated=8)).health_pct
    assert health.health_status == "Degraded"


def test_a_count_that_has_not_moved_in_the_window_is_not_growing():
    health = _growing(8, [(40, 6), (31, 8)])
    assert "reallocations_growing" not in [f["key"] for f in health.factors]


def test_growth_counts_from_the_first_reading_when_the_drive_is_newer_than_the_window():
    assert _factor(_growing(3, [(5, 1)]), "reallocations_growing")["value"] == "+2 in 30 days (1 → 3)"


def test_every_rise_counts_even_across_a_counter_that_went_down():
    assert _factor(_growing(2, [(40, 5), (10, 9), (5, 0)]), "reallocations_growing")["value"].startswith("+6 ")


def test_changes_after_the_read_are_not_seen():
    # Scoring a past read: a rise after it hasn't happened yet.
    assert "reallocations_growing" not in [
        f["key"] for f in _growing(6, [(40, 6), (1, 9)], at=_days_ago(3)).factors]


def test_even_one_new_reallocation_counts_and_many_cost_a_lot():
    one = _factor(_growing(1, [(40, 0)]), "reallocations_growing")["standalone"]
    many = _factor(_growing(100, [(40, 0)]), "reallocations_growing")["standalone"]
    assert one == 60 and many == 35


def test_without_a_read_time_or_history_growth_is_not_judged():
    assert score_health(_ok(reallocated=8)).factors == score_health(_ok(reallocated=8), at=_AT).factors


def test_the_scorer_asks_for_the_reallocated_history_it_judges():
    assert DEFAULT_SCORER.history_needs == {
        s: timedelta(days=30) for s in ("reallocated", "uncorrected", "reported_uncorrect", "pending")}
    assert Scorer(name="other", tests=(_OneFactor(),), combiner=_Halver()).history_needs == {}


# ── uncorrected errors: settled vs recent ────────────────────────────────────

def _uncorrected(current, changes, **signals):
    history = {"uncorrected": [(_days_ago(d), float(v)) for d, v in changes]}
    return score_health(_ok(uncorrected=current, **signals), at=_AT, history=history)


def test_settled_uncorrected_errors_weigh_like_reallocations():
    health = _uncorrected(7, [(40, 7)])
    assert "uncorrected_growing" not in [f["key"] for f in health.factors]
    assert _factor(health, "uncorrected")["standalone"] == _factor(score_health(_ok(reallocated=7)), "reallocated")["standalone"]
    assert health.health_status == "Degraded" and health.signal_flags["uncorrected"] == "warn"


def test_a_recent_uncorrected_error_weighs_as_pending_does():
    health = _uncorrected(8, [(40, 7), (3, 8)])
    growing = health.factors[0]
    assert (growing["key"], growing["role"], growing["standalone"]) == ("uncorrected_growing", "start", 50)
    assert growing["signal"] == "uncorrected"


def test_a_signal_is_flagged_by_the_worst_factor_judging_it():
    # The count alone (17) would be warn; ten new ones this month are crit.
    assert _uncorrected(17, [(40, 17)]).signal_flags["uncorrected"] == "warn"
    assert _uncorrected(17, [(40, 7), (3, 17)]).signal_flags["uncorrected"] == "crit"


def test_a_drive_with_an_old_bad_patch_since_rewritten_is_degraded_not_failing():
    # sdi on 2026-12-03: 7 old read errors, 108 pending rewritten (2 remapped).
    history = {"uncorrected": [(_days_ago(40), 7.0)],
               "reallocated": [(_days_ago(40), 5.0), (_days_ago(2), 7.0)]}
    health = score_health(_ok(uncorrected=7, reallocated=7, pending=0, power_on_hours=54_052), at=_AT, history=history)
    assert health.health_status == "Degraded" and 40 <= health.health_pct <= 55


def test_power_on_hours_count_the_hours_a_counter_reset_took_away():
    reset = score_health(_ok(power_on_hours=7168, reset_hours=60141))
    poh = _factor(reset, "power_on_hours")
    assert poh["value"] == "≥67,309 h (counter reset; reads 7,168 h)"
    assert poh["standalone"] == _factor(score_health(_ok(power_on_hours=67309)), "power_on_hours")["standalone"]
    no_reset = SignalCurves().evaluate(HealthFacts(signals=_ok(power_on_hours=7168, reset_hours=0)))
    assert next(f for f in no_reset if f.key == "power_on_hours").value == "7,168 h"


# ── pending and reported uncorrectable: growing ──────────────────────────────

def test_pending_growth_counts_only_while_sectors_are_still_pending():
    history = {"pending": [(_days_ago(40), 0.0), (_days_ago(5), 108.0)]}
    still = score_health(_ok(pending=8), at=_AT, history=history)
    assert _factor(still, "pending_growing")["value"] == "+108 in 30 days (0 → 8)"
    rewritten = score_health(_ok(pending=0), at=_AT, history=history)
    assert rewritten.factors == []


def test_reported_uncorrectable_errors_score_as_uncorrected_ones_do():
    history = {"reported_uncorrect": [(_days_ago(40), 7.0)]}
    settled = score_health(_ok(reported_uncorrect=7), at=_AT, history=history)
    assert settled.health_pct == score_health(_ok(uncorrected=7)).health_pct
    grown = score_health(_ok(reported_uncorrect=8), at=_AT, history=history)
    assert _factor(grown, "reported_uncorrect_growing")["standalone"] == 50

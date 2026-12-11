"""Real smartctl reads of faulty and unusual drives, from other projects
(fixtures/smartctl_third_party_reads.json), parsed and scored end to end:
what DriveCheck's own healthy drives can't exercise."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from analysis.health import score_health
from analysis.smart_detail import build_smart_detail
from drives.collector.probes.telemetry import smartctl_telemetry
from drives.collector.probes.traits.smartctl_traits import _infer_drive_type
from drives.drive_models import DriveSnapshot

_READS = {k: v for k, v in json.loads(
    (Path(__file__).parent / "fixtures" / "smartctl_third_party_reads.json").read_text()).items() if k != "_source"}


@pytest.fixture
def parsed():
    """A read through the telemetry probe, by fixture name: (signals, extras)."""
    def parse(name):
        data = copy.deepcopy(_READS[name])
        context = SimpleNamespace(
            descriptor=SimpleNamespace(info_name=name),
            traits=SimpleNamespace(drive_type=_infer_drive_type(data), logical_block_size=None))
        snapshot = smartctl_telemetry._fill(DriveSnapshot(), context, data, full=True)
        return snapshot.telemetry.signals, snapshot.extras
    return parse


@pytest.mark.parametrize("name", _READS)
def test_every_read_parses_and_scores(parsed, name):
    signals, extras = parsed(name)
    assert signals.smart_passed is not None
    assert score_health(signals, extras).health_pct is not None
    build_smart_detail(_READS[name])


def test_failing_sata_drive(parsed):
    signals, extras = parsed("hitachi_sata_failing")
    assert (signals.reallocated, signals.pending, signals.smart_passed) == (1975, 8, False)
    reports = [(r["label"], r["drive_report"]) for r in extras["self_test_log"]]
    assert reports[:3] == [("Short offline", "ok"), ("Short offline", "ok"), ("Extended offline", "failed")]
    assert score_health(signals, extras).health_status == "Critical"


def test_scsi_drive_with_defects_and_uncorrected_errors_it_does_not_report_as_failing(parsed):
    signals, extras = parsed("seagate_scsi_failing")
    assert (signals.reallocated, signals.uncorrected, signals.smart_passed) == (260, 536, True)
    assert score_health(signals, extras).health_status == "Failing"


def test_nvme_temperature_is_not_converted_from_kelvin_again(parsed):
    signals, _ = parsed("samsung_970_evo_media_errors")
    assert (signals.temp, signals.uncorrected) == (35, 7)
    fields = {f["key"]: f for g in build_smart_detail(_READS["samsung_970_evo_media_errors"])["groups"] for f in g["fields"]}
    assert fields["temperature"]["value"] == 35


def test_nvme_critical_warning(parsed):
    signals, extras = parsed("samsung_nvme_critical_warning")
    assert signals.smart_passed is False
    assert score_health(signals, extras).health_status == "Critical"


def test_hours_packed_with_milliseconds_are_read_as_hours(parsed):
    signals, _ = parsed("seagate_packed_hours")
    assert signals.power_on_hours == 47060      # raw value 9,023,116,403,587,028


def test_packed_hours_without_smartctls_own_are_unknown_not_absurd():
    data = copy.deepcopy(_READS["seagate_packed_hours"])
    del data["power_on_time"]
    assert smartctl_telemetry._map_ata(data).power_on_hours is None


def test_sas_temperature_falls_back_to_the_environmental_reports(parsed):
    signals, extras = parsed("netapp_x377_sas")
    assert signals.temp == 25
    assert next(r["value"] for r in extras["smart_attributes"] if r["key"] == "temperature") == "25°C"


def test_smart_support_as_a_bare_bool_from_older_smartctl():
    build_smart_detail({"device": {"protocol": "ATA"}, "smart_support": True})


def test_reported_uncorrectable_errors_count_when_the_offline_count_is_zero(parsed):
    signals, extras = parsed("hp_reported_uncorrect")
    assert (signals.reported_uncorrect, signals.uncorrected) == (1, 0)
    assert score_health(signals, extras).health_status == "Degraded"


def test_short_passes_do_not_hide_the_failed_extended_test_before_them(parsed):
    signals, extras = parsed("hitachi_sata_failing")
    factor = next(f for f in score_health(signals, extras).factors if f["key"] == "self_test")
    assert factor["label"] == "Failed self-test not passed since"

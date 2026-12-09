from dataclasses import asdict

from analysis.health import score_health
from drives.ata_endurance import EnduranceUsed, endurance_used
from drives.collector.probes.telemetry.smartctl_attributes import parse_attributes
from drives.drive_models import DCSignals, DriveType


def _devstat(value, valid=True, page=7):
    return {"pages": [{"number": page, "name": "Solid State Device Statistics", "table": [
        {"offset": 8, "name": "Percentage Used Endurance Indicator", "size": 1, "value": value,
         "flags": {"valid": valid, "normalized": True}},
    ]}]}


def _attr(attr_id, name, value, raw=0):
    return {"id": attr_id, "name": name, "value": value, "worst": value, "thresh": 0,
            "raw": {"value": raw, "string": str(raw)}}


def _read(*attrs, devstat=None):
    data = {"ata_smart_attributes": {"table": list(attrs)}}
    if devstat is not None:
        data["ata_device_statistics"] = devstat
    return data


# Shaped on a real EDILOCA EN206: device statistics say 43% used, while its
# 177 Wear_Leveling_Count sits at 100 and 231 has no name in smartctl's database.
_EN206 = _read(_attr(177, "Wear_Leveling_Count", 100, raw=184432083),
               _attr(231, "Unknown_SSD_Attribute", 83, raw=17),
               devstat=_devstat(43))


def test_device_statistics_are_used_first():
    assert endurance_used(_EN206) == EnduranceUsed(43, "Device statistics: Percentage Used Endurance Indicator")


def test_device_statistics_win_over_attributes():
    data = _read(_attr(231, "SSD_Life_Left", 90), devstat=_devstat(43))
    assert endurance_used(data).percent == 43


def test_wear_leveling_count_is_not_read_as_life_remaining():
    data = _read(_attr(177, "Wear_Leveling_Count", 100))
    assert endurance_used(data) is None


def test_invalid_device_statistic_or_other_page_is_ignored():
    assert endurance_used(_read(devstat=_devstat(43, valid=False))) is None
    assert endurance_used(_read(devstat=_devstat(43, page=1))) is None


def test_past_100_from_device_statistics_is_kept():
    assert endurance_used(_read(devstat=_devstat(130))).percent == 130


def test_attribute_remaining_life_in_normalized_value():
    used = endurance_used(_read(_attr(202, "Percent_Lifetime_Remain", 96, raw=4)))
    assert used == EnduranceUsed(4, "ATA 202 Percent_Lifetime_Remain", 202)


def test_attribute_life_used_in_raw_value():
    assert endurance_used(_read(_attr(245, "Percent_Lifetime_Used", 100, raw=12))).percent == 12


def test_normalized_value_past_100_is_not_a_percentage():
    assert endurance_used(_read(_attr(231, "SSD_Life_Left", 200))) is None


def test_attributes_that_agree_give_the_more_worn():
    data = _read(_attr(202, "Percent_Lifetime_Remain", 90), _attr(233, "Media_Wearout_Indicator", 89))
    assert endurance_used(data) == EnduranceUsed(11, "ATA 233 Media_Wearout_Indicator", 233)


def test_attributes_that_disagree_give_nothing():
    data = _read(_attr(202, "Percent_Lifetime_Remain", 90), _attr(233, "Media_Wearout_Indicator", 70))
    assert endurance_used(data) is None


def test_hard_disk_has_none():
    assert endurance_used(_read(_attr(5, "Reallocated_Sector_Ct", 100))) is None
    assert endurance_used({}) is None


# ── through the attribute rows to the score ──────────────────────────────────

def _rows(data):
    return [asdict(r) for r in parse_attributes(data, DriveType.SSD)]


def test_ata_rows_carry_endurance_used_as_percentage_used():
    row = next(r for r in _rows(_EN206) if r["key"] == "percentage_used")
    assert row["value"] == "43%"
    assert row["metric"] == {"kind": "percentage_used", "measured": 43, "drive_threshold": None}


def test_worn_sata_ssd_is_scored_on_wear():
    health = score_health(DCSignals(smart_passed=True), {"smart_attributes": _rows(_read(devstat=_devstat(150)))})
    assert health.health_status == "Aging"
    assert next(f for f in health.factors if f["key"] == "percentage_used")["value"] == "150%"


def test_lightly_used_sata_ssd_stays_healthy():
    health = score_health(DCSignals(smart_passed=True), {"smart_attributes": _rows(_EN206)})
    assert (health.health_pct, health.health_status) == (100, "Healthy")

"""Drive type in the smartctl traits probe, against real smartctl -i output."""

import json
from pathlib import Path

import pytest

from drives.collector.probes.traits.smartctl_traits import _infer_drive_type
from drives.drive_models import DriveType

_FIXTURES = json.loads((Path(__file__).parents[2] / "analysis" / "fixtures" / "smartctl_info.json").read_text())


@pytest.mark.parametrize("drive, expected", [
    ("exos_x16", DriveType.HDD),                # sat+megaraid,3
    ("hp_mb3000gcvbt", DriveType.HDD),          # sat+megaraid,5
    ("netapp_x316_sas", DriveType.SAS),         # megaraid,0: the type doesn't say SAS
    ("hgst_hus726060_sas", DriveType.SAS),      # megaraid,7
])
def test_type_follows_the_protocol_behind_a_megaraid_controller(drive, expected):
    assert _infer_drive_type(_FIXTURES[drive]) == expected


def test_nothing_read_is_unknown():
    assert _infer_drive_type({}) == DriveType.UNKNOWN

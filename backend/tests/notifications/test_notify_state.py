import pytest

from database import db
from notifications import observe


@pytest.fixture(autouse=True)
def _init_db(isolated_data_dir):
    db.init()


def test_first_value_is_a_silent_baseline():
    seen = observe("health_band:g1", "Healthy")
    assert seen.first and not seen.changed
    assert seen.previous is None


def test_same_value_again_is_no_change():
    observe("pending:g1", 0)
    seen = observe("pending:g1", 0)
    assert not seen.first and not seen.changed
    assert seen.previous == 0


def test_a_new_value_is_a_change_once():
    observe("pending:g1", 0)
    assert observe("pending:g1", 8).changed
    seen = observe("pending:g1", 8)
    assert not seen.changed and seen.previous == 8


def test_state_survives_a_restart(isolated_data_dir):
    observe("health_band:g1", "Healthy")
    db.init()  # as a restart does: the stored value is the baseline, not a first sighting
    seen = observe("health_band:g1", "Aging")
    assert seen.changed and seen.previous == "Healthy"


def test_none_is_a_value_not_a_first_sighting():
    observe("temp_over:g1", None)
    seen = observe("temp_over:g1", None)
    assert not seen.first and not seen.changed


def test_keys_are_independent():
    observe("pending:g1", 0)
    assert observe("pending:g2", 5).first

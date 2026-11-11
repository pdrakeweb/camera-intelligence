"""Hint math. The port matched the v0.6.3 integration's presence_hints.py on
220k random state/time samples; these tests pin the key behaviours."""

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from camera_intel_agent.config import load_config
from camera_intel_agent.hints import compute_hints, watched_entities

ROOT = Path(__file__).resolve().parents[1]
TZ = ZoneInfo("America/New_York")


@pytest.fixture
def household(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "m")
    return load_config(ROOT / "examples" / "household.yaml")


ALL_HOME = {
    "person.peter": "home",
    "device_tracker.pixel_10_pro_2": "home",
    "person.kelly": "home",
    "device_tracker.kelly_s_pixel_8": "home",
    "person.abby": "home",
    "device_tracker.abby_s_pixel_8": "home",
    "person.julia": "not_home",
    "device_tracker.julia_s_pixel_8_pro": "not_home",
    "person.sarah": "home",
    "device_tracker.sarah_s_pixel_9": "home",
    "device_tracker.sportage_key_1": "home",
    "device_tracker.sportage_key_2": "home",
}


def test_night_everyone_home(household):
    now = datetime(2026, 10, 7, 23, 30, tzinfo=TZ)  # Wednesday night
    r = compute_hints(household, ALL_HOME, now)
    assert r.persons["peter"][0] == pytest.approx(0.98)  # clamped
    assert r.persons["julia"][0] == pytest.approx(0.02, abs=0.005)  # away base rate
    assert r.drivers_home == ["peter", "kelly", "abby", "sarah"]
    assert r.vehicles["sportage"][0] == pytest.approx(0.99)  # both keys home, clamped
    # commander: no key data; its only driver (julia) is away
    assert r.vehicles["commander"][0] < r.vehicles["sky"][0]


def test_keys_away_dominate_night_prior(household):
    states = dict(ALL_HOME)
    states["device_tracker.sportage_key_1"] = "not_home"
    states["device_tracker.sportage_key_2"] = "not_home"
    states["person.peter"] = states["device_tracker.pixel_10_pro_2"] = "not_home"
    states["person.abby"] = states["device_tracker.abby_s_pixel_8"] = "not_home"
    r = compute_hints(household, states, datetime(2026, 10, 7, 23, 30, tzinfo=TZ))
    assert r.vehicles["sportage"][0] < 0.1


def test_missing_entities_fall_back_to_priors(household):
    r = compute_hints(household, {}, datetime(2026, 10, 7, 12, 0, tzinfo=TZ))
    assert r.persons["peter"][0] == pytest.approx(0.75)
    assert r.persons["julia"][0] == pytest.approx(0.20)
    audit = r.persons["peter"][1]
    assert audit["time_bucket"] == "day"
    assert all(e.get("note") == "missing" for e in audit["evidence"])


def test_watched_entities(household):
    ids = watched_entities(household)
    assert "person.julia" in ids and "device_tracker.van_keys" in ids
    assert len(ids) == len(set(ids))

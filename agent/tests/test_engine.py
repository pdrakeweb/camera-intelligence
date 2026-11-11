from datetime import UTC, datetime, timedelta

import pytest

from camera_intel_agent.engine import Engine
from camera_intel_agent.hints import HintResult
from camera_intel_agent.llm import SceneObservation, SceneResult, Sighting

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


def obs(camera, minutes, matches=(), unknown=0, packages=0, service="none", reused=False):
    vehicles = [Sighting(match=m, confidence=0.9) for m in matches]
    vehicles += [Sighting(match="unknown", confidence=0.2) for _ in range(unknown)]
    return SceneObservation(
        camera,
        T0 + timedelta(minutes=minutes),
        SceneResult(vehicles=vehicles, packages=packages, delivery_service=service),
        reused=reused,
    )


def at(minutes):
    return T0 + timedelta(minutes=minutes)


@pytest.fixture
def engine(make_cfg):
    return Engine(make_cfg(), now=T0)


def test_vehicle_home_then_away_after_timeout(engine):
    engine.ingest(obs("drive", 0, ["car_a"]))
    assert engine.snapshot(at(0))["vehicles"]["car_a"]["status"] == "home"
    for m in range(1, 30):
        engine.ingest(obs("drive", m))
    engine.evaluate(at(29))
    assert engine.state.vehicles["car_a"].status == "home"  # 29 min < 30 min
    engine.ingest(obs("drive", 30))
    engine.evaluate(at(30))
    snap = engine.snapshot(at(30))["vehicles"]["car_a"]
    assert snap["status"] == "away"
    assert snap["last_seen"] == T0.isoformat()


def test_camera_outage_never_flips_to_away(engine):
    engine.ingest(obs("drive", 0, ["car_a"]))
    engine.ingest(obs("drive", 1))
    # no further successful scans for hours
    engine.evaluate(at(300))
    assert engine.state.vehicles["car_a"].status == "home"
    assert engine.healthy(at(300)) is False


def test_never_seen_vehicle_resolves_to_away(engine):
    assert engine.snapshot(T0)["vehicles"]["car_b"]["status"] is None
    for m in range(0, 31, 5):
        engine.ingest(obs("barn", m))
    engine.evaluate(at(31))
    assert engine.state.vehicles["car_b"].status == "away"


def test_all_vehicles_rollup(engine):
    assert engine.snapshot(T0)["all_vehicles"] is None
    engine.ingest(obs("drive", 0, ["car_a", "car_b"]))
    assert engine.snapshot(at(0))["all_vehicles"] == "home"
    engine.state.vehicles["car_b"].status = "away"
    assert engine.snapshot(at(0))["all_vehicles"] == "away"


def test_hint_scales_away_timeout(engine):
    hints = HintResult(vehicles={"car_a": (0.95, {}), "car_b": (0.05, {})})
    engine.set_hints(hints)
    assert engine.away_after("car_a") == 3600
    assert engine.away_after("car_b") == 900
    engine.ingest(obs("drive", 0, ["car_a", "car_b"]))
    for m in range(1, 46):
        engine.ingest(obs("drive", m))
    engine.evaluate(at(45))
    assert engine.state.vehicles["car_a"].status == "home"  # high hint: 60 min
    assert engine.state.vehicles["car_b"].status == "away"  # low hint: 15 min
    snap = engine.snapshot(at(45))["vehicles"]["car_a"]
    assert snap["presence_hint"] == 95 and snap["away_after_s"] == 3600


def test_driveway_and_unknown_vehicle(engine):
    engine.ingest(obs("drive", 0, ["car_a", "nana"], unknown=1))
    engine.ingest(obs("barn", 0, ["car_b"]))
    snap = engine.snapshot(at(0))
    assert snap["driveway"] == {"count": 2, "vehicles": ["Car A", "Nana"]}
    assert snap["unknown_vehicle"] == {"present": True, "count": 1, "cameras": ["drive"]}
    # data from a stale camera is ignored
    snap = engine.snapshot(at(11))
    assert snap["driveway"]["count"] == 0
    assert snap["unknown_vehicle"]["present"] is False


def test_guest_needs_streak_and_clears_after_misses(engine):
    engine.ingest(obs("drive", 0, unknown=1))
    engine.ingest(obs("drive", 1, unknown=1))
    assert engine.snapshot(at(1))["guest"]["present"] is False
    engine.ingest(obs("drive", 2, unknown=1))
    guest = engine.snapshot(at(2))["guest"]
    assert guest == {"present": True, "first_seen": T0.isoformat(), "camera": "drive", "streak": 3}
    assert engine.snapshot(at(2))["visitors"]["count"] == 1
    engine.ingest(obs("drive", 3))  # one miss: still present
    assert engine.snapshot(at(3))["guest"]["present"] is True
    engine.ingest(obs("drive", 4))
    assert engine.snapshot(at(4))["guest"]["present"] is False


def test_unknown_on_vehicle_only_camera_is_not_a_guest(engine):
    for m in range(5):
        engine.ingest(obs("barn", m, unknown=1))
    snap = engine.snapshot(at(4))
    assert snap["unknown_vehicle"]["present"] is True
    assert snap["guest"]["present"] is False


def test_visitors_window_and_combined_count(engine):
    engine.ingest(obs("drive", 0, ["nana"]))
    v = engine.snapshot(at(5))["visitors"]
    assert v["count"] == 1 and v["names"] == ["Nana"]
    assert v["details"][0]["vehicle"] == "silver sedan"
    assert engine.snapshot(at(31))["visitors"]["count"] == 0


def test_packages_and_delivery(engine):
    engine.ingest(obs("porch", 0))
    p = engine.snapshot(at(0))["package"]
    assert p["delivered"] is False and p["last_delivery"] is None
    engine.ingest(obs("porch", 5, packages=2))
    p = engine.snapshot(at(5))["package"]
    assert p["delivered"] is True and p["count"] == 2 and p["zones"] == {"porch": 2}
    assert p["last_delivery"] == at(5).isoformat()
    engine.ingest(obs("porch", 6, packages=3))  # still >0: not a new delivery
    assert engine.snapshot(at(6))["package"]["last_delivery"] == at(5).isoformat()
    engine.ingest(obs("porch", 60))
    assert engine.snapshot(at(60))["package"]["delivered"] is False


def test_delivery_truck_counts_as_delivery_within_window(engine):
    engine.ingest(obs("drive", 0, service="ups"))
    p = engine.snapshot(at(1))["package"]
    assert p["delivered"] is True and p["truck_service"] == "ups"
    assert p["last_delivery"] == T0.isoformat()
    engine.ingest(obs("drive", 5, service="ups"))  # same visit
    assert engine.snapshot(at(5))["package"]["last_delivery"] == T0.isoformat()
    p = engine.snapshot(at(25))["package"]
    assert p["delivered"] is False and p["truck_service"] == "none"


def test_errors_and_health(engine):
    assert engine.healthy(T0) is False
    engine.record_error("drive", T0, "llm: timeout")
    assert engine.state.cameras["drive"].consecutive_errors == 1
    engine.ingest(obs("drive", 1))
    assert engine.state.cameras["drive"].consecutive_errors == 0
    snap = engine.snapshot(at(1))["agent"]
    assert snap["healthy"] is True and snap["cameras"]["drive"]["ok"] is True
    assert snap["cameras"]["drive"]["last_error_msg"] == "llm: timeout"


def test_reused_observation_counts_as_scan_not_llm_call(engine):
    engine.ingest(obs("drive", 0, ["car_a"]))
    engine.ingest(obs("drive", 1, ["car_a"], reused=True))
    cam = engine.state.cameras["drive"]
    assert (cam.llm_calls, cam.reused) == (1, 1)
    assert engine.state.vehicles["car_a"].last_seen == at(1)


def test_persistence_roundtrip_and_config_pruning(make_cfg, tmp_path):
    cfg = make_cfg()
    e = Engine(cfg, now=T0)
    e.ingest(obs("drive", 0, ["car_a"], unknown=1))
    e.save(cfg.state_file)
    assert not e.dirty
    smaller = make_cfg(vehicles=[{"id": "car_a"}])
    e2 = Engine.load(smaller, cfg.state_file)
    assert e2.state.vehicles["car_a"].status == "home"
    assert "car_b" not in e2.state.vehicles
    assert e2.state.cameras["drive"].guest_streak == 1


def test_corrupt_state_file_starts_fresh(make_cfg):
    cfg = make_cfg()
    cfg.state_file.write_text("{not json")
    e = Engine.load(cfg, cfg.state_file, now=T0)
    assert e.state.started == T0

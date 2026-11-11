"""Discovery payloads, with every template rendered by Jinja2 the way HA does."""

import json
from datetime import UTC, datetime, timedelta

import jinja2
import pytest

from camera_intel_agent.engine import Engine
from camera_intel_agent.hints import compute_hints
from camera_intel_agent.llm import SceneObservation, SceneResult, Sighting
from camera_intel_agent.mqtt import NODE_ID, Topics, build_entities

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
ENV = jinja2.Environment()


def render(template: str, snapshot: dict) -> str:
    # HA parses the payload as JSON and exposes it as value_json.
    value_json = json.loads(json.dumps(snapshot))
    return ENV.from_string(template).render(value_json=value_json).strip()


def by_id(entities):
    return {e.object_id: e for e in entities}


@pytest.fixture
def cfg(make_cfg):
    return make_cfg(
        hints={
            "enabled": True,
            "persons": [{"id": "pat", "person": "person.pat", "phone": "device_tracker.pat"}],
        },
        vehicles=[
            {
                "id": "car_a",
                "name": "Car A",
                "keys": ["device_tracker.key_a"],
                "drivers": [{"person": "pat"}],
            },
            {"id": "car_b", "name": "Car B"},
        ],
    )


def busy_snapshot(cfg):
    e = Engine(cfg, now=T0)
    e.ingest(
        SceneObservation(
            "drive",
            T0,
            SceneResult(
                vehicles=[
                    Sighting(match="car_a", confidence=0.9),
                    Sighting(match="unknown", confidence=0.1),
                ],
                delivery_service="fedex",
            ),
        )
    )
    e.ingest(SceneObservation("porch", T0, SceneResult(packages=2)))
    e.set_hints(compute_hints(cfg, {"person.pat": "home", "device_tracker.key_a": "home"}, T0))
    return e.snapshot(T0 + timedelta(minutes=1))


def test_entity_set_and_ids(cfg):
    ents = by_id(build_entities(cfg))
    assert set(ents) == {
        "vehicle_car_a",
        "vehicle_car_b",
        "all_vehicles",
        "driveway_vehicles",
        "unknown_vehicle",
        "guest",
        "visitors",
        "package",
        "package_porch",
        "last_delivery",
        "vision",
        "last_scan",
        "car_a_presence_hints",
        "car_b_presence_hints",
        "pat_presence_hints",
        "drivers_home",
    }
    for e in ents.values():
        c = e.config
        assert c["unique_id"] == f"{NODE_ID}_{e.object_id}"
        assert c["device"]["identifiers"] == [NODE_ID]
        assert e.topic("homeassistant") == (
            f"homeassistant/{e.component}/{NODE_ID}/{e.object_id}/config"
        )
        assert json.dumps(c)  # serialisable


def test_availability_split(cfg):
    t = Topics.from_config(cfg)
    ents = by_id(build_entities(cfg))
    both = [{"topic": t.status}, {"topic": t.health}]
    assert ents["vehicle_car_a"].config["availability"] == both
    assert ents["package_porch"].config["availability"] == both
    for oid in ("vision", "last_scan", "car_a_presence_hints", "drivers_home"):
        assert ents[oid].config["availability"] == [{"topic": t.status}]
    assert all(e.config["availability_mode"] == "all" for e in ents.values())


def test_templates_render_busy_snapshot(cfg):
    snap = busy_snapshot(cfg)
    ents = by_id(build_entities(cfg))
    expect = {
        "vehicle_car_a": "home",
        "vehicle_car_b": "None",  # never seen -> unknown in HA
        "all_vehicles": "None",
        "driveway_vehicles": "1",
        "unknown_vehicle": "ON",
        "guest": "OFF",
        "visitors": "0",
        "package": "ON",
        "package_porch": "ON",
        "last_delivery": T0.isoformat(timespec="seconds"),
        "vision": "ON",
        "last_scan": T0.isoformat(timespec="seconds"),
        "drivers_home": "1",
    }
    for oid, value in expect.items():
        assert render(ents[oid].config["value_template"], snap) == value, oid
    assert 0 < int(render(ents["car_a_presence_hints"].config["value_template"], snap)) <= 100
    for e in ents.values():
        tpl = e.config.get("json_attributes_template")
        if tpl:
            assert isinstance(json.loads(render(tpl, snap)), dict), e.object_id
    attrs = json.loads(render(ents["vehicle_car_a"].config["json_attributes_template"], snap))
    assert attrs["last_camera"] == "drive" and attrs["confidence"] == 0.9
    pkg = json.loads(render(ents["package"].config["json_attributes_template"], snap))
    assert pkg["truck_service"] == "fedex" and pkg["zones"] == {"porch": 2}


def test_templates_before_first_hint_poll(cfg):
    snap = Engine(cfg, now=T0).snapshot(T0)
    assert "hints" not in snap
    ents = by_id(build_entities(cfg))
    assert render(ents["car_a_presence_hints"].config["value_template"], snap) == "None"
    assert render(ents["drivers_home"].config["json_attributes_template"], snap) == "{}"
    assert render(ents["last_scan"].config["value_template"], snap) == "None"
    assert render(ents["vision"].config["value_template"], snap) == "OFF"


def test_optional_entities_absent(make_cfg):
    cfg = make_cfg(cameras=[{"entity_id": "camera.a"}], vehicles=[], visitors=[])
    ids = set(by_id(build_entities(cfg)))
    assert "all_vehicles" not in ids and "package" not in ids and "drivers_home" not in ids

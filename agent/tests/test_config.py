from pathlib import Path

import pytest
from pydantic import ValidationError

from camera_intel_agent.config import AgentConfig, check_references, load_config

ROOT = Path(__file__).resolve().parents[1]


def test_example_configs_validate(monkeypatch):
    monkeypatch.setenv("HA_TOKEN", "t")
    monkeypatch.setenv("LLM_BASE_URL", "http://x/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("MQTT_PASSWORD", "p")
    example = load_config(ROOT / "camera-intelligence.example.yaml")
    assert example.package_zones == ["porch"]
    assert example.llm.api_key is None  # ${LLM_API_KEY:-} -> "" -> None
    household = load_config(ROOT / "examples" / "household.yaml")
    assert household.hints.enabled
    assert {v.id for v in household.vehicles} == {
        "sportage",
        "sorento",
        "entourage",
        "sky",
        "qx80",
        "commander",
    }
    assert household.package_zones == ["driveway", "porch"]
    assert household.homeassistant.url is None
    # references resolve relative to the config file
    assert household.vehicles[0].references[0].is_absolute()


def test_env_interpolation(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_X", "qwen-vl")
    path = tmp_path / "c.yaml"
    path.write_text(
        "llm: {base_url: 'http://${HOST:-llm}:4000/v1', model: '${MODEL_X}'}\n"
        "cameras: [{entity_id: camera.a}]\n"
    )
    cfg = load_config(path)
    assert cfg.llm.base_url == "http://llm:4000/v1"
    assert cfg.llm.model == "qwen-vl"


def test_missing_env_var_is_an_error(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("llm: {base_url: '${NOPE_NOT_SET}', model: m}\ncameras: []\n")
    with pytest.raises(ValueError, match="NOPE_NOT_SET"):
        load_config(path)


def test_camera_id_and_name_derived():
    cfg = AgentConfig.model_validate(
        {
            "llm": {"base_url": "x", "model": "m"},
            "cameras": [{"entity_id": "camera.barn_fluent_2"}],
        }
    )
    assert cfg.cameras[0].id == "barn_fluent_2"
    assert cfg.cameras[0].name == "Barn Fluent 2"


@pytest.mark.parametrize(
    "bad, message",
    [
        ({"cameras": [{"entity_id": "camera.a", "snapshot_url": "http://x"}]}, "exactly one"),
        ({"cameras": [{"snapshot_url": "http://x"}]}, "explicit id"),
        ({"cameras": [{"entity_id": "camera.a", "roles": ["packages"]}]}, "package_zone"),
        ({"cameras": [{"entity_id": "camera.a"}, {"entity_id": "camera.a"}]}, "duplicate camera"),
        ({"vehicles": [{"id": "unknown"}]}, "reserved"),
        ({"vehicles": [{"id": "a"}], "visitors": [{"id": "a"}]}, "duplicate vehicle"),
        ({"vehicles": [{"id": "Bad-Id"}]}, "pattern"),
        (
            {"hints": {"enabled": True}, "vehicles": [{"id": "a", "drivers": [{"person": "p"}]}]},
            "not in hints.persons",
        ),
        ({"cameras": []}, "at least one camera"),
        ({"surprise": 1}, "Extra inputs"),
    ],
)
def test_validation_errors(bad, message):
    data = {"llm": {"base_url": "x", "model": "m"}, "cameras": [{"entity_id": "camera.a"}]}
    data.update(bad)
    with pytest.raises(ValidationError, match=message):
        AgentConfig.model_validate(data)


def test_check_references(make_cfg, tmp_path):
    cfg = make_cfg(
        vehicles=[
            {"id": "a", "references": [str(tmp_path / "missing.jpg")]},
            {"id": "b"},
        ]
    )
    problems = check_references(cfg)
    assert any("missing.jpg" in p for p in problems)
    assert any(p.startswith("b:") for p in problems)

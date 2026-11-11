from datetime import UTC, datetime

import openai
import pytest
from conftest import FakeLLM, jpeg, scene

from camera_intel_agent.llm import (
    UNKNOWN,
    VisionClient,
    extract_json,
    parse_result,
    scene_schema,
)

NOW = datetime(2026, 11, 1, tzinfo=UTC)
SNAP = jpeg((10, 200, 10))


def client(cfg, fake: FakeLLM) -> VisionClient:
    return VisionClient(cfg, http_client=fake.client())


def images(body: dict) -> int:
    return sum(1 for p in body["messages"][1]["content"] if p["type"] == "image_url")


async def test_json_schema_happy_path(make_cfg):
    fake = FakeLLM(lambda body: (200, scene([("car_a", 0.92)], packages=1)))
    vc = client(make_cfg(), fake)
    o = await vc.analyze(make_cfg().camera("drive"), SNAP, NOW)
    assert [s.match for s in o.result.vehicles] == ["car_a"]
    assert o.result.packages == 1 and o.mode == "json_schema"
    body = fake.requests[0]
    rf = body["response_format"]
    assert rf["type"] == "json_schema" and rf["json_schema"]["strict"] is True
    enum = rf["json_schema"]["schema"]["properties"]["vehicles"]["items"]["properties"]["match"][
        "enum"
    ]
    assert enum == ["car_a", "car_b", "nana", UNKNOWN]
    assert body["model"] == "vision" and body["max_tokens"] == 1024
    assert body["temperature"] == 0.0
    assert images(body) == 2  # contact sheet + snapshot


async def test_falls_back_when_response_format_rejected(make_cfg):
    def handler(body):
        rf = body.get("response_format")
        if rf and rf["type"] == "json_schema":
            return 400, "response_format json_schema not supported"
        if rf and rf["type"] == "json_object":
            return 400, "nope"
        return 200, "Sure! ```json\n" + scene([("car_b", 0.8)]) + "\n```"

    fake = FakeLLM(handler)
    cfg = make_cfg()
    vc = client(cfg, fake)
    o = await vc.analyze(cfg.camera("drive"), SNAP, NOW)
    assert o.result.vehicles[0].match == "car_b"
    assert vc.mode == "prompt" and o.mode == "prompt"
    assert len(fake.requests) == 3
    assert "Answer with JSON" in fake.requests[-1]["messages"][1]["content"][-1]["text"]
    # the working mode is remembered
    await vc.analyze(cfg.camera("drive"), SNAP, NOW)
    assert len(fake.requests) == 4


async def test_pinned_mode_does_not_fall_back(make_cfg):
    cfg = make_cfg(
        llm={
            "base_url": "http://llm.test/v1",
            "model": "vision",
            "structured_output": "json_schema",
            "max_retries": 0,
        }
    )
    fake = FakeLLM(lambda body: (400, "unsupported"))
    with pytest.raises(openai.BadRequestError):
        await client(cfg, fake).analyze(cfg.camera("drive"), SNAP, NOW)


async def test_invalid_reply_is_retried_with_feedback(make_cfg):
    replies = iter(["I see a red car.", scene([("car_a", 0.9)])])
    fake = FakeLLM(lambda body: (200, next(replies)))
    cfg = make_cfg()
    o = await client(cfg, fake).analyze(cfg.camera("drive"), SNAP, NOW)
    assert o.result.vehicles[0].match == "car_a"
    retry = fake.requests[1]["messages"]
    assert retry[-2] == {"role": "assistant", "content": "I see a red car."}
    assert "invalid" in retry[-1]["content"]


async def test_reasoning_model_think_tags(make_cfg):
    fake = FakeLLM(lambda body: (200, "<think>hmm {not json}</think>\n" + scene(packages=2)))
    cfg = make_cfg()
    o = await client(cfg, fake).analyze(cfg.camera("porch"), SNAP, NOW)
    assert o.result.packages == 2


async def test_gallery_modes(make_cfg):
    base = {"base_url": "http://llm.test/v1", "model": "vision", "max_retries": 0}
    for mode, expected in (("multi_image", 4), ("contact_sheet", 2), ("text", 1)):
        cfg = make_cfg(llm={**base, "gallery_mode": mode})
        fake = FakeLLM(lambda body: (200, scene()))
        await client(cfg, fake).analyze(cfg.camera("drive"), SNAP, NOW)
        assert images(fake.requests[0]) == expected, mode
        text = fake.requests[0]["messages"][1]["content"][0]["text"]
        assert 'id "nana" (visitor, Nana): Nana drives silver sedan.' in text


async def test_packages_only_camera_gets_no_gallery(make_cfg):
    fake = FakeLLM(lambda body: (200, scene()))
    cfg = make_cfg()
    await client(cfg, fake).analyze(cfg.camera("porch"), SNAP, NOW)
    body = fake.requests[0]
    assert images(body) == 1
    enum = body["response_format"]["json_schema"]["schema"]["properties"]["vehicles"]["items"][
        "properties"
    ]["match"]["enum"]
    assert enum == [UNKNOWN]


async def test_reasoning_model_parameters(make_cfg):
    cfg = make_cfg(
        llm={
            "base_url": "http://llm.test/v1",
            "model": "o-vision",
            "temperature": None,
            "token_param": "max_completion_tokens",
            "extra_body": {"reasoning_effort": "low"},
            "max_retries": 0,
        }
    )
    fake = FakeLLM(lambda body: (200, scene()))
    await client(cfg, fake).analyze(cfg.camera("porch"), SNAP, NOW)
    body = fake.requests[0]
    assert "temperature" not in body and "max_tokens" not in body
    assert body["max_completion_tokens"] == 1024 and body["reasoning_effort"] == "low"


def test_parse_result_enforces_no_guess_policy():
    text = scene([("car_a", 0.95), ("car_a", 0.7), ("car_z", 0.99), ("car_b", 0.3)])
    r = parse_result(text, ["car_a", "car_b"], min_confidence=0.6)
    assert [s.match for s in r.vehicles] == ["car_a", UNKNOWN, UNKNOWN, UNKNOWN]


def test_parse_result_keeps_best_duplicate():
    r = parse_result(scene([("car_a", 0.7), ("car_a", 0.95)]), ["car_a"], 0.6)
    assert [s.match for s in r.vehicles] == [UNKNOWN, "car_a"]


def test_parse_result_coerces_types():
    r = parse_result(
        '{"vehicles": [{"match": "CAR_A", "confidence": "1.7"}], '
        '"delivery_service": "FedEx Ground", "packages": "2", "people": null}',
        ["car_a"],
        0.6,
    )
    assert r.vehicles[0].match == "car_a" and r.vehicles[0].confidence == 1.0
    assert r.delivery_service == "other" and r.packages == 2 and r.people == 0


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1}',
        'prefix {"a": 1} suffix',
        '```json\n{"a": 1}\n```',
        '<think>{"x": 2}</think>{"a": 1}',
        'bad {oops} then {"a": 1}',
        '{"a": 1, "s": "brace } in string"}',
    ],
)
def test_extract_json_variants(text):
    assert extract_json(text)["a"] == 1


def test_extract_json_failure():
    with pytest.raises(ValueError):
        extract_json("no json here")


def test_schema_is_strict_compatible():
    schema = scene_schema(["a"])
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    item = schema["properties"]["vehicles"]["items"]
    assert set(item["required"]) == set(item["properties"])


async def test_missing_reference_images_degrade_to_description(make_cfg, tmp_path):
    base = {"base_url": "http://llm.test/v1", "model": "vision", "max_retries": 0}
    vehicles = [
        {"id": "car_a", "description": "red hatchback", "references": [str(tmp_path / "gone.jpg")]}
    ]
    for mode in ("multi_image", "contact_sheet"):
        cfg = make_cfg(llm={**base, "gallery_mode": mode}, vehicles=vehicles, visitors=[])
        fake = FakeLLM(lambda body: (200, scene()))
        await client(cfg, fake).analyze(cfg.camera("drive"), SNAP, NOW)
        assert images(fake.requests[0]) == 1, mode  # snapshot only
        assert "red hatchback" in fake.requests[0]["messages"][1]["content"][0]["text"]

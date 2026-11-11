from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from PIL import Image

from camera_intel_agent.config import AgentConfig


def jpeg(color=(120, 120, 120), size=(640, 360)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def gallery(tmp_path: Path) -> Path:
    d = tmp_path / "gallery"
    d.mkdir()
    for name, color in (
        ("car-a.jpg", (200, 0, 0)),
        ("car-b.jpg", (0, 0, 200)),
        ("guest.jpg", (190, 190, 190)),
    ):
        (d / name).write_bytes(jpeg(color))
    return d


@pytest.fixture
def make_cfg(tmp_path: Path, gallery: Path) -> Callable[..., AgentConfig]:
    def factory(**overrides) -> AgentConfig:
        base = {
            "homeassistant": {"url": "http://ha.test", "token": "ha-secret"},
            "llm": {
                "base_url": "http://llm.test/v1",
                "model": "vision",
                "api_key": "k",
                "max_retries": 0,
            },
            "mqtt": {"host": "localhost"},
            "cameras": [
                {"entity_id": "camera.drive", "roles": ["vehicles", "guests"], "driveway": True},
                {"entity_id": "camera.barn", "roles": ["vehicles"]},
                {"entity_id": "camera.porch", "roles": ["packages"], "package_zone": "porch"},
            ],
            "vehicles": [
                {
                    "id": "car_a",
                    "name": "Car A",
                    "description": "red hatchback",
                    "references": [str(gallery / "car-a.jpg")],
                },
                {
                    "id": "car_b",
                    "name": "Car B",
                    "description": "blue SUV",
                    "references": [str(gallery / "car-b.jpg")],
                },
            ],
            "visitors": [
                {
                    "id": "nana",
                    "name": "Nana",
                    "vehicle": "silver sedan",
                    "references": [str(gallery / "guest.jpg")],
                }
            ],
            "state_file": str(tmp_path / "state.json"),
        }
        for key, value in overrides.items():
            base[key] = value
        return AgentConfig.model_validate(base)

    return factory


def chat_reply(content: str) -> dict:
    return {
        "id": "x",
        "object": "chat.completion",
        "created": 0,
        "model": "vision",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


class FakeLLM:
    """httpx transport impersonating an OpenAI-compatible server.

    ``handler(body) -> (status, content_or_error)`` decides each reply; every
    request body is recorded in ``requests``.
    """

    def __init__(self, handler: Callable[[dict], tuple[int, str]]):
        self.handler = handler
        self.requests: list[dict] = []

    def transport(self) -> httpx.MockTransport:
        def respond(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.requests.append(body)
            status, content = self.handler(body)
            if status != 200:
                return httpx.Response(status, json={"error": {"message": content}})
            return httpx.Response(200, json=chat_reply(content))

        return httpx.MockTransport(respond)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport())


def scene(vehicles=(), service="none", packages=0, people=0) -> str:
    return json.dumps(
        {
            "vehicles": [{"match": m, "confidence": c, "description": ""} for m, c in vehicles],
            "delivery_service": service,
            "packages": packages,
            "people": people,
            "notes": "",
        }
    )

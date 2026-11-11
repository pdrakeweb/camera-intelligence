"""End to end: real Mosquitto broker, the real CLI as a subprocess, and one
local HTTP server impersonating both Home Assistant and the LLM endpoint.

Skipped when the ``mosquitto`` binary is not installed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import aiomqtt
import pytest
from conftest import chat_reply, jpeg, scene

from camera_intel_agent.mqtt import Publisher

MOSQUITTO = shutil.which("mosquitto") or (
    "/usr/sbin/mosquitto" if Path("/usr/sbin/mosquitto").exists() else None
)
pytestmark = pytest.mark.skipif(MOSQUITTO is None, reason="mosquitto not installed")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def broker(tmp_path):
    port = free_port()
    conf = tmp_path / "mosquitto.conf"
    conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n")
    proc = subprocess.Popen(
        [MOSQUITTO, "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    for _ in range(50):
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.1):
            break
        threading.Event().wait(0.05)
    yield port
    proc.terminate()
    proc.wait(5)


@pytest.fixture
def fake_backend():
    """HA camera proxy + /api/config + /api/states + chat completions."""
    calls = {"llm": 0, "auth": set()}
    frame = jpeg((90, 90, 90))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body: bytes, ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            calls["auth"].add(self.headers.get("Authorization"))
            if self.path.startswith("/api/camera_proxy/"):
                self._send(200, frame, "image/jpeg")
            elif self.path == "/api/config":
                self._send(200, b'{"time_zone": "America/New_York"}')
            else:
                self._send(404, b"{}")

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            json.loads(self.rfile.read(length))
            calls["llm"] += 1
            reply = scene([("car_a", 0.93)], packages=1)
            self._send(200, json.dumps(chat_reply(reply)).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", calls
    server.shutdown()


async def collect(port: int, topics: list[str], until, timeout: float = 20.0) -> dict:
    """Subscribe and gather the latest payload per topic until ``until(msgs)``."""
    msgs: dict[str, bytes] = {}
    async with aiomqtt.Client("127.0.0.1", port) as client:
        for t in topics:
            await client.subscribe(t)
        async with asyncio.timeout(timeout):
            async for m in client.messages:
                msgs[str(m.topic)] = m.payload
                if until(msgs):
                    return msgs
    return msgs


async def test_publisher_lifecycle(make_cfg, broker):
    cfg = make_cfg(mqtt={"host": "127.0.0.1", "port": broker, "client_id": "pub-test"})
    stale = "homeassistant/sensor/camera_intelligence_agent/vehicle_gone/config"
    async with aiomqtt.Client("127.0.0.1", broker) as c:  # left over from an old config
        await c.publish(stale, "{}", retain=True)
    saved: list[list[str]] = []
    pub = Publisher(cfg, [stale], saved.append)
    pub.update({"hello": 1}, healthy=True)
    stop = asyncio.Event()
    task = asyncio.create_task(pub.run(stop))
    await asyncio.wait_for(pub.connected.wait(), 10)

    msgs = await collect(
        broker,
        ["homeassistant/#", "camera_intelligence/#"],
        lambda m: "camera_intelligence/state" in m and len(m) > 10,
    )
    assert msgs["camera_intelligence/status"] == b"online"
    assert msgs["camera_intelligence/health"] == b"online"
    assert json.loads(msgs["camera_intelligence/state"]) == {"hello": 1}
    assert stale not in msgs  # cleared retained config
    assert saved and stale not in saved[-1] and len(saved[-1]) == len(pub.entities)

    pub.update({"hello": 2}, healthy=False)
    msgs = await collect(
        broker,
        ["camera_intelligence/#"],
        lambda m: json.loads(m.get("camera_intelligence/state", b"{}")) == {"hello": 2},
    )
    assert msgs["camera_intelligence/health"] == b"offline"

    stop.set()
    await asyncio.wait_for(task, 10)
    msgs = await collect(broker, ["camera_intelligence/status"], lambda m: bool(m))
    assert msgs["camera_intelligence/status"] == b"offline"


async def test_agent_process_end_to_end(tmp_path, gallery, broker, fake_backend):
    base, calls = fake_backend
    config = tmp_path / "agent.yaml"
    config.write_text(f"""
homeassistant: {{url: "{base}", token: "${{HA_TOKEN}}"}}
llm: {{base_url: "{base}/v1", model: vision, max_retries: 0}}
mqtt: {{host: 127.0.0.1, port: {broker}, client_id: e2e-agent, keepalive: 5}}
cameras:
  - {{entity_id: camera.drive, interval: 5, roles: [vehicles], driveway: true}}
  - {{entity_id: camera.porch, interval: 5, roles: [packages], package_zone: porch}}
vehicles:
  - {{id: car_a, name: Car A, references: [{gallery / "car-a.jpg"}]}}
state_file: {tmp_path / "state.json"}
""")
    env = {**os.environ, "HA_TOKEN": "secret-token", "PYTHONUNBUFFERED": "1"}
    cmd = [sys.executable, "-m", "camera_intel_agent", "-c", str(config), "run"]

    def ready(m):
        state = json.loads(m.get("camera_intelligence/state", b"{}"))
        return (
            m.get("camera_intelligence/status") == b"online"
            and state.get("vehicles", {}).get("car_a", {}).get("status") == "home"
            and state.get("package", {}).get("count") == 1
        )

    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        msgs = await collect(broker, ["camera_intelligence/#", "homeassistant/#"], ready, 30)
        assert ready(msgs), msgs.keys()
        state = json.loads(msgs["camera_intelligence/state"])
        assert state["driveway"]["vehicles"] == ["Car A"]
        assert state["agent"]["healthy"] is True
        cfg_topic = "homeassistant/sensor/camera_intelligence_agent/vehicle_car_a/config"
        assert json.loads(msgs[cfg_topic])["name"] == "Car A"
        assert calls["llm"] >= 2
        assert "Bearer secret-token" in calls["auth"]

        # Graceful stop: state saved, "offline" published by the agent itself.
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(15) == 0, proc.stdout.read().decode()
        saved = json.loads((tmp_path / "state.json").read_text())
        assert saved["vehicles"]["car_a"]["status"] == "home"
        msgs = await collect(broker, ["camera_intelligence/status"], lambda m: bool(m))
        assert msgs["camera_intelligence/status"] == b"offline"

        # Restart from saved state, then crash: the broker publishes the will.
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        msgs = await collect(broker, ["camera_intelligence/#"], ready, 30)
        assert ready(msgs)
        proc.send_signal(signal.SIGKILL)
        proc.wait(5)
        msgs = await collect(
            broker,
            ["camera_intelligence/status"],
            lambda m: m.get("camera_intelligence/status") == b"offline",
            20,
        )
        assert msgs["camera_intelligence/status"] == b"offline"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(5)

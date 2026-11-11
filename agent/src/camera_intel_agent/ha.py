"""Home Assistant REST access and Supervisor auto-configuration."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

import httpx

from .config import AgentConfig, CameraConfig

_LOGGER = logging.getLogger(__name__)

SUPERVISOR_URL = "http://supervisor"
ADDON_OPTIONS = Path("/data/options.json")


class SnapshotError(RuntimeError):
    pass


class HomeAssistant:
    """Minimal async client: camera snapshots, entity states, HA config."""

    def __init__(self, cfg: AgentConfig, transport: httpx.AsyncBaseTransport | None = None):
        ha = cfg.homeassistant
        headers = {}
        if ha.token:
            headers["Authorization"] = f"Bearer {ha.token.get_secret_value()}"
        self._base = (ha.url or "").rstrip("/")
        self._client = httpx.AsyncClient(
            headers=headers, timeout=ha.timeout, verify=ha.verify_ssl, transport=transport
        )
        # Direct camera URLs must never receive the Home Assistant token.
        self._plain = httpx.AsyncClient(timeout=ha.timeout, transport=transport)
        self._cfg = cfg

    @property
    def configured(self) -> bool:
        return bool(self._base)

    async def snapshot(self, camera: CameraConfig) -> bytes:
        """Fetch a still image for a camera (HA camera proxy or direct URL)."""
        if camera.entity_id:
            if not self.configured:
                raise SnapshotError("homeassistant.url is not configured")
            url = f"{self._base}/api/camera_proxy/{camera.entity_id}"
            resp = await self._client.get(url)
        else:
            resp = await self._plain.get(camera.snapshot_url, headers=camera.snapshot_headers)
        if resp.status_code != 200:
            raise SnapshotError(f"{camera.id}: HTTP {resp.status_code} fetching snapshot")
        ctype = resp.headers.get("content-type", "")
        if not ctype.startswith("image/"):
            raise SnapshotError(f"{camera.id}: unexpected content-type {ctype!r}")
        return resp.content

    async def states(self, entity_ids: list[str]) -> dict[str, str | None]:
        """Current state of each entity (None when missing)."""

        async def one(eid: str) -> tuple[str, str | None]:
            try:
                resp = await self._client.get(f"{self._base}/api/states/{eid}")
            except httpx.HTTPError as err:
                _LOGGER.debug("state %s: %s", eid, err)
                return eid, None
            if resp.status_code != 200:
                return eid, None
            return eid, resp.json().get("state")

        return dict(await asyncio.gather(*(one(e) for e in entity_ids)))

    async def time_zone(self) -> str | None:
        try:
            resp = await self._client.get(f"{self._base}/api/config")
            if resp.status_code == 200:
                return resp.json().get("time_zone")
        except httpx.HTTPError as err:
            _LOGGER.warning("could not read HA time zone: %s", err)
        return None

    async def close(self) -> None:
        await self._client.aclose()
        await self._plain.aclose()


def addon_options() -> dict:
    """Options the user set in the add-on UI (empty outside the add-on)."""
    try:
        return json.loads(ADDON_OPTIONS.read_text())
    except (OSError, ValueError):
        return {}


async def apply_supervisor_defaults(
    cfg: AgentConfig, transport: httpx.AsyncBaseTransport | None = None
) -> None:
    """Inside the HA add-on, fill in HA and MQTT connection details.

    Uses SUPERVISOR_TOKEN: Core API via the Supervisor proxy, and the broker
    credentials the Mosquitto add-on registers with the Supervisor.
    """
    from pydantic import SecretStr

    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    if not cfg.homeassistant.url:
        cfg.homeassistant.url = f"{SUPERVISOR_URL}/core"
        cfg.homeassistant.token = SecretStr(token)
        _LOGGER.info("using Home Assistant via the Supervisor proxy")
    if not cfg.mqtt.host:
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"}, timeout=10, transport=transport
        ) as client:
            try:
                resp = await client.get(f"{SUPERVISOR_URL}/services/mqtt")
                resp.raise_for_status()
                data = resp.json().get("data") or {}
            except (httpx.HTTPError, ValueError) as err:
                _LOGGER.error("could not get MQTT details from the Supervisor: %s", err)
                return
        cfg.mqtt.host = data.get("host")
        cfg.mqtt.port = int(data.get("port") or 1883)
        cfg.mqtt.username = data.get("username")
        cfg.mqtt.password = SecretStr(data["password"]) if data.get("password") else None
        cfg.mqtt.tls = bool(data.get("ssl"))
        _LOGGER.info("using MQTT broker %s:%s from the Supervisor", cfg.mqtt.host, cfg.mqtt.port)

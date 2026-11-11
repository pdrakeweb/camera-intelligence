"""MQTT discovery and state publishing for Home Assistant.

Design
------
* One retained JSON state message on ``<base>/state``. Every entity reads its
  value and attributes out of it with templates, so one publish updates
  everything and HA restores every entity from the retained message.
* ``<base>/status`` is the agent's availability topic: ``online`` on connect,
  ``offline`` as the MQTT last will, so a crashed agent turns entities
  unavailable instead of leaving stale values.
* ``<base>/health`` is ``online`` only while cameras are producing results.
  Camera-derived entities require both topics; hint entities (which do not
  depend on cameras) require only ``status``.
* Discovery configs are retained; entities removed from config get an empty
  retained config so HA deletes them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass

import aiomqtt

from . import __version__
from .config import AgentConfig

_LOGGER = logging.getLogger(__name__)

NODE_ID = "camera_intelligence_agent"


@dataclass(frozen=True)
class Topics:
    state: str
    status: str
    health: str
    birth: str

    @classmethod
    def from_config(cls, cfg: AgentConfig) -> Topics:
        base = cfg.mqtt.base_topic.rstrip("/")
        return cls(
            state=f"{base}/state",
            status=f"{base}/status",
            health=f"{base}/health",
            birth=f"{cfg.mqtt.discovery_prefix}/status",
        )


@dataclass(frozen=True)
class Entity:
    component: str  # sensor | binary_sensor
    object_id: str
    config: dict

    def topic(self, prefix: str) -> str:
        return f"{prefix}/{self.component}/{NODE_ID}/{self.object_id}/config"


def _attrs(path: str) -> str:
    return "{{ value_json." + path + " | tojson }}"


def build_entities(cfg: AgentConfig) -> list[Entity]:
    """Every discovery config for this configuration (pure)."""
    t = Topics.from_config(cfg)
    device = {
        "identifiers": [NODE_ID],
        "name": "Camera Intelligence",
        "manufacturer": "camera-intelligence",
        "model": "Vision agent",
        "sw_version": __version__,
    }
    origin = {
        "name": "camera-intel-agent",
        "sw": __version__,
        "url": "https://github.com/pdrakeweb/camera-intelligence",
    }
    camera_avail = [{"topic": t.status}, {"topic": t.health}]
    agent_avail = [{"topic": t.status}]
    out: list[Entity] = []

    def add(
        component: str,
        object_id: str,
        name: str,
        value: str,
        attrs: str | None,
        camera_based: bool = True,
        **extra,
    ) -> None:
        conf = {
            "name": name,
            "unique_id": f"{NODE_ID}_{object_id}",
            "state_topic": t.state,
            "value_template": value,
            "availability": camera_avail if camera_based else agent_avail,
            "availability_mode": "all",
            "device": device,
            "origin": origin,
            **extra,
        }
        if attrs:
            conf["json_attributes_topic"] = t.state
            conf["json_attributes_template"] = attrs
        out.append(Entity(component, object_id, conf))

    for v in cfg.vehicles:
        add(
            "sensor",
            f"vehicle_{v.id}",
            v.name,
            "{{ value_json.vehicles." + v.id + ".status or 'None' }}",
            _attrs(f"vehicles.{v.id}"),
            device_class="enum",
            options=["home", "away"],
            icon="mdi:car",
        )
    if cfg.vehicles:
        add(
            "sensor",
            "all_vehicles",
            "All Vehicles",
            "{{ value_json.all_vehicles or 'None' }}",
            None,
            device_class="enum",
            options=["home", "away"],
            icon="mdi:garage",
        )
    add(
        "sensor",
        "driveway_vehicles",
        "Driveway Vehicles",
        "{{ value_json.driveway.count }}",
        _attrs("driveway"),
        icon="mdi:car-multiple",
        state_class="measurement",
    )
    add(
        "binary_sensor",
        "unknown_vehicle",
        "Unknown Vehicle",
        "{{ 'ON' if value_json.unknown_vehicle.present else 'OFF' }}",
        _attrs("unknown_vehicle"),
        icon="mdi:car-question",
    )
    add(
        "binary_sensor",
        "guest",
        "Guest",
        "{{ 'ON' if value_json.guest.present else 'OFF' }}",
        _attrs("guest"),
        device_class="occupancy",
    )
    add(
        "sensor",
        "visitors",
        "Visitors",
        "{{ value_json.visitors.count }}",
        _attrs("visitors"),
        icon="mdi:account-group",
        state_class="measurement",
    )
    if cfg.package_zones:
        add(
            "binary_sensor",
            "package",
            "Package",
            "{{ 'ON' if value_json.package.delivered else 'OFF' }}",
            _attrs("package"),
            icon="mdi:package-variant",
        )
        for zone in cfg.package_zones:
            add(
                "binary_sensor",
                f"package_{zone}",
                f"Package {zone.replace('_', ' ').title()}",
                "{{ 'ON' if value_json.package.zones." + zone + " > 0 else 'OFF' }}",
                "{{ {'count': value_json.package.zones." + zone + "} | tojson }}",
                device_class="occupancy",
            )
        add(
            "sensor",
            "last_delivery",
            "Last Delivery",
            "{{ value_json.package.last_delivery or 'None' }}",
            None,
            device_class="timestamp",
            icon="mdi:truck-delivery",
        )

    add(
        "binary_sensor",
        "vision",
        "Vision",
        "{{ 'ON' if value_json.agent.healthy else 'OFF' }}",
        _attrs("agent.cameras"),
        camera_based=False,
        device_class="connectivity",
        entity_category="diagnostic",
    )
    add(
        "sensor",
        "last_scan",
        "Last Scan",
        "{{ value_json.agent.last_scan or 'None' }}",
        None,
        camera_based=False,
        device_class="timestamp",
        entity_category="diagnostic",
    )

    if cfg.hints.enabled:
        guard = "value_json.hints is defined"
        for v in cfg.vehicles:
            add(
                "sensor",
                f"{v.id}_presence_hints",
                f"{v.name} Presence Hints",
                "{{ value_json.hints.vehicles." + v.id + ".percent if " + guard + " else 'None' }}",
                "{{ (value_json.hints.vehicles."
                + v.id
                + ".audit if "
                + guard
                + " else {}) | tojson }}",
                camera_based=False,
                unit_of_measurement="%",
                state_class="measurement",
                icon="mdi:gauge",
            )
        for p in cfg.hints.persons:
            add(
                "sensor",
                f"{p.id}_presence_hints",
                f"{p.name} Presence Hints",
                "{{ value_json.hints.persons." + p.id + ".percent if " + guard + " else 'None' }}",
                "{{ (value_json.hints.persons."
                + p.id
                + ".audit if "
                + guard
                + " else {}) | tojson }}",
                camera_based=False,
                unit_of_measurement="%",
                state_class="measurement",
                icon="mdi:account-question",
            )
        add(
            "sensor",
            "drivers_home",
            "Drivers Home",
            "{{ value_json.hints.drivers_home.count if " + guard + " else 'None' }}",
            "{{ (value_json.hints.drivers_home if " + guard + " else {}) | tojson }}",
            camera_based=False,
            state_class="measurement",
            icon="mdi:account-group",
        )
    return out


class Publisher:
    """Keeps a broker connection and mirrors the latest snapshot to it."""

    def __init__(
        self, cfg: AgentConfig, previous_topics: list[str], on_topics: Callable[[list[str]], None]
    ) -> None:
        self.cfg = cfg
        self.topics = Topics.from_config(cfg)
        self.entities = build_entities(cfg)
        self._previous = list(previous_topics)
        self._on_topics = on_topics
        self._snapshot: dict | None = None
        self._healthy = False
        self._changed = asyncio.Event()
        self.connected = asyncio.Event()

    def update(self, snapshot: dict, healthy: bool) -> None:
        if snapshot != self._snapshot or healthy != self._healthy:
            self._snapshot, self._healthy = snapshot, healthy
            self._changed.set()

    def _client(self) -> aiomqtt.Client:
        m = self.cfg.mqtt
        if not m.host:
            raise RuntimeError("mqtt.host is not configured")
        return aiomqtt.Client(
            hostname=m.host,
            port=m.port,
            username=m.username,
            password=m.password.get_secret_value() if m.password else None,
            identifier=m.client_id,
            keepalive=m.keepalive,
            tls_params=aiomqtt.TLSParameters() if m.tls else None,
            will=aiomqtt.Will(self.topics.status, "offline", qos=1, retain=True),
        )

    async def _publish_discovery(self, client: aiomqtt.Client) -> None:
        prefix = self.cfg.mqtt.discovery_prefix
        current = [e.topic(prefix) for e in self.entities]
        for e in self.entities:
            await client.publish(e.topic(prefix), json.dumps(e.config), qos=1, retain=True)
        for stale in set(self._previous) - set(current):
            _LOGGER.info("removing entity %s", stale)
            await client.publish(stale, b"", qos=1, retain=True)
        if set(current) != set(self._previous):
            self._previous = current
            self._on_topics(current)

    async def _publish_state(self, client: aiomqtt.Client) -> None:
        if self._snapshot is None:
            return
        await client.publish(
            self.topics.health, "online" if self._healthy else "offline", qos=1, retain=True
        )
        await client.publish(
            self.topics.state, json.dumps(self._snapshot, separators=(",", ":")), qos=1, retain=True
        )

    async def _listen(self, client: aiomqtt.Client) -> None:
        async for message in client.messages:
            if str(message.topic) == self.topics.birth and message.payload == b"online":
                _LOGGER.info("Home Assistant restarted; republishing discovery")
                await asyncio.sleep(random.uniform(1, 5))
                await self._publish_discovery(client)
                await self._publish_state(client)

    async def _session(self, client: aiomqtt.Client, stop: asyncio.Event) -> None:
        await client.publish(self.topics.status, "online", qos=1, retain=True)
        await self._publish_discovery(client)
        await client.subscribe(self.topics.birth, qos=1)
        await self._publish_state(client)
        self.connected.set()
        listener = asyncio.create_task(self._listen(client))
        try:
            while True:
                changed = asyncio.create_task(self._changed.wait())
                stopping = asyncio.create_task(stop.wait())
                done, _ = await asyncio.wait(
                    {changed, stopping, listener}, return_when=asyncio.FIRST_COMPLETED
                )
                changed.cancel()
                stopping.cancel()
                if listener in done:
                    listener.result()  # re-raises the connection error
                    return
                if stop.is_set():
                    await self._publish_state(client)
                    await client.publish(self.topics.status, "offline", qos=1, retain=True)
                    return
                self._changed.clear()
                await self._publish_state(client)
        finally:
            self.connected.clear()
            listener.cancel()
            with contextlib.suppress(asyncio.CancelledError, aiomqtt.MqttError):
                await listener

    async def run(self, stop: asyncio.Event) -> None:
        backoff = 1.0
        while not stop.is_set():
            try:
                async with self._client() as client:
                    _LOGGER.info("connected to MQTT %s:%s", self.cfg.mqtt.host, self.cfg.mqtt.port)
                    backoff = 1.0
                    await self._session(client, stop)
            except aiomqtt.MqttError as err:
                _LOGGER.warning("MQTT connection lost (%s); retrying in %.0fs", err, backoff)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), backoff)
                backoff = min(60.0, backoff * 2)

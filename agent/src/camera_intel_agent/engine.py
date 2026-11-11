"""State engine: turns per-camera observations into household state.

Pure logic with time passed in, so every rule is unit-testable. Persisted to
JSON so an agent restart neither forgets when a vehicle was last seen nor
resets guest streaks.

Rules
-----
vehicles   home on a confident gallery match on a ``vehicles`` camera; away
           once unseen for ``away_after`` seconds (stretched or shrunk by the
           non-camera presence hint) AND at least ``min_scans_for_away``
           vehicle scans completed meanwhile, so a camera or LLM outage never
           reads as "everyone left".
unknown    any unmatched vehicle in the latest scan of a ``vehicles`` camera.
guest      an unknown vehicle on a ``guests`` camera for ``min_streak``
           consecutive scans; clears after ``clear_after_misses`` empty scans.
visitors   gallery visitors seen within ``visitor_policy.window``.
packages   per-zone parcel count from the latest scan of each zone's
           camera(s); ``delivered`` while any parcel waits or a delivery
           truck was seen within ``truck_window``. ``last_delivery`` stamps a
           0 -> >0 parcel transition or a new truck visit.
health     healthy while any camera produced a result within ``stale_after``;
           data from a camera older than that is ignored.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .config import AgentConfig
from .hints import HintResult
from .llm import UNKNOWN, SceneObservation, SceneResult

_LOGGER = logging.getLogger(__name__)

STATE_VERSION = 1


class VehicleState(BaseModel):
    status: Literal["home", "away"] | None = None
    last_seen: datetime | None = None
    last_camera: str | None = None
    confidence: float | None = None
    last_change: datetime | None = None
    scans_since_seen: int = 0


class VisitorState(BaseModel):
    last_seen: datetime | None = None
    last_camera: str | None = None


class CameraState(BaseModel):
    last_ok: datetime | None = None
    last_analyzed: datetime | None = None
    last_error: datetime | None = None
    last_error_msg: str | None = None
    consecutive_errors: int = 0
    llm_calls: int = 0
    reused: int = 0
    last_latency_s: float | None = None
    last_result: SceneResult | None = None
    unknown_vehicles: int = 0
    driveway: list[str] = Field(default_factory=list)
    packages: int | None = None
    guest_streak: int = 0
    guest_misses: int = 0
    guest_first_seen: datetime | None = None


class EngineState(BaseModel):
    version: int = STATE_VERSION
    started: datetime
    vehicles: dict[str, VehicleState] = Field(default_factory=dict)
    visitors: dict[str, VisitorState] = Field(default_factory=dict)
    cameras: dict[str, CameraState] = Field(default_factory=dict)
    truck_last_seen: datetime | None = None
    truck_service: str = "none"
    last_delivery: datetime | None = None
    discovery_topics: list[str] = Field(default_factory=list)


def utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") if dt else None


class Engine:
    def __init__(
        self, cfg: AgentConfig, state: EngineState | None = None, now: datetime | None = None
    ) -> None:
        self.cfg = cfg
        self.state = state or EngineState(started=now or utcnow())
        self.hints: HintResult | None = None
        self.dirty = False
        for v in cfg.vehicles:
            self.state.vehicles.setdefault(v.id, VehicleState())
        for v in cfg.visitors:
            self.state.visitors.setdefault(v.id, VisitorState())
        for c in cfg.cameras:
            self.state.cameras.setdefault(c.id, CameraState())
        # Forget entities removed from config.
        for d, keep in (
            (self.state.vehicles, {v.id for v in cfg.vehicles}),
            (self.state.visitors, {v.id for v in cfg.visitors}),
            (self.state.cameras, {c.id for c in cfg.cameras}),
        ):
            for k in list(d):
                if k not in keep:
                    del d[k]

    # ------------------------------------------------------------ persistence
    @classmethod
    def load(cls, cfg: AgentConfig, path: Path, now: datetime | None = None) -> Engine:
        state = None
        if path.is_file():
            try:
                data = json.loads(path.read_text())
                if data.get("version") == STATE_VERSION:
                    state = EngineState.model_validate(data)
                else:
                    _LOGGER.warning("ignoring state file with version %s", data.get("version"))
            except (OSError, ValueError) as err:
                _LOGGER.warning("could not read state file %s: %s", path, err)
        return cls(cfg, state, now)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(self.state.model_dump_json(indent=1))
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        self.dirty = False

    # ----------------------------------------------------------------- inputs
    def _fresh(self, cam: CameraState, now: datetime) -> bool:
        return cam.last_ok is not None and (
            now - cam.last_ok <= timedelta(seconds=self.cfg.health.stale_after)
        )

    def _package_total(self, now: datetime) -> int:
        return sum(self.package_zones(now).values())

    def record_error(self, camera_id: str, ts: datetime, message: str) -> None:
        cam = self.state.cameras[camera_id]
        cam.last_error, cam.last_error_msg = ts, message[:300]
        cam.consecutive_errors += 1
        self.dirty = True

    def ingest(self, obs: SceneObservation) -> None:
        cfg, st, ts = self.cfg, self.state, obs.ts
        camera = cfg.camera(obs.camera_id)
        cam = st.cameras[camera.id]
        result = obs.result
        before_total = self._package_total(ts)

        cam.last_ok = ts
        cam.consecutive_errors = 0
        cam.last_result = result
        if obs.reused:
            cam.reused += 1
        else:
            cam.last_analyzed = ts
            cam.llm_calls += 1
            cam.last_latency_s = obs.latency_s

        matched = {s.match: s for s in result.vehicles if s.match != UNKNOWN}
        unknown = sum(1 for s in result.vehicles if s.match == UNKNOWN)
        names = {v.id: v.name for v in [*cfg.vehicles, *cfg.visitors]}

        if "vehicles" in camera.roles:
            cam.unknown_vehicles = unknown
            for v in cfg.vehicles:
                vs = st.vehicles[v.id]
                if v.id in matched:
                    if vs.status != "home":
                        vs.last_change = ts
                        _LOGGER.info("%s -> home (%s)", v.id, camera.id)
                    vs.status = "home"
                    vs.last_seen, vs.last_camera = ts, camera.id
                    vs.confidence = round(matched[v.id].confidence, 2)
                    vs.scans_since_seen = 0
                else:
                    vs.scans_since_seen += 1
            for v in cfg.visitors:
                if v.id in matched:
                    st.visitors[v.id] = VisitorState(last_seen=ts, last_camera=camera.id)
            if camera.driveway:
                cam.driveway = [names[m] for m in matched]

        if "guests" in camera.roles:
            if unknown:
                cam.guest_streak += 1
                cam.guest_misses = 0
                if cam.guest_streak == 1:
                    cam.guest_first_seen = ts
            else:
                cam.guest_misses += 1
                if cam.guest_misses >= cfg.guest.clear_after_misses:
                    cam.guest_streak, cam.guest_misses, cam.guest_first_seen = 0, 0, None

        if camera.package_zone:
            cam.packages = result.packages
            if before_total == 0 and self._package_total(ts) > 0:
                st.last_delivery = ts

        if result.delivery_service != "none":
            window = timedelta(seconds=cfg.packages.truck_window)
            if st.truck_last_seen is None or ts - st.truck_last_seen > window:
                st.last_delivery = ts
                _LOGGER.info("delivery truck (%s) on %s", result.delivery_service, camera.id)
            st.truck_last_seen, st.truck_service = ts, result.delivery_service
        self.dirty = True

    def set_hints(self, hints: HintResult | None) -> None:
        self.hints = hints

    # ------------------------------------------------------------- evaluation
    def _hint(self, vehicle_id: str) -> float | None:
        if self.hints and vehicle_id in self.hints.vehicles:
            return self.hints.vehicles[vehicle_id][0]
        return None

    def away_after(self, vehicle_id: str) -> float:
        """Effective away timeout in seconds, scaled by the presence hint."""
        policy = self.cfg.presence
        base = policy.away_after
        hint = self._hint(vehicle_id)
        s = policy.hint_scaling
        if hint is None or not s.enabled:
            return base
        if hint >= s.high:
            return base * s.high_factor
        if hint <= s.low:
            return base * s.low_factor
        return base

    def evaluate(self, now: datetime) -> None:
        """Apply time-based transitions (vehicles going away)."""
        for v in self.cfg.vehicles:
            vs = self.state.vehicles[v.id]
            if vs.status == "away":
                continue
            ref = vs.last_seen or self.state.started
            if (
                now - ref >= timedelta(seconds=self.away_after(v.id))
                and vs.scans_since_seen >= self.cfg.presence.min_scans_for_away
            ):
                _LOGGER.info("%s -> away (unseen since %s)", v.id, _iso(vs.last_seen))
                vs.status, vs.last_change = "away", now
                self.dirty = True

    def package_zones(self, now: datetime) -> dict[str, int]:
        zones = {z: 0 for z in self.cfg.package_zones}
        for camera in self.cfg.cameras:
            cam = self.state.cameras[camera.id]
            if camera.package_zone and cam.packages is not None and self._fresh(cam, now):
                zones[camera.package_zone] = max(zones[camera.package_zone], cam.packages)
        return zones

    def healthy(self, now: datetime) -> bool:
        return any(self._fresh(c, now) for c in self.state.cameras.values())

    def last_scan(self) -> datetime | None:
        stamps = [c.last_ok for c in self.state.cameras.values() if c.last_ok]
        return max(stamps) if stamps else None

    def snapshot(self, now: datetime) -> dict:
        """The full published state (one retained MQTT message)."""
        cfg, st = self.cfg, self.state
        vehicles = {}
        for v in cfg.vehicles:
            vs = st.vehicles[v.id]
            hint = self._hint(v.id)
            vehicles[v.id] = {
                "status": vs.status,
                "last_seen": _iso(vs.last_seen),
                "last_camera": vs.last_camera,
                "confidence": vs.confidence,
                "presence_hint": int(hint * 100) if hint is not None else None,
                "away_after_s": int(self.away_after(v.id)),
            }
        statuses = [x["status"] for x in vehicles.values()]
        if not statuses:
            all_vehicles = None
        elif all(s == "home" for s in statuses):
            all_vehicles = "home"
        elif any(s == "away" for s in statuses):
            all_vehicles = "away"
        else:
            all_vehicles = None

        driveway: list[str] = []
        unknown_cams: list[str] = []
        unknown_count = 0
        guest = {"present": False, "first_seen": None, "camera": None, "streak": 0}
        for camera in cfg.cameras:
            cam = st.cameras[camera.id]
            if not self._fresh(cam, now):
                continue
            for name in cam.driveway:
                if name not in driveway:
                    driveway.append(name)
            if "vehicles" in camera.roles and cam.unknown_vehicles:
                unknown_cams.append(camera.id)
                unknown_count += cam.unknown_vehicles
            if "guests" in camera.roles and cam.guest_streak > guest["streak"]:
                guest = {
                    "present": cam.guest_streak >= cfg.guest.min_streak,
                    "first_seen": _iso(cam.guest_first_seen),
                    "camera": camera.id,
                    "streak": cam.guest_streak,
                }

        window = timedelta(seconds=cfg.visitor_policy.window)
        visitors = []
        for v in cfg.visitors:
            vs = st.visitors[v.id]
            if vs.last_seen and now - vs.last_seen <= window:
                visitors.append(
                    {
                        "name": v.name,
                        "vehicle": v.vehicle,
                        "last_seen": _iso(vs.last_seen),
                        "last_camera": vs.last_camera,
                    }
                )
        details = list(visitors)
        if guest["present"]:
            details.append(
                {
                    "name": "Unknown guest",
                    "vehicle": "unknown vehicle",
                    "first_seen": guest["first_seen"],
                    "last_camera": guest["camera"],
                    "streak": guest["streak"],
                }
            )

        zones = self.package_zones(now)
        truck_recent = bool(
            st.truck_last_seen
            and now - st.truck_last_seen <= timedelta(seconds=cfg.packages.truck_window)
        )
        total = sum(zones.values())

        cameras = {}
        for camera in cfg.cameras:
            cam = st.cameras[camera.id]
            cameras[camera.id] = {
                "ok": self._fresh(cam, now),
                "last_ok": _iso(cam.last_ok),
                "last_analyzed": _iso(cam.last_analyzed),
                "last_error": _iso(cam.last_error),
                "last_error_msg": cam.last_error_msg,
                "llm_calls": cam.llm_calls,
                "reused": cam.reused,
                "last_latency_s": cam.last_latency_s,
            }

        snap = {
            "vehicles": vehicles,
            "all_vehicles": all_vehicles,
            "driveway": {"count": len(driveway), "vehicles": driveway},
            "unknown_vehicle": {
                "present": unknown_count > 0,
                "count": unknown_count,
                "cameras": unknown_cams,
            },
            "guest": guest,
            "visitors": {
                "count": len(visitors) + (1 if guest["present"] else 0),
                "names": [v["name"] for v in visitors],
                "details": details,
                "breakdown": {"visitors": len(visitors), "guests": 1 if guest["present"] else 0},
            },
            "package": {
                "delivered": total > 0 or truck_recent,
                "count": total,
                "zones": zones,
                "truck_service": st.truck_service if truck_recent else "none",
                "last_delivery": _iso(st.last_delivery),
            },
            "agent": {
                "healthy": self.healthy(now),
                "last_scan": _iso(self.last_scan()),
                "cameras": cameras,
            },
        }
        if self.hints is not None:
            names = {p.id: p.name for p in cfg.hints.persons}
            snap["hints"] = {
                "vehicles": {
                    vid: {"percent": int(p * 100), "audit": a}
                    for vid, (p, a) in self.hints.vehicles.items()
                },
                "persons": {
                    pid: {"percent": int(p * 100), "audit": a}
                    for pid, (p, a) in self.hints.persons.items()
                },
                "drivers_home": {
                    "count": len(self.hints.drivers_home),
                    "home": [names[i] for i in self.hints.drivers_home],
                    "away": [names[i] for i in self.hints.drivers_away],
                    "probabilities": {
                        names[i]: round(self.hints.persons[i][0], 4) for i in self.hints.persons
                    },
                },
            }
        return snap

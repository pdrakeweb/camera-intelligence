"""Agent configuration: one YAML file, validated with pydantic.

Secrets never need to live in the file: any string value may reference an
environment variable as ``${NAME}`` or ``${NAME:-default}``. Inside the Home
Assistant add-on, missing Home Assistant and MQTT connection details are
filled in from the Supervisor (see ``supervisor.py``).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_]*$", max_length=48)]

Role = Literal["vehicles", "packages", "guests"]

DELIVERY_SERVICES = ("none", "ups", "fedex", "usps", "amazon", "dhl", "other")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_none(cls, v):
        # "${VAR:-}" interpolates to "", which means "not set".
        return None if v == "" else v


class HomeAssistantConfig(_Model):
    """Home Assistant REST API, used for camera snapshots and hint inputs."""

    url: str | None = None
    token: SecretStr | None = None
    verify_ssl: bool = True
    timeout: float = 15.0


class LLMConfig(_Model):
    """Any OpenAI-compatible chat-completions endpoint with vision support.

    Works with OpenAI, LiteLLM, vLLM, llama.cpp ``llama-server``, LM Studio,
    Ollama (``/v1``) and similar.
    """

    base_url: str
    api_key: SecretStr | None = None
    model: str
    # auto: try json_schema, fall back to json_object, then prompt-only.
    structured_output: Literal["auto", "json_schema", "json_object", "prompt"] = "auto"
    # multi_image: each reference photo is its own image (best accuracy, needs
    #   a model that handles several images per request).
    # contact_sheet: references tiled into one labeled image (2 images total).
    # text: snapshot only; the gallery is the written descriptions.
    gallery_mode: Literal["multi_image", "contact_sheet", "text"] = "contact_sheet"
    max_refs_per_entry: int = Field(2, ge=1, le=8)
    max_image_px: int = Field(1280, ge=256, le=4096)
    jpeg_quality: int = Field(85, ge=40, le=100)
    # None omits the parameter (reasoning models reject anything but default).
    temperature: float | None = 0.0
    max_tokens: int = Field(1024, ge=64)
    # OpenAI reasoning models require max_completion_tokens.
    token_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    timeout: float = 120.0
    max_retries: int = Field(2, ge=0, le=6)
    max_concurrency: int = Field(2, ge=1, le=16)
    extra_headers: dict[str, str] = Field(default_factory=dict)
    extra_body: dict = Field(default_factory=dict)


class MQTTConfig(_Model):
    host: str | None = None
    port: int = 1883
    username: str | None = None
    password: SecretStr | None = None
    tls: bool = False
    discovery_prefix: str = "homeassistant"
    base_topic: str = "camera_intelligence"
    client_id: str = "camera-intelligence-agent"
    keepalive: int = 60


class CameraConfig(_Model):
    """One camera. Exactly one of ``entity_id`` / ``snapshot_url``."""

    id: Slug | None = None
    name: str | None = None
    entity_id: str | None = None
    snapshot_url: str | None = None
    snapshot_headers: dict[str, str] = Field(default_factory=dict)
    interval: float = Field(60.0, ge=5)
    roles: list[Role] = Field(default_factory=lambda: ["vehicles"])
    # Drop zone whose parcel count this camera reports (e.g. porch).
    package_zone: Slug | None = None
    # Vehicles seen here are listed in the Driveway Vehicles sensor.
    driveway: bool = False
    # Free-text scene notes for the model, e.g. which area is public road.
    notes: str = ""

    @model_validator(mode="after")
    def _source_and_id(self) -> CameraConfig:
        if bool(self.entity_id) == bool(self.snapshot_url):
            raise ValueError("camera needs exactly one of entity_id or snapshot_url")
        if self.id is None:
            if not self.entity_id:
                raise ValueError("a snapshot_url camera needs an explicit id")
            self.id = self.entity_id.split(".", 1)[-1].lower()
        if self.name is None:
            self.name = self.id.replace("_", " ").title()
        if "packages" in self.roles and not self.package_zone:
            raise ValueError(f"camera {self.id}: role 'packages' needs package_zone")
        return self


class DriverRef(_Model):
    person: Slug
    role: Literal["primary", "secondary"] = "primary"


class GalleryEntry(_Model):
    id: Slug
    name: str | None = None
    description: str = ""
    references: list[Path] = Field(default_factory=list)

    @model_validator(mode="after")
    def _default_name(self) -> GalleryEntry:
        if self.name is None:
            self.name = self.id.replace("_", " ").title()
        return self


class VehicleConfig(GalleryEntry):
    # Presence-hint inputs (optional): key tracker entity ids and drivers.
    keys: list[str] = Field(default_factory=list)
    drivers: list[DriverRef] = Field(default_factory=list)


class VisitorConfig(GalleryEntry):
    vehicle: str = ""


class HintScaling(_Model):
    """How a vehicle's presence hint stretches or shrinks its away timeout."""

    enabled: bool = True
    high: float = 0.8
    low: float = 0.2
    high_factor: float = 2.0
    low_factor: float = 0.5


class PresencePolicy(_Model):
    # A vehicle flips to away after this long unseen (seconds) ...
    away_after: float = Field(1800, ge=60)
    # ... and only if vehicle cameras completed this many scans meanwhile,
    # so a camera outage never reads as "everyone left".
    min_scans_for_away: int = Field(3, ge=1)
    min_confidence: float = Field(0.6, ge=0, le=1)
    hint_scaling: HintScaling = Field(default_factory=HintScaling)


class GuestPolicy(_Model):
    min_streak: int = Field(3, ge=1)
    clear_after_misses: int = Field(2, ge=1)


class VisitorPolicy(_Model):
    window: float = Field(1800, ge=60)


class PackagePolicy(_Model):
    truck_window: float = Field(900, ge=60)


class ChangeFilter(_Model):
    """Skip the LLM when a camera frame has barely changed."""

    enabled: bool = True
    threshold: float = Field(0.02, ge=0, le=1)
    max_skip: float = Field(600, ge=0)


class HealthPolicy(_Model):
    stale_after: float = Field(600, ge=30)


class PersonConfig(_Model):
    id: Slug
    name: str | None = None
    person: str
    phone: str | None = None
    # Replaces the time-of-day prior (e.g. someone living away at school).
    prior_override: float | None = Field(None, gt=0, lt=1)
    driver: bool = True

    @model_validator(mode="after")
    def _default_name(self) -> PersonConfig:
        if self.name is None:
            self.name = self.id.replace("_", " ").title()
        return self


class HintWeights(_Model):
    """Log-odds weights. Defaults match the v0.6.3 integration exactly."""

    both_keys_home: float = 3.0
    one_key_away: float = -1.0
    both_keys_away: float = -4.5
    single_key_home: float = 1.5
    single_key_away: float = -1.5
    person_home: float = 1.5
    person_away: float = -2.0
    phone_home: float = 1.0
    phone_away: float = -1.5
    driver_primary: float = 1.5
    driver_secondary: float = 0.6
    drivers_home_count: float = 0.3
    person_prior_night: float = 0.95
    person_prior_day: float = 0.75
    prior_night: float = 0.97
    prior_workday: float = 0.70
    prior_other: float = 0.85


class HintsConfig(_Model):
    """Bayesian presence hints from NON-camera evidence (keys, phones, people).

    Circularity rule: camera classifications never feed the hints. The agent
    consumes vehicle hints only as a prior on how quickly an unseen vehicle
    is declared away.
    """

    enabled: bool = False
    poll_interval: float = Field(60, ge=10)
    persons: list[PersonConfig] = Field(default_factory=list)
    weights: HintWeights = Field(default_factory=HintWeights)


class AgentConfig(_Model):
    homeassistant: HomeAssistantConfig = Field(default_factory=HomeAssistantConfig)
    llm: LLMConfig
    mqtt: MQTTConfig = Field(default_factory=MQTTConfig)
    cameras: list[CameraConfig]
    vehicles: list[VehicleConfig] = Field(default_factory=list)
    visitors: list[VisitorConfig] = Field(default_factory=list)
    presence: PresencePolicy = Field(default_factory=PresencePolicy)
    guest: GuestPolicy = Field(default_factory=GuestPolicy)
    visitor_policy: VisitorPolicy = Field(default_factory=VisitorPolicy)
    packages: PackagePolicy = Field(default_factory=PackagePolicy)
    change_filter: ChangeFilter = Field(default_factory=ChangeFilter)
    health: HealthPolicy = Field(default_factory=HealthPolicy)
    hints: HintsConfig = Field(default_factory=HintsConfig)
    state_file: Path = Path("/data/state.json")
    # IANA zone for hint time buckets; default is Home Assistant's zone.
    timezone: str | None = None
    log_level: Literal["debug", "info", "warning", "error"] = "info"

    @field_validator("cameras")
    @classmethod
    def _cameras_present(cls, v: list[CameraConfig]) -> list[CameraConfig]:
        if not v:
            raise ValueError("at least one camera is required")
        return v

    @model_validator(mode="after")
    def _cross_checks(self) -> AgentConfig:
        _unique("camera", [c.id for c in self.cameras])
        gallery = [v.id for v in self.vehicles] + [v.id for v in self.visitors]
        _unique("vehicle/visitor", gallery)
        if "unknown" in gallery:
            raise ValueError("'unknown' is reserved and cannot be a gallery id")
        person_ids = {p.id for p in self.hints.persons}
        _unique("person", [p.id for p in self.hints.persons])
        for vehicle in self.vehicles:
            for d in vehicle.drivers:
                if self.hints.enabled and d.person not in person_ids:
                    raise ValueError(
                        f"vehicle {vehicle.id}: driver {d.person!r} is not in hints.persons"
                    )
        return self

    @property
    def package_zones(self) -> list[str]:
        zones: list[str] = []
        for cam in self.cameras:
            if cam.package_zone and cam.package_zone not in zones:
                zones.append(cam.package_zone)
        return zones

    def camera(self, camera_id: str) -> CameraConfig:
        for cam in self.cameras:
            if cam.id == camera_id:
                return cam
        raise KeyError(camera_id)


def _unique(kind: str, ids: list) -> None:
    seen = set()
    for i in ids:
        if i in seen:
            raise ValueError(f"duplicate {kind} id: {i}")
        seen.add(i)


_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _interpolate(value):
    if isinstance(value, str):

        def sub(m: re.Match) -> str:
            name, default = m.group(1), m.group(2)
            if name in os.environ:
                return os.environ[name]
            if default is not None:
                return default
            raise ValueError(f"environment variable {name} is not set")

        return _ENV_RE.sub(sub, value)
    if isinstance(value, list):
        return [_interpolate(v) for v in value]
    if isinstance(value, dict):
        return {k: _interpolate(v) for k, v in value.items()}
    return value


def load_config(path: str | Path) -> AgentConfig:
    """Load, interpolate and validate a config file.

    Reference image paths are resolved relative to the config file.
    """
    path = Path(path)
    raw = yaml.safe_load(path.read_text()) or {}
    cfg = AgentConfig.model_validate(_interpolate(raw))
    base = path.parent
    for entry in [*cfg.vehicles, *cfg.visitors]:
        entry.references = [p if p.is_absolute() else (base / p) for p in entry.references]
    return cfg


def check_references(cfg: AgentConfig) -> list[str]:
    """Return a list of problems with gallery reference images."""
    problems = []
    for entry in [*cfg.vehicles, *cfg.visitors]:
        for ref in entry.references:
            if not ref.is_file():
                problems.append(f"{entry.id}: reference image not found: {ref}")
        if not entry.references and not entry.description:
            problems.append(f"{entry.id}: needs reference images or a description")
    return problems

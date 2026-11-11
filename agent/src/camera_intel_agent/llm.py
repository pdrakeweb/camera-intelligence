"""Scene analysis through any OpenAI-compatible vision endpoint.

Portability is the main concern: servers differ in whether they honour
``response_format`` (json_schema / json_object), how many images they accept
per request, and whether reasoning models wrap output in ``<think>`` tags.
The client degrades step by step (json_schema -> json_object -> prompt-only),
remembers the mode that worked, and validates every reply itself, so a
server that silently ignores ``response_format`` still works.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime

import httpx
import openai
from pydantic import BaseModel, Field, ValidationError, field_validator

from .config import DELIVERY_SERVICES, AgentConfig, CameraConfig, LLMConfig, VisitorConfig
from .imaging import contact_sheet, data_url

_LOGGER = logging.getLogger(__name__)

UNKNOWN = "unknown"


class Sighting(BaseModel):
    match: str = UNKNOWN
    confidence: float = 0.0
    description: str = ""

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamp(cls, v):
        try:
            return min(1.0, max(0.0, float(v)))
        except (TypeError, ValueError):
            return 0.0


class SceneResult(BaseModel):
    vehicles: list[Sighting] = Field(default_factory=list)
    delivery_service: str = "none"
    packages: int = 0
    people: int = 0
    notes: str = ""

    @field_validator("packages", "people", mode="before")
    @classmethod
    def _count(cls, v):
        try:
            return max(0, int(v or 0))
        except (TypeError, ValueError):
            return 0

    @field_validator("delivery_service", mode="before")
    @classmethod
    def _service(cls, v):
        v = str(v or "none").strip().lower()
        return v if v in DELIVERY_SERVICES else "other"


@dataclass
class SceneObservation:
    """One analysed frame from one camera."""

    camera_id: str
    ts: datetime
    result: SceneResult
    reused: bool = False
    latency_s: float = 0.0
    raw: str = ""
    mode: str = ""


def scene_schema(gallery_ids: list[str]) -> dict:
    """Strict-mode-compatible JSON schema (all keys required, no extras)."""
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "vehicles": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "match": {"type": "string", "enum": [*gallery_ids, UNKNOWN]},
                        "confidence": {"type": "number"},
                        "description": {"type": "string"},
                    },
                    "required": ["match", "confidence", "description"],
                },
            },
            "delivery_service": {"type": "string", "enum": list(DELIVERY_SERVICES)},
            "packages": {"type": "integer"},
            "people": {"type": "integer"},
            "notes": {"type": "string"},
        },
        "required": ["vehicles", "delivery_service", "packages", "people", "notes"],
    }


SYSTEM_PROMPT = """\
You are the vision classifier of a home camera system. You receive one camera \
snapshot (plus, when vehicles are tracked, a gallery of known vehicles) and \
report what you see as a single JSON object.

Rules:
1. vehicles: one entry per vehicle on the property in the snapshot (parked or \
moving). Ignore vehicles on a public road when the camera notes say where the \
road is. Set "match" to a gallery id ONLY when the vehicle clearly matches that \
gallery entry (make, body style, colour and distinguishing details all agree). \
When in doubt use "unknown". Never pick an id from colour alone, and never \
assign the same gallery id to two vehicles. "confidence" is 0-1 for the match. \
"description" is a short plain description (e.g. "silver sedan by the barn").
2. Delivery vehicles (UPS, FedEx, USPS, Amazon, DHL or other branded parcel \
vans/trucks) are NOT listed in vehicles. Report the livery in \
"delivery_service" (one of: none, ups, fedex, usps, amazon, dhl, other).
3. packages: number of parcels, boxes or delivery bags left on the ground, \
porch or doorstep. 0 when none.
4. people: number of people visible.
5. notes: one short sentence about anything unusual, else "".

Reply with the JSON object only, no prose."""

_EXAMPLE = (
    '{"vehicles": [{"match": "unknown", "confidence": 0.3, "description": "red pickup"}], '
    '"delivery_service": "none", "packages": 0, "people": 1, "notes": ""}'
)


def gallery_for(cfg: AgentConfig, camera: CameraConfig) -> list:
    if "vehicles" not in camera.roles and "guests" not in camera.roles:
        return []
    return [*cfg.vehicles, *cfg.visitors]


def build_messages(
    cfg: AgentConfig,
    camera: CameraConfig,
    snapshot_jpeg: bytes,
    sheet_jpeg: bytes | None,
    mode: str,
) -> list[dict]:
    """Assemble chat messages for one snapshot according to ``gallery_mode``."""
    llm = cfg.llm
    gallery = gallery_for(cfg, camera)
    parts: list[dict] = []
    intro = [f"Camera: {camera.name}."]
    if camera.notes:
        intro.append(f"Camera notes: {camera.notes}")
    if gallery:
        lines = []
        for g in gallery:
            is_visitor = isinstance(g, VisitorConfig)
            kind = "visitor" if is_visitor else "household vehicle"
            desc = g.description or ""
            if is_visitor and g.vehicle:
                desc = f"{g.name} drives {g.vehicle}. {desc}".strip()
            lines.append(f'- id "{g.id}" ({kind}, {g.name})' + (f": {desc}" if desc else ""))
        intro.append("Gallery of known vehicles:\n" + "\n".join(lines))
    else:
        intro.append('No vehicle gallery for this camera: use "unknown" for every vehicle.')
    parts.append({"type": "text", "text": "\n\n".join(intro)})

    if gallery and llm.gallery_mode == "multi_image":
        for g in gallery:
            for ref in _existing(g.references)[: llm.max_refs_per_entry]:
                parts.append({"type": "text", "text": f'Reference photo of gallery id "{g.id}":'})
                parts.append(
                    {"type": "image_url", "image_url": {"url": data_url(_ref_jpeg(ref, llm))}}
                )
    elif gallery and llm.gallery_mode == "contact_sheet" and sheet_jpeg:
        parts.append(
            {
                "type": "text",
                "text": "Reference contact sheet; each tile is captioned with its gallery id:",
            }
        )
        parts.append({"type": "image_url", "image_url": {"url": data_url(sheet_jpeg)}})

    parts.append({"type": "text", "text": "Camera snapshot to classify:"})
    parts.append({"type": "image_url", "image_url": {"url": data_url(snapshot_jpeg)}})
    if mode != "json_schema":
        parts.append(
            {"type": "text", "text": "Answer with JSON exactly in this shape: " + _EXAMPLE}
        )
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": parts}]


_ref_cache: dict[tuple[str, int, int], bytes] = {}


def _existing(paths: list) -> list:
    """Reference images that exist; missing ones are reported by check-config
    and at startup, and the entry falls back to its written description."""
    return [p for p in paths if p.is_file()]


def _ref_jpeg(path, llm: LLMConfig) -> bytes:
    from PIL import Image, ImageOps

    from .imaging import fit, to_jpeg

    key = (str(path), llm.max_image_px, llm.jpeg_quality)
    if key not in _ref_cache:
        img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
        _ref_cache[key] = to_jpeg(fit(img, min(768, llm.max_image_px)), llm.jpeg_quality)
    return _ref_cache[key]


_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def extract_json(text: str) -> dict:
    """Pull the first JSON object out of a model reply.

    Tolerates ``<think>`` blocks, markdown fences and leading/trailing prose.
    """
    text = _THINK_RE.sub("", text or "").strip()
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(text[start : i + 1])
                    except json.JSONDecodeError:
                        break
                    if isinstance(value, dict):
                        return value
                    break
        start = text.find("{", start + 1)
    raise ValueError("no JSON object found in model reply")


def parse_result(text: str, gallery_ids: list[str], min_confidence: float) -> SceneResult:
    """Validate a reply and enforce the no-guess policy.

    Ids outside the gallery and matches below ``min_confidence`` become
    ``unknown``; a gallery id claimed twice keeps only its best sighting.
    """
    result = SceneResult.model_validate(extract_json(text))
    allowed = set(gallery_ids)
    best: dict[str, int] = {}
    for i, s in enumerate(result.vehicles):
        s.match = str(s.match or UNKNOWN).strip().lower()
        if s.match not in allowed or s.confidence < min_confidence:
            s.match = UNKNOWN
            continue
        j = best.get(s.match)
        if j is None or result.vehicles[j].confidence < s.confidence:
            if j is not None:
                result.vehicles[j].match = UNKNOWN
            best[s.match] = i
        else:
            s.match = UNKNOWN
    return result


_MODES = ("json_schema", "json_object", "prompt")


@dataclass
class VisionClient:
    cfg: AgentConfig
    http_client: httpx.AsyncClient | None = None
    _client: openai.AsyncOpenAI = field(init=False)
    _mode: str = field(init=False)
    _sem: asyncio.Semaphore = field(init=False)
    _sheet: bytes | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        llm = self.cfg.llm
        self._client = openai.AsyncOpenAI(
            base_url=llm.base_url,
            api_key=llm.api_key.get_secret_value() if llm.api_key else "not-needed",
            timeout=llm.timeout,
            max_retries=llm.max_retries,
            default_headers=llm.extra_headers or None,
            http_client=self.http_client,
        )
        self._mode = "json_schema" if llm.structured_output == "auto" else llm.structured_output
        self._sem = asyncio.Semaphore(llm.max_concurrency)
        if llm.gallery_mode == "contact_sheet":
            entries = [
                (g.id, _existing(g.references)) for g in [*self.cfg.vehicles, *self.cfg.visitors]
            ]
            self._sheet = contact_sheet(entries, max_refs=llm.max_refs_per_entry)

    @property
    def mode(self) -> str:
        return self._mode

    def _response_format(self, gallery_ids: list[str]) -> dict | None:
        if self._mode == "json_schema":
            return {
                "type": "json_schema",
                "json_schema": {
                    "name": "scene",
                    "strict": True,
                    "schema": scene_schema(gallery_ids),
                },
            }
        if self._mode == "json_object":
            return {"type": "json_object"}
        return None

    def _downgrade(self, err: Exception) -> bool:
        if self.cfg.llm.structured_output != "auto":
            return False
        i = _MODES.index(self._mode)
        if i + 1 >= len(_MODES):
            return False
        _LOGGER.warning(
            "LLM rejected response_format=%s (%s); falling back to %s",
            self._mode,
            err,
            _MODES[i + 1],
        )
        self._mode = _MODES[i + 1]
        return True

    async def _complete(self, messages: list[dict], gallery_ids: list[str]) -> str:
        llm = self.cfg.llm
        kwargs: dict = {"model": llm.model, "messages": messages, llm.token_param: llm.max_tokens}
        if llm.temperature is not None:
            kwargs["temperature"] = llm.temperature
        if (rf := self._response_format(gallery_ids)) is not None:
            kwargs["response_format"] = rf
        if llm.extra_body:
            kwargs["extra_body"] = llm.extra_body
        resp = await self._client.chat.completions.create(**kwargs)
        if not resp.choices:
            raise ValueError("LLM returned no choices")
        return resp.choices[0].message.content or ""

    async def analyze(
        self, camera: CameraConfig, snapshot_jpeg: bytes, ts: datetime
    ) -> SceneObservation:
        """Classify one snapshot. Raises on transport errors after retries."""
        gallery_ids = [g.id for g in gallery_for(self.cfg, camera)]
        min_conf = self.cfg.presence.min_confidence
        async with self._sem:
            started = time.monotonic()
            while True:
                messages = build_messages(self.cfg, camera, snapshot_jpeg, self._sheet, self._mode)
                try:
                    text = await self._complete(messages, gallery_ids)
                except (openai.BadRequestError, openai.UnprocessableEntityError) as err:
                    if self._downgrade(err):
                        continue
                    raise
                try:
                    result = parse_result(text, gallery_ids, min_conf)
                except (ValueError, ValidationError) as err:
                    _LOGGER.info("invalid reply from %s, retrying once: %s", camera.id, err)
                    messages += [
                        {"role": "assistant", "content": text},
                        {
                            "role": "user",
                            "content": f"That reply was invalid ({err}). "
                            "Reply with only the JSON object.",
                        },
                    ]
                    text = await self._complete(messages, gallery_ids)
                    try:
                        result = parse_result(text, gallery_ids, min_conf)
                    except (ValueError, ValidationError):
                        if self._downgrade(err):
                            continue
                        raise
                return SceneObservation(
                    camera_id=camera.id,
                    ts=ts,
                    result=result,
                    raw=text,
                    mode=self._mode,
                    latency_s=round(time.monotonic() - started, 2),
                )

    async def close(self) -> None:
        await self._client.close()

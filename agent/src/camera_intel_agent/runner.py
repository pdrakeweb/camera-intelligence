"""Agent orchestration: camera loops, hint polling, evaluation, publishing."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import openai

from .config import AgentConfig, CameraConfig
from .engine import Engine, utcnow
from .ha import HomeAssistant, SnapshotError
from .hints import compute_hints, watched_entities
from .imaging import ChangeDetector, fit, load_image, to_jpeg
from .llm import SceneObservation, VisionClient
from .mqtt import Publisher

_LOGGER = logging.getLogger(__name__)

TICK_SECONDS = 15


class Agent:
    def __init__(
        self,
        cfg: AgentConfig,
        ha: HomeAssistant | None = None,
        vision: VisionClient | None = None,
        now: datetime | None = None,
    ) -> None:
        self.cfg = cfg
        self.ha = ha or HomeAssistant(cfg)
        self.vision = vision or VisionClient(cfg)
        self.engine = Engine.load(cfg, cfg.state_file, now)
        self.publisher = Publisher(cfg, self.engine.state.discovery_topics, self._on_topics)
        self.tz = ZoneInfo("UTC")
        self._detectors = {c.id: ChangeDetector() for c in cfg.cameras}
        self.stop = asyncio.Event()

    def _on_topics(self, topics: list[str]) -> None:
        self.engine.state.discovery_topics = topics
        self.engine.dirty = True

    # ------------------------------------------------------------- one scan
    async def scan(self, camera: CameraConfig) -> SceneObservation | None:
        """Snapshot -> (change filter) -> LLM -> engine. Returns the observation."""
        now = utcnow()
        try:
            raw = await self.ha.snapshot(camera)
            img = await asyncio.to_thread(load_image, raw)
        except (SnapshotError, httpx.HTTPError, OSError) as err:
            _LOGGER.warning("snapshot failed for %s: %s", camera.id, err)
            self.engine.record_error(camera.id, now, f"snapshot: {err}")
            return None

        cam_state = self.engine.state.cameras[camera.id]
        change = self._detectors[camera.id].score(img)
        cf = self.cfg.change_filter
        if (
            cf.enabled
            and cam_state.last_result is not None
            and cam_state.last_analyzed is not None
            and change < cf.threshold
            and now - cam_state.last_analyzed < timedelta(seconds=cf.max_skip)
        ):
            obs = SceneObservation(camera.id, now, cam_state.last_result, reused=True)
            self.engine.ingest(obs)
            _LOGGER.debug("%s unchanged (%.3f); reused last result", camera.id, change)
            return obs

        jpeg = await asyncio.to_thread(
            lambda: to_jpeg(fit(img, self.cfg.llm.max_image_px), self.cfg.llm.jpeg_quality)
        )
        try:
            obs = await self.vision.analyze(camera, jpeg, now)
        except (openai.OpenAIError, ValueError) as err:
            _LOGGER.warning("analysis failed for %s: %s", camera.id, err)
            self.engine.record_error(camera.id, now, f"llm: {err}")
            return None
        _LOGGER.info(
            "%s: %d vehicle(s) [%s], packages=%d, truck=%s (%.1fs, %s)",
            camera.id,
            len(obs.result.vehicles),
            ", ".join(s.match for s in obs.result.vehicles),
            obs.result.packages,
            obs.result.delivery_service,
            obs.latency_s,
            obs.mode,
        )
        self.engine.ingest(obs)
        return obs

    def refresh(self) -> None:
        now = utcnow()
        self.engine.evaluate(now)
        self.publisher.update(self.engine.snapshot(now), self.engine.healthy(now))

    async def update_hints(self) -> None:
        states = await self.ha.states(watched_entities(self.cfg))
        self.engine.set_hints(compute_hints(self.cfg, states, utcnow().astimezone(self.tz)))

    # ---------------------------------------------------------------- loops
    async def _until_stopped(self, coro) -> bool:
        """Run ``coro`` unless a stop arrives first (then cancel it).

        Keeps shutdown fast while an LLM call is in flight, so the final state
        save and "offline" publish happen before the container is killed.
        """
        task = asyncio.create_task(coro)
        stopping = asyncio.create_task(self.stop.wait())
        await asyncio.wait({task, stopping}, return_when=asyncio.FIRST_COMPLETED)
        stopping.cancel()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            return False
        task.result()
        return True

    async def _camera_loop(self, camera: CameraConfig) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.stop.wait(), random.uniform(0, min(10.0, camera.interval)))
        while not self.stop.is_set():
            started = asyncio.get_running_loop().time()
            if not await self._until_stopped(self.scan(camera)):
                return
            self.refresh()
            errors = self.engine.state.cameras[camera.id].consecutive_errors
            delay = camera.interval * (min(2**errors, 8) if errors else 1)
            delay -= asyncio.get_running_loop().time() - started
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), max(1.0, delay))

    async def _hint_loop(self) -> None:
        while not self.stop.is_set():
            try:
                await self.update_hints()
                self.refresh()
            except httpx.HTTPError as err:
                _LOGGER.warning("hint update failed: %s", err)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), self.cfg.hints.poll_interval)

    async def _tick_loop(self) -> None:
        while not self.stop.is_set():
            self.refresh()
            if self.engine.dirty:
                try:
                    await asyncio.to_thread(self.engine.save, self.cfg.state_file)
                except OSError as err:
                    _LOGGER.error("could not save state: %s", err)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), TICK_SECONDS)

    async def run(self) -> None:
        if self.ha.configured:
            tz = self.cfg.timezone or await self.ha.time_zone()
            if tz:
                self.tz = ZoneInfo(tz)
        _LOGGER.info(
            "camera-intel-agent starting: %d camera(s), %d vehicle(s), model %s at %s",
            len(self.cfg.cameras),
            len(self.cfg.vehicles),
            self.cfg.llm.model,
            self.cfg.llm.base_url,
        )
        self.refresh()
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(self.publisher.run(self.stop))
                tg.create_task(self._tick_loop())
                if self.cfg.hints.enabled:
                    tg.create_task(self._hint_loop())
                for camera in self.cfg.cameras:
                    tg.create_task(self._camera_loop(camera))
        finally:
            with contextlib.suppress(OSError):
                self.engine.save(self.cfg.state_file)
            await self.vision.close()
            await self.ha.close()

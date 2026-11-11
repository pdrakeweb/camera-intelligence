"""Command line: run the agent, validate config, try the model on one frame."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from pathlib import Path

from pydantic import ValidationError

from . import __version__
from .config import AgentConfig, check_references, load_config
from .engine import utcnow
from .ha import HomeAssistant, addon_options, apply_supervisor_defaults
from .imaging import fit, load_image, to_jpeg
from .llm import VisionClient
from .mqtt import build_entities

_LOGGER = logging.getLogger("camera_intel_agent")


def _config_path(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    if env := os.environ.get("CI_CONFIG"):
        return Path(env)
    opts = addon_options()
    if opts.get("config_file"):
        return Path("/config") / opts["config_file"]
    return Path("camera-intelligence.yaml")


def _export_addon_secrets() -> None:
    """Expose add-on UI options as env vars usable via ${...} in the config."""
    opts = addon_options()
    for key, env in (("llm_api_key", "LLM_API_KEY"), ("ha_token", "HA_TOKEN")):
        if opts.get(key) and env not in os.environ:
            os.environ[env] = str(opts[key])


def _load(arg: str | None) -> AgentConfig:
    _export_addon_secrets()
    path = _config_path(arg)
    try:
        return load_config(path)
    except FileNotFoundError:
        sys.exit(f"config file not found: {path}")
    except (ValidationError, ValueError) as err:
        sys.exit(f"invalid config {path}:\n{err}")


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    for noisy in ("httpx", "httpcore", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def _run(cfg: AgentConfig) -> None:
    from .runner import Agent

    await apply_supervisor_defaults(cfg)
    for problem in check_references(cfg):
        _LOGGER.warning("config: %s", problem)
    agent = Agent(cfg)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, agent.stop.set)
    await agent.run()


async def _analyze(cfg: AgentConfig, camera_id: str | None, image: str | None) -> int:
    await apply_supervisor_defaults(cfg)
    camera = cfg.camera(camera_id) if camera_id else cfg.cameras[0]
    if image:
        raw = await asyncio.to_thread(Path(image).read_bytes)
    else:
        ha = HomeAssistant(cfg)
        try:
            raw = await ha.snapshot(camera)
        finally:
            await ha.close()
    img = load_image(raw)
    jpeg = to_jpeg(fit(img, cfg.llm.max_image_px), cfg.llm.jpeg_quality)
    vision = VisionClient(cfg)
    try:
        obs = await vision.analyze(camera, jpeg, utcnow())
    finally:
        await vision.close()
    print(
        json.dumps(
            {
                "camera": camera.id,
                "model": cfg.llm.model,
                "mode": obs.mode,
                "latency_s": obs.latency_s,
                "result": obs.result.model_dump(),
                "raw": obs.raw,
            },
            indent=2,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="camera-intel-agent")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "-c", "--config", help="config file (default: $CI_CONFIG or ./camera-intelligence.yaml)"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="run the agent")
    sub.add_parser("check-config", help="validate the config and reference images")
    p_an = sub.add_parser("analyze", help="classify one frame and print the result")
    p_an.add_argument("--camera", help="camera id (default: first camera)")
    p_an.add_argument("--image", help="analyse this image file instead of a live snapshot")
    sub.add_parser("print-discovery", help="print the MQTT discovery configs")
    args = parser.parse_args(argv)

    cfg = _load(args.config)
    _setup_logging(addon_options().get("log_level") or cfg.log_level)

    if args.command == "check-config":
        problems = check_references(cfg)
        for p in problems:
            print(f"warning: {p}")
        print(
            f"ok: {len(cfg.cameras)} camera(s), {len(cfg.vehicles)} vehicle(s), "
            f"{len(cfg.visitors)} visitor(s), zones {cfg.package_zones or 'none'}, "
            f"hints {'on' if cfg.hints.enabled else 'off'}"
        )
        return 0
    if args.command == "print-discovery":
        prefix = cfg.mqtt.discovery_prefix
        for e in build_entities(cfg):
            print(e.topic(prefix))
            print(json.dumps(e.config, indent=2))
        return 0
    if args.command == "analyze":
        return asyncio.run(_analyze(cfg, args.camera, args.image))
    asyncio.run(_run(cfg))
    return 0


if __name__ == "__main__":
    sys.exit(main())

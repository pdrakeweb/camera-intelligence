import httpx
from conftest import FakeLLM, jpeg, scene

from camera_intel_agent.ha import HomeAssistant
from camera_intel_agent.llm import VisionClient
from camera_intel_agent.runner import Agent


def make_agent(cfg, frames: dict, llm: FakeLLM, seen: list | None = None) -> Agent:
    def respond(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        entity = request.url.path.rsplit("/", 1)[-1]
        frame = frames.get(entity) or frames.get(str(request.url))
        if frame is None:
            return httpx.Response(500)
        return httpx.Response(200, content=frame, headers={"content-type": "image/jpeg"})

    ha = HomeAssistant(cfg, transport=httpx.MockTransport(respond))
    return Agent(cfg, ha=ha, vision=VisionClient(cfg, http_client=llm.client()))


async def test_change_filter_reuses_result(make_cfg):
    cfg = make_cfg()
    llm = FakeLLM(lambda body: (200, scene([("car_a", 0.9)])))
    frames = {"camera.drive": jpeg((50, 50, 50))}
    agent = make_agent(cfg, frames, llm)
    cam = cfg.camera("drive")
    first = await agent.scan(cam)
    second = await agent.scan(cam)
    assert not first.reused and second.reused
    assert len(llm.requests) == 1
    frames["camera.drive"] = jpeg((250, 250, 250))  # scene changed
    third = await agent.scan(cam)
    assert not third.reused and len(llm.requests) == 2


async def test_change_filter_disabled(make_cfg):
    cfg = make_cfg(change_filter={"enabled": False})
    llm = FakeLLM(lambda body: (200, scene()))
    agent = make_agent(cfg, {"camera.drive": jpeg()}, llm)
    for _ in range(3):
        await agent.scan(cfg.camera("drive"))
    assert len(llm.requests) == 3


async def test_snapshot_and_llm_failures_are_recorded(make_cfg):
    cfg = make_cfg()
    llm = FakeLLM(lambda body: (500, "boom"))
    agent = make_agent(cfg, {"camera.drive": jpeg()}, llm)
    assert await agent.scan(cfg.camera("barn")) is None  # no frame -> HTTP 500
    assert "snapshot" in agent.engine.state.cameras["barn"].last_error_msg
    assert await agent.scan(cfg.camera("drive")) is None  # LLM 500
    assert "llm" in agent.engine.state.cameras["drive"].last_error_msg
    assert agent.engine.healthy(agent.engine.state.cameras["drive"].last_error) is False


async def test_direct_snapshot_url_never_gets_ha_token(make_cfg):
    cfg = make_cfg(
        cameras=[
            {
                "id": "shed",
                "snapshot_url": "http://cam.local/snap.jpg",
                "snapshot_headers": {"X-Cam": "1"},
            }
        ]
    )
    seen: list[httpx.Request] = []
    llm = FakeLLM(lambda body: (200, scene()))
    agent = make_agent(cfg, {"http://cam.local/snap.jpg": jpeg()}, llm, seen)
    assert await agent.scan(cfg.camera("shed")) is not None
    assert "authorization" not in seen[0].headers
    assert seen[0].headers["x-cam"] == "1"


async def test_stop_cancels_in_flight_scan(make_cfg):
    import asyncio

    cfg = make_cfg(cameras=[{"entity_id": "camera.drive", "interval": 5}])
    started = asyncio.Event()

    async def hang(camera):
        started.set()
        await asyncio.sleep(3600)

    llm = FakeLLM(lambda body: (200, scene()))
    agent = make_agent(cfg, {"camera.drive": jpeg()}, llm)
    agent.scan = hang
    loop = asyncio.create_task(agent._camera_loop(cfg.camera("drive")))
    await asyncio.wait_for(started.wait(), 15)
    agent.stop.set()
    await asyncio.wait_for(loop, 2)  # returns promptly instead of after the call

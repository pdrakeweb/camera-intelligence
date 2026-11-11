# Camera Intelligence Agent

A small Python service that looks at your cameras with a vision LLM and
publishes household state to Home Assistant over MQTT:

- **Vehicles**: each household vehicle `home` / `away`, matched against
  reference photos, plus an "all vehicles" rollup and a driveway list
- **Unknown vehicles and guests**: an unmatched vehicle, and one that lingers
- **Visitors**: known visitors matched from their own reference photos
- **Packages**: parcels per drop zone, delivery trucks by livery, last delivery
- **Presence hints** (optional): the Bayesian key/phone/person hints from
  v0.6.3, now computed by the agent

The model can be anything that speaks the OpenAI chat-completions API with
image input: LiteLLM, llama.cpp `llama-server`, vLLM, Ollama, LM Studio,
OpenAI and others.

```
cameras ──HA camera proxy──► agent ──OpenAI-compatible API──► vision model
                               │
                               └──MQTT discovery + retained state──► Home Assistant
```

The agent never needs a custom integration in Home Assistant. Entities come
from MQTT discovery and are grouped under one device, **Camera Intelligence**.

## Requirements

- An MQTT broker that Home Assistant's MQTT integration is connected to. On
  HA OS, the **Mosquitto broker** add-on is all you need.
- A vision-capable model behind an OpenAI-compatible URL.
- Reference photos of each household vehicle (2–3 per vehicle, taken from
  your own cameras when possible).

## Install

### As a Home Assistant add-on (HA OS / Supervised)

1. Settings → Add-ons → Add-on Store → ⋮ → Repositories → add
   `https://github.com/pdrakeweb/camera-intelligence`.
2. Install **Camera Intelligence Agent**. Don't start it yet.
3. Put `camera-intelligence.yaml` and a `gallery/` folder of reference photos
   in the add-on's config folder, `/addon_configs/<id>_camera_intelligence_agent/`.
   It's reachable through the Samba or File editor add-ons, or SSH.
   [`camera-intelligence.example.yaml`](camera-intelligence.example.yaml) is
   a documented starting point.
4. In the add-on's Configuration tab, set `llm_api_key` if your endpoint needs
   one, then start the add-on.

Inside the add-on, leave `homeassistant:` and `mqtt.host` unset. The
Supervisor provides the Home Assistant API and the Mosquitto credentials.

### With Docker (HA Container / Core, or any other box)

```sh
cd agent
cp camera-intelligence.example.yaml config/camera-intelligence.yaml   # then edit
docker compose -f docker-compose.example.yml up -d --build
```

The token in `HA_TOKEN` should belong to a dedicated **non-admin** Home
Assistant user. Camera snapshots and reading the hint entities don't need
admin rights.

### From source

```sh
pip install ./agent
camera-intel-agent -c camera-intelligence.yaml check-config
camera-intel-agent -c camera-intelligence.yaml run
```

## Tune before you deploy

`analyze` classifies one frame and prints the model's raw reply and the
parsed result, without touching MQTT:

```sh
camera-intel-agent -c camera-intelligence.yaml analyze --camera driveway_fluent_2
camera-intel-agent -c camera-intelligence.yaml analyze --camera porch --image test.jpg
```

Use it to choose `gallery_mode`, sharpen vehicle descriptions and set
`min_confidence` before letting the agent drive automations.

## Choosing and configuring a model

| Setting | Notes |
|---|---|
| `gallery_mode: multi_image` | Each reference photo goes in as its own image. Most accurate, but needs a model and server that handle several images per request (e.g. Qwen2.5-VL / Qwen3-VL, Gemma 3, GPT-4o-class). |
| `gallery_mode: contact_sheet` (default) | References are tiled into one labeled image, so each request has 2 images. Works on most vision models. |
| `gallery_mode: text` | Snapshot only; the gallery is the written `description`s. For single-image models. Write specific descriptions: colour, body style, roof rack, wheels, stickers. |
| `structured_output: auto` | Tries `json_schema`, then `json_object`, then prompt-only JSON. It logs the downgrade once and remembers what works. Every reply is validated regardless. |
| `temperature: null`, `token_param: max_completion_tokens` | For OpenAI reasoning models, which reject the defaults. `<think>` blocks from local reasoning models are stripped automatically. |
| `extra_body` | Passed verbatim to the server (e.g. `top_k`, `reasoning_effort`). |

**Cost and load:** each camera is analysed once per `interval` (default
60 s). The change filter skips the model when a frame barely changed, but
still re-analyses at least every `max_skip` seconds. With six cameras that's
up to ~8,600 calls a day before filtering: free on a local GPU, real money on
a hosted API.

**No-guess policy:** the model may answer only with gallery ids or
`unknown`. The agent enforces this anyway. Ids outside the gallery, matches
below `min_confidence`, and a second claim on the same id all become
`unknown`. Delivery vehicles are reported by livery and never as unknown
vehicles.

## Entities

Entity IDs are generated from the device name plus the entity name, e.g.
`sensor.camera_intelligence_sportage`.

| Entity | State | Attributes |
|---|---|---|
| `sensor.camera_intelligence_<vehicle>` | `home` / `away` (unknown until first resolved) | last_seen, last_camera, confidence, presence_hint, away_after_s |
| `sensor.camera_intelligence_all_vehicles` | `home` (all home) / `away` (any away) / unknown | |
| `sensor.camera_intelligence_driveway_vehicles` | count | vehicles (names) |
| `binary_sensor.camera_intelligence_unknown_vehicle` | on / off | count, cameras |
| `binary_sensor.camera_intelligence_guest` | on / off (occupancy) | first_seen, camera, streak |
| `sensor.camera_intelligence_visitors` | known visitors + unknown guest | names, details, breakdown |
| `binary_sensor.camera_intelligence_package` | on while a parcel waits or a truck was just here | count, zones, truck_service, last_delivery |
| `binary_sensor.camera_intelligence_package_<zone>` | on / off (occupancy) | count |
| `sensor.camera_intelligence_last_delivery` | timestamp | |
| `sensor.camera_intelligence_<vehicle>_presence_hints` | 0–100 % | audit |
| `sensor.camera_intelligence_<person>_presence_hints` | 0–100 % | audit |
| `sensor.camera_intelligence_drivers_home` | count | home, away, probabilities |
| `binary_sensor.camera_intelligence_vision` (diagnostic) | connectivity: cameras producing results | per-camera status, errors, latency |
| `sensor.camera_intelligence_last_scan` (diagnostic) | timestamp | |

### Availability and staleness

- If the agent stops or crashes, the broker publishes its last-will
  `offline` message, and **every** entity becomes unavailable.
- If the agent is running but no camera has produced a result for
  `health.stale_after` seconds (cameras down, model down), camera-derived
  entities become unavailable. The hint entities and the Vision diagnostic
  stay available, and Vision reads off.
- A vehicle only goes `away` after it has been unseen for `away_after` **and**
  its cameras completed `min_scans_for_away` scans in that time. An outage
  therefore never reads as "everyone left".
- Every state is a retained MQTT message, so Home Assistant restores all
  entities on restart. The agent keeps its own state in `state.json`.

### Presence hints

With `hints.enabled`, the agent polls the person, phone and key-tracker
entities named in the config every `poll_interval` seconds. It computes the
same Bayesian hints as the v0.6.3 integration: identical weights and priors,
verified on 220k random inputs.

The circularity rule is unchanged: camera results never feed the hints. The
agent uses a vehicle's hint only to scale how long that vehicle must be unseen
before it is declared away. At hint ≥ 0.8 the timeout doubles; at ≤ 0.2 it
halves (`presence.hint_scaling`).

### Recorder

Vehicle attributes and the Vision diagnostic change on most scans. If
database growth matters, exclude the diagnostics:

```yaml
recorder:
  exclude:
    entities:
      - binary_sensor.camera_intelligence_vision
      - sensor.camera_intelligence_last_scan
```

## Configuration reference

See [`camera-intelligence.example.yaml`](camera-intelligence.example.yaml)
(every option, with comments) and
[`examples/household.yaml`](examples/household.yaml) (a full real-world
setup with hints). Any value can come from the environment as `${NAME}` or
`${NAME:-default}`. Paths to reference images are relative to the config
file.

## Troubleshooting

- `camera-intel-agent check-config` validates the file and reports missing
  reference images. A missing image doesn't stop the agent; that entry falls
  back to its written description.
- Logs show one line per analysed frame: vehicles matched, parcels, truck,
  latency and the structured-output mode in use.
- The Vision diagnostic's attributes show per-camera last success, last
  error and latency.

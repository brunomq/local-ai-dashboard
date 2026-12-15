# Local AI Dashboard

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE) [![Last commit](https://img.shields.io/github/last-commit/brunomq/local-ai-dashboard)](https://github.com/brunomq/local-ai-dashboard/commits/master) [![CI](https://github.com/brunomq/local-ai-dashboard/actions/workflows/ci.yml/badge.svg)](https://github.com/brunomq/local-ai-dashboard/actions/workflows/ci.yml) ![Windows](https://img.shields.io/badge/platform-Windows-blue)

> **Windows host required.** The manager probes ports with `netstat -ano` and
> stops processes with `taskkill /F /T`, so the dashboard only runs on Windows.
> Service entries below use example `C:/tools/...` paths — adjust them to your
> own layout.

A small Flask control plane for a machine that runs several heavyweight local AI
services (llama.cpp, image-generation UIs, TTS servers) that cannot all use the GPU
at once. It polls each service's health endpoint, shows live status cards, and
starts/stops services on demand — with an **exclusive-group guard** that refuses to
start a VRAM-hungry service while a sibling is still holding the GPU.

> **Sanitization note:** public copy. Paths in `services.yaml` are illustrative
> examples (`C:/tools/example-...`); adjust your own layout.

![Dashboard screenshot](docs/dashboard.png)

*Screenshot from a local run with the example services: `llama` and `tts-a`
running (green), `tts-b` stopped (red). The two TTS services share a `group:
"tts"` guard — starting one stops the other.*

Known limits and reasoning: [`docs/trade-offs.md`](docs/trade-offs.md).

## Features

- Live status per service (green = HTTP health check responded)
- Start / Stop / Open UI per service, with pending states and toasts
- **VRAM guard:** services tagged with a shared `group` are mutually exclusive —
  starting one stops the others first, and refuses if a sibling won't stop (HTTP 409)
- Filter chips (All / Running / Stopped), text search, keyboard shortcuts (`R`, `/`)
- Offline detection with automatic retry banner
- **Live push updates:** status travels over Server-Sent Events
  (`GET /api/events`, one frame per change + heartbeat), with the old
  polling loop kept as an automatic fallback
- Installable on phones/desktops as a PWA (`manifest.webmanifest` + icons)
- No build step, no external assets — Flask + vanilla JS/CSS

## Architecture

```mermaid
flowchart LR
    subgraph Browser["Browser — vanilla JS, no build step"]
        UI["Status cards · filters · toasts"]
    end
    UI <-->|"GET /api/status (fallback)"| A["Flask app (threaded)"]
    UI <-->|"SSE /api/events"| A
    UI -->|"POST /api/:id/start · /stop"| A
    A --> M["manager.py"]
    M -->|"TCP port probe"| SVC["Local AI services<br/>llama :8001 · TTS A :8002 · TTS B :8003"]
    M -->|"subprocess start / netstat + taskkill"| SVC
    M -.->|"group guard: same `group` = mutually exclusive"| SVC
```

## Quick start (Windows)

```sh
# in a venv, with the requirements installed
pip install -r requirements.txt
python app.py
# -> http://127.0.0.1:8888
```

`run.bat` wraps the same thing on Windows.

## Configuration — `services.yaml`

Everything about services lives here; `app.py`/`manager.py` never hard-code paths.

```yaml
services:
  - id: "llama"
    name: "llama.cpp server (example)"
    cwd: "C:/tools/example-llm"
    start: ["py", "-3", "C:/tools/example-llm/serve.py", "1"]
    health_urls:
      - "http://127.0.0.1:8001/health"
    web_url: "http://127.0.0.1:8001"
    log: "logs/llama.log"

  - id: "tts-a"
    name: "TTS server A (example)"
    group: "tts"            # exclusive group: one member at a time
    cwd: "C:/tools/example-tts-a"
    start: ["C:/tools/example-tts-a/.venv/Scripts/python.exe", "-m", "uvicorn", "app:app", "--port", "8002"]
    health_urls: ["http://127.0.0.1:8002/health"]
    web_url: "http://127.0.0.1:8002/"
```

Fields: `id`, `name`, `cwd`, `start` (argv), optional `stop_native`, `health_urls`
(any responding URL counts as running), `web_url` (the "Open" button), `log`, and
optional `group` (exclusive group).

## How the guard works

`POST /api/<id>/start` on a grouped service calls `manager.free_group()` first:
it stops every other *running* member, verifies they are actually down, and only
then starts the requested service. If a sibling refuses to stop, the API returns
`409` and nothing is started. `tests_guard.py` is an executable test of those
paths — run `python tests_guard.py`.

## Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/` | Dashboard UI |
| GET | `/api/status` | JSON status of every configured service |
| GET | `/api/events` | SSE stream of status snapshots (`?once=1` = single frame) |
| POST | `/api/<id>/start` | Start one service (guard applies for groups) |
| POST | `/api/<id>/stop` | Stop one service |
| GET | `/open/<id>` | Redirect to the service's web UI |

## Layout

```
app.py              Flask routes
manager.py          process start/stop/health probing (subprocess + HTTP)
services.yaml       the only place services are configured
templates/index.html
static/style.css    dark neutral theme, system fonts, no external assets
static/app.js       polling, rendering, filter/search, toasts
tests_guard.py      exclusive-group behaviour tests
run.bat             Windows convenience launcher
```
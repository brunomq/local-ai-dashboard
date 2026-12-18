# Local AI Dashboard

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE) [![Last commit](https://img.shields.io/github/last-commit/brunomq/local-ai-dashboard)](https://github.com/brunomq/local-ai-dashboard/commits/master) [![CI](https://github.com/brunomq/local-ai-dashboard/actions/workflows/ci.yml/badge.svg)](https://github.com/brunomq/local-ai-dashboard/actions/workflows/ci.yml) ![Windows](https://img.shields.io/badge/platform-Windows-blue)

> **Windows host required.** Verified process ownership uses `psutil` on
> Windows and the lifecycle actions are built for detached local processes.
> Service entries in `services.example.yaml` use synthetic `C:/tools/...`
> paths — copy it to your own private configuration and adjust them.

A small Flask control plane for a machine that runs several heavyweight local AI
services (llama.cpp, image-generation UIs, TTS servers) that cannot all use the GPU
at once. It polls each service's health endpoint, shows live status cards, and
starts/stops services on demand — with an **exclusive-group guard** that refuses to
start a VRAM-hungry service while a sibling is still holding the GPU.

> **Sanitization note:** public copy. `services.example.yaml` uses illustrative
> paths (`C:/tools/example-...`) and test fixtures are synthetic.

![Dashboard screenshot](docs/dashboard.png)

Known limits and reasoning: [`docs/trade-offs.md`](docs/trade-offs.md).

## Features

- Live status per service with structured lifecycle state
  (`stopped`, `starting`, `loading`, `ready`, `unhealthy`, `stopping`, `failed`, `unknown`)
- Verified process ownership (`managed`, `external`, `unknown`) — only processes
  this dashboard launched and can re-verify are stoppable
- **VRAM guard:** services tagged with a shared `group` are mutually exclusive —
  starting one stops the verified siblings first, and refuses with HTTP 409 if a
  sibling won't stop or its ownership cannot be verified
- Shared endpoint model identity: services that share one listener declare
  explicit `aliases`, and the dashboard matches `/v1/models` once per cycle so
  only the active model card is shown ready
- Start / Stop / Open UI per service, with pending states, safe reason hints and toasts
- Filter chips (All / Running / Stopped), text search, keyboard shortcuts (`R`, `/`)
- Offline detection with automatic retry banner
- **Live push updates:** status travels over Server-Sent Events
  (`GET /api/events`, one frame per change + heartbeat with `check_time`), with
  polling kept as an automatic fallback and SSE reconnect with backoff
- Installable on phones/desktops as a PWA (`manifest.webmanifest` + icons)
- No build step, no external assets — Flask + vanilla JS/CSS

## Architecture

![Browser commands go to Flask. Status streams back over SSE with polling fallback. The manager enforces mutual exclusion for the two TTS services.](docs/architecture/services.svg)

One monitor thread per dashboard process produces status snapshots and
reservation updates; HTTP handlers and SSE tabs read the same snapshot, so open
tabs never multiply probes.

Readiness is HTTP-based: TCP reachability is only a first filter, and the configured HTTP check (or explicit `readiness` plan) decides whether a service is ready. Services sharing a listener declare explicit `aliases`; one bounded `/v1/models` request per endpoint resolves which card owns that endpoint, never guessing from names, list order or port numbers. Destructive actions apply only to processes launched by this dashboard that can be re-verified by PID, creation time, executable and descendants; unmatched listeners stay external.

## Quick start (Windows)

```sh
# dedicated dashboard venv (never activated globally)
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy services.example.yaml services.local.yaml   # then edit it
.\.venv\Scripts\python.exe app.py
# -> http://127.0.0.1:8888
```

`run.bat` wraps the same thing: it reuses `.venv`, installs dependencies only
when missing, launches `app.py` with the venv's `python.exe` and opens the URL.
The server binds loopback only, with `debug=False`, `use_reloader=False` and
`threaded=True`.

The copied `services.local.yaml` is your own private, ignored configuration; edit it for your host and never commit it.

Read-only example mode (no private config needed):

```sh
.\.venv\Scripts\python.exe app.py --example
```

Example mode shows the cards but rejects Start/Stop with HTTP 403 and
`reason: "read-only"`.

## Configuration

Configuration is resolved relative to `app.py`:

| File | Role |
| --- | --- |
| `services.local.yaml` | preferred private configuration |
| `services.yaml` | legacy private configuration (still supported) |
| `services.example.yaml` | sanitized example, only via explicit `--example` |
| `services.identity.local.yaml` | optional LOCAL-only identity/readiness/icon sidecar |

Migration note: if you customized the previously tracked `services.yaml`, preserve that content privately in your own ignored `services.yaml` (or rename it to `services.local.yaml`) before updating. The repository now ships only `services.example.yaml`, and private configuration must never be committed.

Rules:

- If both `services.local.yaml` and `services.yaml` exist the dashboard reports
  an ambiguity error. It never silently falls back to the example file.
- An invalid configuration fails clearly at startup (exit code 2).
- The optional LOCAL-only `services.identity.local.yaml` sidecar is keyed by
  service id and may only set `aliases`, `readiness`, `icon` and
  `startup_timeout_seconds`. Unknown ids and ambiguous aliases
  are rejected; it never replaces the base services list.
- Validation checks unique safe ids, group names, intervals, http(s) URL types,
  argv arrays, log paths and overlapping endpoints **without executing any
  command**.

Every service lives in the selected config; `app.py`/`manager.py` never
hard-code paths.

```yaml
dashboard:
  host: "127.0.0.1"            # loopback only
  port: 8888
  poll_seconds: 5
  startup_timeout_seconds: 90   # optional; default 90, per-service override below
  stop_timeout_seconds: 10     # optional

services:
  - id: "llama"
    name: "llama.cpp server (example)"
    group: "llm"               # optional exclusive group
    cwd: "C:/tools/example-llm"
    start: ["py", "-3", "C:/tools/example-llm/serve.py", "1"]
    stop_native: ["py", "-3", "C:/tools/example-llm/serve.py", "stop"]
    aliases: ["example-model-a"]   # required when an endpoint is shared
    health_urls:
      - "http://127.0.0.1:8001/health"
    web_url: "http://127.0.0.1:8001"
    log: "logs/llama.log"
```

Fields: `id`, `name`, `cwd`, `start` (argv), optional `stop_native` (argv),
`health_urls`, `web_url` (navigation; also used as the legacy check only when no
`health_urls` exist), `log`, optional `group`, optional `aliases`, optional
`readiness`, and optional per-service `startup_timeout_seconds`.

### Readiness

- TCP reachability is probed first (short parallel probes), then bounded HTTP
  GETs for the configured checks. Ready requires a successful configured HTTP
  response (2xx/3xx by default or a stricter `expect_status`). Timeouts and 5xx
  never become ready via TCP.
- For legacy `health_urls`, every configured URL is an alternate endpoint: any
  configured check that answers successfully counts. `web_url` is navigation
  only when `health_urls` exist (it is the legacy fallback check otherwise).
- Shared endpoint model cards additionally require the explicit alias match via
  `/v1/models`; a generic root page alone never makes a shared model ready. A
  per-service `readiness` block is the explicit choice for atypical services:

```yaml
readiness:
  url: "http://127.0.0.1:8001/health"
  method: "GET"
  expect_status: 200
  contains: "ok"          # optional
  json_equals:            # optional: {"path": "status", "value": "ok"}
    path: "status"
    value: "ok"
  timeout: 2.0
```

### Shared endpoint identity

When two or more services point at the same host:port, configuration requires
each of them to declare unique `aliases`. Each observation cycle fetches
`/v1/models` once for that endpoint and compares `data[].id` against the
aliases using documented normalisation only: lowercase, basename (drop any
directory prefix), drop a trailing `.gguf`/`.bin`, and treat `_`/`-` as
equivalent. Nothing is guessed from card names, list order or port numbers.

- A unique match identifies exactly one service; only that card can be ready.
- Zero, ambiguous, malformed or unavailable matches leave identity unknown and
  block conflicting starts and stops.
- A verified managed launch may show `loading` for its own service during
  startup, but still never produces two ready cards for one listener.

## Lifecycle and ownership

`POST /api/<id>/start` and `POST /api/<id>/stop` return JSON with `ok`/`msg`
(plus `stopped_by_guard` on accepted guarded switches). Unknown ids return 404,
conflicting actions 409, missing launch paths/commands 400, read-only example
mode 403 and failed spawns 500 with a safe reason.

- Start and stop for a group are serialized by a per-group lock. A reservation
  is visible to a second request immediately, siblings are stopped and verified
  before the target is spawned, and model loading never happens inside the HTTP
  request: accepted starts return `starting` (HTTP 200) and the monitor resolves
  the state.
- A durable pending-launch record (`state/pending/<id>.json`, atomic JSON with
  launch id, service id, group key, argv+cwd fingerprint, phase and wall-clock
  start/deadline) is persisted before any sibling stop or spawn. On restart,
  pending reservations are restored before the first snapshot/action and
  reconciled against ownership only by matching the same process identity. A
  corrupt/damaged record or intent-only record never authorizes a launch or a
  kill; the affected group stays blocked.
- If ownership persistence fails after spawn, the handle and pending launch are
  kept, the group stays held, and a partial failure (`ownership-save-failed`)
  is returned. Later observations retry persistence only for the same verified
  identity. A wrapper/launcher exiting alone never proves failure: unresolved
  ancestry is exposed as `launcher-exited-unverified` and stays protected past
  the startup timeout. Detached unverified listeners are never adopted or
  killed.
- `startup_timeout_seconds` defaults to 90 s, can be set per dashboard or per
  service, and is overridable in `services.identity.local.yaml` (precedence:
  sidecar > service > explicit dashboard > default 90). The loading budget
  starts at dispatch (after sibling stops, persisted before spawn). A timeout
  is only a warning (`startup-timeout`); it never releases the group or permits
  a conflicting launch.
- Launch validation checks cwd, `argv[0]`, and unambiguous launcher scripts
  (`cmd /c file.bat|.cmd`, `py -3 file.py`, `python.exe file.py`); a missing
  script returns `script-missing` before any sibling is stopped.
- Recovery for an unresolved launch (`launcher-exited-unverified`,
  `ownership-save-failed`, damaged state, etc.) is explicit:
  `python app.py --pending` lists pending launches (read-only), and
  `python app.py --resolve-launch <id> --confirm-shutdown` clears the record
  only after the operator independently verifies complete shutdown. Resolution
  reads any pending process identity from disk even when no ownership record
  exists; a live matching process, surviving child, denied lookup, incomplete
  identity, open endpoint, changed record or unreadable file refuses cleanup.
  The dashboard and `--resolve-launch` share a runtime-scoped OS lock
  (`state/dashboard.lock`), held for the server lifetime or the resolution
  operation, so manual resolution requires the dashboard for that runtime to be
  offline. There is no blanket force-stop button.
- Configuration mismatch protection: the current launch `argv` + `cwd`
  fingerprint is compared with any saved pending and ownership fingerprints on
  every observation and before managed actions. If they differ while the old
  launch is live or uncertain, the affected group reports
  `configuration-changed` with controls disabled (no ready/managed claim, no
  stop/kill/spawn) and unrelated groups keep working. A conclusively stale
  mismatched record with no surviving process or endpoint can be cleared through
  the guarded recovery path. To recover, either restore the previous command
  and `cwd` (the original service becomes manageable again) or verify the old
  launch has fully exited, stop the dashboard, and run the guarded
  `--resolve-launch <id> --confirm-shutdown` command before starting under the
  new configuration. Missing or malformed fingerprints never authorize
  termination.
- Ownership records live under `state/ownership/<id>.json` (atomic JSON, old
  integer `.pid` files are never read for termination). They record the service
  id, PID, process creation time, executable and verified descendants, plus an
  argv+cwd fingerprint — never raw command lines or arguments.
- On every stop, ownership is revalidated immediately before each action,
  including the native stop command. Native stops shared by more than one
  configured service are skipped because their scope cannot be verified. Then
  only verified owned processes are terminated, and process exit plus endpoint
  release are checked.
- External services (started outside the dashboard) are visible but have
  destructive controls disabled. An unmatched listener is never adopted or
  killed; there is no "kill whatever listens" fallback.

## How the guard works

`POST /api/<id>/start` on a grouped service refreshes observations under the
group lock, refuses if the group is reserved, validates the target command and
paths **before** stopping siblings, stops each verified running sibling, waits
for its exit and endpoint release, then spawns the target under a reservation.
If a sibling refuses to stop or its ownership is unknown, the API returns
`409` and nothing is started. `tests_guard.py` is an executable test entry
point for those paths — run `python tests_guard.py`.

## Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/` | Dashboard UI |
| GET | `/api/status` | Latest status snapshot (JSON, includes `check_time`) |
| GET | `/api/events` | SSE stream of status snapshots + heartbeats (`?once=1` = single frame) |
| POST | `/api/<id>/start` | Start one service (guard applies for groups) |
| POST | `/api/<id>/stop` | Stop one verified managed service |
| GET | `/open/<id>` | Redirect to the service's web UI when it is ready |

Status entries keep `id`, `name`, `web_url`, `group`, `running`, and add
`state`, `ownership` (`managed`/`external`/`unknown`), `can_start`, `can_stop`
and a short safe `reason`. Reasons never contain raw config, paths, command
lines, exception traces or probe bodies.

## Tests

```sh
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p "test_*.py" -v
.\.venv\Scripts\python.exe -B tests_guard.py
node --check static/app.js
```

All fixtures and tests use synthetic services and fake process/network/time
backends. The Windows integration test spawns disposable local processes on
ephemeral loopback ports (a batch wrapper with spaces in its path, `py -3` and
an absolute Python interpreter) and is skipped on other platforms. CI runs the
suite on Windows and Ubuntu; mocks are used on both.

## Layout

```
app.py              Flask app factory + CLI entry point (no import side effects)
config.py           configuration selection, validation and identity sidecar
manager.py          observations, identity, coordinator, verified stop/start
ownership.py        psutil backend + atomic ownership/pending records, runtime OS lock
monitor.py          single monitor loop + snapshot sequence for status/SSE
services.example.yaml  sanitized example configuration (read-only via --example)
templates/index.html
static/style.css    dark neutral theme, system fonts, no external assets
static/app.js       contiguous state rendering, filtering, actions, SSE fallback
tests/              synthetic unit + SSE + Windows integration tests
tests_guard.py      guard behaviour test entry point
run.bat             Windows launcher (dedicated .venv, direct python.exe)
```

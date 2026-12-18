# Trade-offs and limitations

What the dashboard does not do, and what it depends on.

## Windows first

Process verification and termination use `psutil` on Windows, where the
dashboard detaches children and finds verified descendants. TCP/HTTP probes,
configuration validation and the test suite are portable (CI runs mocks on
Ubuntu too), but the Windows integration test is skipped elsewhere. There is no
Linux/macOS process backend yet.

## No authentication

It binds `127.0.0.1` by default (loopback hosts only are accepted in
configuration) and has no login. Keep it on loopback or a private network such
as a tailnet; there is no CSRF token either, which is only safe under the
loopback assumption.

It runs the Flask dev server in threaded mode with `debug=False` and
`use_reloader=False` (one controller process, no second process holding the
port). For one local user that is enough; a real deployment would use waitress
or gunicorn. Start and stop run the configured argv arrays with the dashboard
user's privileges, so the selected private configuration is trusted config.

## What "running" and "ready" mean

Status is a structured lifecycle:

| state | meaning |
| --- | --- |
| `stopped` | no listener and no verified managed process |
| `starting` | accepted start / reservation, listener not reachable yet |
| `loading` | listener or process exists, configured readiness not confirmed yet |
| `ready` | configured readiness check succeeded (and shared identity matched, if applicable) |
| `unhealthy` | active service but readiness failed (HTTP 4xx/5xx, timeout, not listening) |
| `stopping` | a verified stop is in progress |
| `failed` | confirmed failed launch/exit (recorded reason such as `exit-code-1`) |
| `unknown` | occupancy/identity/ownership cannot be determined (blocks conflicts) |

`running` is true for known active states (`starting`, `loading`, `ready`,
`unhealthy`, `stopping`). HTTP 5xx or a timeout never becomes ready via TCP.
For shared endpoints the `/v1/models` alias match is required, so one listener
never shows two ready cards.

## Ownership is verified, not assumed

The dashboard only stops processes it can re-verify from its own atomic records
(PID + creation time + executable + tracked descendants). It no longer adopts a
listener by port and never kills "whatever holds the port". External services
are viewable with controls disabled. Legacy integer `.pid` files are ignored
for termination.

Pending launches are recorded separately under `state/pending/<id>.json` before
any stop/spawn, so a restart cannot forget an in-flight group reservation. The
pending record stores only a launch id, ids/group key, argv+cwd fingerprint,
phase and wall-clock start/deadline — no raw argv or probe bodies. Ownership
persistence failures keep the group blocked and retry only the same verified
identity. Damaged/corrupt state files never authorize a kill. Restart recovery
preserves old ownership-only records: verified ready services remain managed,
while a verified-but-unready process without trustworthy completion evidence is
protected from automatic sibling replacement (an explicit stop remains
available).

Limits: if a wrapper launches a child that is never observable while the
wrapper is alive, that child cannot be verified and therefore cannot be
stopped by the dashboard. Such a launch stays blocked as
`launcher-exited-unverified`; if a recorded descendant is inaccessible or a
native stop command is shared by multiple services, shutdown is reported as
incomplete (`409`) and records are preserved. Recovery is explicit
(`--pending` / `--resolve-launch <id> --confirm-shutdown`) after independent
verification of complete shutdown; there is no silent unlock or blanket
force-stop. Manual resolution and the dashboard server share a runtime-scoped
OS lock, so resolution is refused while the dashboard for that runtime is
running. Windows Job Objects are not used, so closing the dashboard never
kills managed services.

Changing a service's launch `argv` or `cwd` produces a
`configuration-changed` block while the previous launch may still be alive or
uncertain. The old ownership/pending fingerprints are intentionally preserved
rather than rewritten to match; restore the previous command/cwd to manage the
original service, or verify complete shutdown and use the guarded cleanup path
before launching under the new configuration. A conclusively stale record with
no surviving process or endpoint does not block reconfiguration permanently.
Missing or malformed fingerprints never authorize termination.

## The guard is still a convention

Services with the same `group` are treated as mutually exclusive only inside
this dashboard. Starting a sibling from a terminal bypasses the guard entirely,
and the dashboard never asks the GPU how much memory is free; the `group`
fields are the only source of truth.

A successful stop means verified processes exited and the service's endpoints
stopped answering — not that the driver has released the VRAM. A start accepted
with `200` means "starting", not "ready"; the monitor resolves readiness, and a
slow start keeps its group reserved until ready, confirmed direct exit, or an
explicit operator resolution. A startup timeout is a warning, never permission
to launch a sibling.

## Shared endpoints

`/v1/models` is fetched once per shared endpoint per observation cycle and
compared only against explicit unique aliases using documented normalisation
(case, basename, `.gguf`/`.bin` suffix, `_`/`-`). This is deliberately strict:
unknown or ambiguous model ids leave every card unknown and block conflicting
actions rather than guessing.

## No history, no metrics

You see current state only. There is no up/down timeline, no metrics, no log
viewer in the UI; service output goes to `logs/<id>.log`. There is one monitor
loop per dashboard process; SSE clients share its snapshots and receive
heartbeats with `check_time`. The stream sends `X-Accel-Buffering: no`, so a
reverse proxy would still need buffering off and sane timeouts. Clients with
no `EventSource` fall back to polling, and stale streams are dropped with
backoff reconnect.

## One host, one file, one user

One selected private configuration file, one dashboard process, one machine.
No remote agents, no discovery, no clustering. The PWA manifest makes the page
installable, but there is no service worker, so it is a shell without offline
mode: if the server is gone, the page shows the offline banner.

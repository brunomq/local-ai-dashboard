# Trade-offs and limitations

What the dashboard does not do, and what it depends on.

## Windows only

`manager.py` finds the process behind a port with `netstat -ano` and kills it
with `taskkill /F /T`. That was the right call for the original host, a Windows
machine with WSL, and it means Linux and macOS are unsupported. A port would
mean replacing those two calls (`ss` and `lsof`, then signals) and re-testing
process adoption; the HTTP health layer is already portable.

## No authentication

It binds `127.0.0.1` by default and has no login. Change `host` and you have
exposed a control panel that starts and stops processes, so keep it on loopback
or a private network such as a tailnet. There is no CSRF token either; that is
fine only under the loopback assumption.

It runs the Flask dev server in threaded mode. For one local user that is
enough; a real deployment would use waitress or gunicorn. Start and stop run the
configured command lines with the dashboard user's privileges, so
`services.yaml` is trusted config.

## What "running" means

Status comes from a TCP connect to each service port. It is cheap and good
enough for "the process is up", but a listener that is unhealthy still shows as
running: the dashboard does not parse `/health` or know whether a model finished
loading.

If a service crashes after starting, the card flips to stopped on the next poll.
There is no auto-restart or supervisor; that is deliberate because the VRAM
guard comes first.

When the dashboard stops a service it adopted (one that was started elsewhere
and shows up via its port), it kills whatever holds the port. Correct on a
single-purpose host, dangerous on a shared machine.

## The guard is a convention

Services with the same `group` are treated as mutually exclusive only inside
this dashboard. Starting a sibling from a terminal bypasses the guard entirely,
and the dashboard never asks the GPU how much memory is free; the `group` fields
in `services.yaml` are the only source of truth.

Before it starts a grouped service, the dashboard stops its siblings and polls
for up to about five seconds. If a sibling still answers, it refuses with HTTP
409 rather than overcommit. "Stopped" here means the port closed, not that the
driver has released the VRAM.

## No history, no metrics

You see current state only. There is no up/down timeline, no metrics, no log
viewer in the UI; service output goes to `logs/<id>.log`. Each open tab holds one
long-lived SSE connection to the dev server, so behind a reverse proxy you would
need buffering off (the response already sends `X-Accel-Buffering: no`) and sane
proxy timeouts.

## One host, one file, one user

One services file, one dashboard instance, one machine. No remote agents, no
discovery, no clustering. The PWA manifest makes the page installable, but there
is no service worker, so it is a shell without offline mode: if the server is
gone, the page shows the offline banner.

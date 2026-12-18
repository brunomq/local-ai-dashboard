"""Local AI Dashboard — Flask app factory and command-line entry point.

Importing this module has no side effects: it does not load configuration,
probe ports, write state or start a monitor.  ``create_app()`` wires explicit
configuration, manager, backends and runtime directory together; running
``python app.py`` loads the selected configuration file and starts the server.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from flask import Flask, Response, jsonify, redirect, render_template, request

from config import ConfigError, load_config, load_config_file
from ownership import RuntimeLock


def create_app(
    config: dict | None = None,
    *,
    config_path=None,
    root=None,
    example: bool = False,
    manager=None,
    runtime_dir=None,
    backend=None,
    prober=None,
    clock=None,
    poll_seconds: float | None = None,
    start_monitor: bool = True,
) -> Flask:
    """Build a dashboard app around explicit config/manager/runtime dir."""
    from manager import Controller
    from monitor import Monitor

    root = Path(root) if root is not None else Path(__file__).resolve().parent
    if config is None:
        if config_path is not None:
            config = load_config_file(
                config_path, root=root, example_mode=example, sidecar=not example
            )
        else:
            config = load_config(root, example=example)

    controller = manager or Controller(
        config,
        root=root,
        runtime_dir=runtime_dir or root / "state",
        backend=backend,
        prober=prober,
        clock=clock,
    )
    monitor = Monitor(
        controller,
        poll_seconds if poll_seconds is not None else config["dashboard"]["poll_seconds"],
        clock=getattr(controller, "clock", clock),
    )
    controller.on_change = monitor.wake

    app = Flask(__name__, template_folder=str(root / "templates"), static_folder=str(root / "static"))
    app.extensions["dashboard"] = SimpleNamespace(
        controller=controller, monitor=monitor, config=config
    )

    def _snapshot():
        return monitor.snapshot()

    @app.get("/")
    def index():
        return render_template(
            "index.html", poll_seconds=config["dashboard"].get("poll_seconds", 5)
        )

    @app.get("/api/status")
    def api_status():
        return jsonify(_snapshot())

    @app.get("/api/events")
    def api_events():
        once = request.args.get("once") == "1"
        poll = monitor.poll_seconds

        if once:
            snap = _snapshot()
            def once_stream():
                yield "retry: 3000\n\n"
                yield f"data: {json.dumps(snap)}\n\n"
            return Response(
                once_stream(),
                mimetype="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        def stream():
            yield "retry: 3000\n\n"
            last_seq = -1
            while True:
                seq, snap = monitor.wait_change(last_seq, poll)
                if snap is None:
                    time.sleep(poll)
                    continue
                if seq != last_seq:
                    yield f"data: {json.dumps(snap)}\n\n"
                    last_seq = seq
                else:
                    heartbeat = {
                        "check_time": snap.get("check_time"),
                        "server_time": round(time.time(), 3),
                    }
                    yield f"event: heartbeat\ndata: {json.dumps(heartbeat)}\n\n"

        return Response(
            stream(),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/<sid>/start")
    def api_start(sid: str):
        try:
            code, payload = controller.request_start(sid)
        except Exception:
            code, payload = 500, {
                "ok": False,
                "msg": "internal error while starting service",
                "reason": "internal-error",
            }
        return jsonify(payload), code

    @app.post("/api/<sid>/stop")
    def api_stop(sid: str):
        try:
            code, payload = controller.request_stop(sid)
        except Exception:
            code, payload = 500, {
                "ok": False,
                "stopped": False,
                "msg": "internal error while stopping service",
                "reason": "internal-error",
            }
        return jsonify(payload), code

    @app.get("/open/<sid>")
    def open_service(sid: str):
        svc = controller.services.get(sid)
        if not svc:
            return jsonify({"ok": False, "msg": f"unknown service {sid}"}), 404
        snap = _snapshot()
        current = next((s for s in snap["services"] if s["id"] == sid), None)
        if current is None or current.get("state") != "ready":
            return jsonify({"ok": False, "msg": "service is not ready", "reason": "not-ready"}), 409
        return redirect(svc.get("web_url") or "/")

    if start_monitor:
        monitor.start()
    return app


def run_resolution(
    config: dict,
    root,
    service_id: str,
    confirm_shutdown: bool = False,
    *,
    runtime_dir=None,
) -> tuple[bool, str]:
    """Resolve a pending launch under the runtime-scoped OS lock.

    Acquires the lock before reading mutable runtime state.  The dashboard
    server holds the same lock for its lifetime, so manual resolution is only
    possible while the dashboard for that runtime is offline.
    """
    root = Path(root)
    runtime = Path(runtime_dir) if runtime_dir is not None else root / "state"
    lock = RuntimeLock(runtime)
    if not lock.acquire():
        return False, "dashboard-running"
    try:
        from manager import Controller

        controller = Controller(config, root=root, runtime_dir=runtime)
        return controller.resolve_unresolved_launch(
            service_id, confirm_shutdown=confirm_shutdown
        )
    finally:
        lock.release()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Local AI Dashboard")
    parser.add_argument(
        "--example",
        action="store_true",
        help="run with the read-only services.example.yaml configuration",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="explicit private configuration file (services.local.yaml or services.yaml)",
    )
    parser.add_argument(
        "--pending",
        action="store_true",
        help="list unresolved pending launches (no server started)",
    )
    parser.add_argument(
        "--resolve-launch",
        metavar="SERVICE_ID",
        default=None,
        help="clear an unresolved launch record after independent shutdown verification",
    )
    parser.add_argument(
        "--confirm-shutdown",
        action="store_true",
        help="required with --resolve-launch after independently verifying shutdown",
    )
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parent
    try:
        if args.config:
            if args.example:
                raise ConfigError("choose either --example or --config, not both")
            config = load_config_file(Path(args.config), root=root, example_mode=False, sidecar=True)
        else:
            config = load_config(root, example=args.example)
    except ConfigError as exc:
        print(f"Local AI Dashboard configuration error: {exc}", file=sys.stderr)
        print(
            "Setup: copy services.example.yaml to services.local.yaml, edit it for this host, "
            "or run `python app.py --example` for the read-only example.",
            file=sys.stderr,
        )
        return 2

    if args.pending:
        from manager import Controller

        controller = Controller(config, root=root, runtime_dir=root / "state")
        items = controller.pending_launches()
        if not items:
            print("no pending launches")
        for item in items:
            print(
                f"{item['service_id']}: phase={item['phase']} reason={item['reason'] or '-'}"
            )
        return 0
    if args.resolve_launch:
        ok, reason = run_resolution(
            config, root, args.resolve_launch, confirm_shutdown=args.confirm_shutdown
        )
        print("resolved" if ok else f"refused: {reason}")
        return 0 if ok else 1

    lock = RuntimeLock(root / "state")
    if not lock.acquire():
        print(
            "Local AI Dashboard: runtime is already in use by a running dashboard or manual recovery",
            file=sys.stderr,
        )
        return 3
    try:
        app = create_app(config=config, root=root, start_monitor=True)
        dash = config["dashboard"]
        app.run(
            host=dash["host"],
            port=int(dash["port"]),
            debug=False,
            use_reloader=False,
            threaded=True,
        )
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())

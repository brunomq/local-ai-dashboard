"""Local AI Dashboard — Flask app. All service facts come from services.yaml."""
from __future__ import annotations
import json
import time
from pathlib import Path
import yaml
from flask import Flask, Response, jsonify, render_template, redirect, request, stream_with_context
import manager
ROOT = Path(__file__).resolve().parent
CONFIG = yaml.safe_load(open(ROOT / "services.yaml", encoding="utf-8"))
SERVICES = {s["id"]: s for s in CONFIG["services"]}
app = Flask(__name__)
def status_payload() -> dict:
    states = manager.check_all(list(SERVICES.values()))
    out = []
    for sid, svc in SERVICES.items():
        out.append({"id": sid, "name": svc["name"], "running": states.get(sid, False), "web_url": svc.get("web_url", ""), "group": svc.get("group", "")})
    return {"services": out}
@app.get("/")
def index():
    return render_template("index.html", poll_seconds=CONFIG["dashboard"].get("poll_seconds", 5))
@app.get("/api/status")
def api_status():
    return jsonify(status_payload())
@app.get("/api/events")
def api_events():
    """Server-Sent Events stream of status snapshots.

    Emits a full status frame only when something changed (plus a `: ping`
    heartbeat each poll interval). ``?once=1`` sends a single frame and
    closes — handy for tests and debugging.
    """
    poll = int(CONFIG["dashboard"].get("poll_seconds", 5))
    once = request.args.get("once") == "1"
    @stream_with_context
    def stream():
        last = None
        yield "retry: 3000\n\n"
        while True:
            data = json.dumps(status_payload())
            if data != last:
                yield f"data: {data}\n\n"
                last = data
            else:
                yield ": ping\n\n"
            if once:
                break
            time.sleep(poll)
    return Response(stream(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
@app.post("/api/<sid>/start")
def api_start(sid: str):
    svc = SERVICES.get(sid)
    if not svc:
        return jsonify({"ok": False, "msg": f"unknown service {sid}"}), 404
    # Exclusive group (GPU-heavy TTS): one member at a time. Free the VRAM first.
    guard = {"stopped": [], "blocked": []}
    if not manager.check_running(svc):
        guard = manager.free_group(svc, SERVICES)
        if guard["blocked"]:
            return jsonify({"ok": False, "msg": f"VRAM guard: {', '.join(guard['blocked'])} still running after stop — not starting {sid}"}), 409
    result = manager.start_service(svc)
    if guard["stopped"]:
        result["stopped_by_guard"] = guard["stopped"]
        result["msg"] = f"{result.get('msg', 'started')} · guard stopped {', '.join(guard['stopped'])} ({svc.get('group')}: one at a time)"
    return jsonify(result)
@app.post("/api/<sid>/stop")
def api_stop(sid: str):
    svc = SERVICES.get(sid)
    if not svc:
        return jsonify({"ok": False, "msg": f"unknown service {sid}"}), 404
    return jsonify(manager.stop_service(svc))
@app.get("/open/<sid>")
def open_service(sid: str):
    svc = SERVICES.get(sid)
    if not svc:
        return f"unknown service {sid}", 404
    return redirect(svc.get("web_url", "/"))
if __name__ == "__main__":
    # threaded: the /api/events SSE stream holds one connection open while
    # polling and start/stop calls use others.
    app.run(host=CONFIG["dashboard"].get("host", "127.0.0.1"), port=int(CONFIG["dashboard"].get("port", 8888)), debug=True, threaded=True)

"""Guard logic test: exclusive-group start behaviour, no real services touched."""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import manager  # noqa: E402
import app as dash  # noqa: E402

c = dash.app.test_client()


def state(running_ids):
    return mock.patch.object(manager, "check_running", side_effect=lambda s: s["id"] in running_ids)


print("groups:", {s["id"]: s.get("group") for s in dash.SERVICES.values() if s.get("group")})

# 1. start tts-b while tts-a runs -> guard stops tts-a, then starts
with state({"tts-a"}), mock.patch.object(
    manager, "stop_service", return_value={"ok": True, "stopped": True, "msg": "stopped"}
) as stop, mock.patch.object(
    manager, "start_service", return_value={"ok": True, "msg": "started (pid 999)"}
) as start:
    r = c.post("/api/tts-b/start")
    body = r.get_json()
    print("1 guard-stops:", r.status_code, body)
    assert r.status_code == 200
    assert body["stopped_by_guard"] == ["tts-a"], body
    assert "guard stopped tts-a" in body["msg"]
    assert stop.call_count == 1 and start.call_count == 1

# 2. sibling refuses to stop -> 409, never start
with state({"tts-a"}), mock.patch.object(
    manager, "stop_service", return_value={"ok": False, "stopped": False, "msg": "STILL RUNNING"}
), mock.patch.object(manager, "start_service") as start:
    r = c.post("/api/tts-b/start")
    print("2 blocked:", r.status_code, r.get_json())
    assert r.status_code == 409
    assert start.call_count == 0

# 3. nothing else running -> plain start, no guard
with state(set()), mock.patch.object(manager, "start_service", return_value={"ok": True, "msg": "started"}) as start:
    r = c.post("/api/tts-b/start")
    print("3 no-conflict:", r.status_code, r.get_json())
    assert r.status_code == 200 and "stopped_by_guard" not in r.get_json()

# 4. non-grouped service never triggers the guard
with state({"tts-b"}), mock.patch.object(manager, "start_service", return_value={"ok": True, "msg": "started"}), mock.patch.object(
    manager, "stop_service"
) as stop:
    r = c.post("/api/llama/start")
    print("4 ungrouped:", r.status_code, r.get_json())
    assert stop.call_count == 0

# 5. already running -> adopt, no guard stop
with state({"tts-b"}), mock.patch.object(manager, "start_service", return_value={"ok": True, "msg": "already running"}), mock.patch.object(
    manager, "stop_service"
) as stop:
    r = c.post("/api/tts-b/start")
    print("5 already-up:", r.status_code, r.get_json())
    assert stop.call_count == 0

# 6. status carries the group + unknown id still 404
print("6 status:", {s["id"]: s["group"] for s in c.get("/api/status").get_json()["services"]})
assert c.post("/api/nope/start").status_code == 404

# 7. SSE snapshot (?once=1) emits one well-formed event frame
with mock.patch.object(
    manager, "check_all", return_value={"llama": True, "tts-a": False, "tts-b": True}
):
    r = c.get("/api/events?once=1")
    assert r.status_code == 200
    assert "text/event-stream" in r.content_type
    body = r.get_data(as_text=True)
    assert body.startswith("retry: 3000\n\n")
    assert '"id": "llama"' in body or '"id":"llama"' in body
    assert '"running": true' in body or '"running":true' in body
print("7 sse-once: 200, one frame")
print("ALL GUARD TESTS PASSED")

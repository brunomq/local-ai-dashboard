"""Ported guard scenarios on synthetic fixtures (no real processes/network)."""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fakes import (  # noqa: E402
    GPU_A_PORT,
    GPU_B_PORT,
    SOLO_PORT,
    get_services,
    make_app,
    refresh,
    start_and_ready,
)


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.app, self.backend, self.prober, self.clock, self.tmp = make_app()
        self.addCleanup(self.tmp.cleanup)
        self.client = self.app.test_client()

    def test_guard_stops_running_sibling(self):
        pid_a, _ = start_and_ready(self.app, self.backend, self.prober, "gpu-a", GPU_A_PORT)
        services = get_services(self.app)
        self.assertEqual(services["gpu-a"]["state"], "ready")
        self.assertEqual(services["gpu-a"]["ownership"], "managed")

        resp = self.client.post("/api/gpu-b/start")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200, body)
        self.assertEqual(body["stopped_by_guard"], ["gpu-a"])
        self.assertIn("guard stopped gpu-a", body["msg"])
        self.assertEqual(len(self.backend.spawn_calls), 2)
        self.assertIn(pid_a, self.backend.kill_calls)
        self.assertFalse(self.backend.procs[pid_a].alive)

        # Simulate gpu-b becoming ready.
        pid_b = sorted(p.pid for p in self.backend.procs.values() if p.alive)[-1]
        self.backend.bind_port(pid_b, GPU_B_PORT)
        self.prober.set_tcp(GPU_B_PORT, True)
        self.prober.set_http(f"http://127.0.0.1:{GPU_B_PORT}/health", 200, "ok")
        refresh(self.app)
        after = get_services(self.app)
        self.assertEqual(after["gpu-b"]["state"], "ready")
        self.assertEqual(after["gpu-a"]["state"], "stopped")
        self.assertFalse(after["gpu-a"]["running"])

    def test_blocked_sibling_never_starts_replacement(self):
        pid_a, _ = start_and_ready(self.app, self.backend, self.prober, "gpu-a", GPU_A_PORT)
        # Sibling survives termination attempts.
        self.backend.procs[pid_a].resists_kill = True
        resp = self.client.post("/api/gpu-b/start")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 409, body)
        self.assertIn("still running", body["msg"])
        self.assertEqual(len(self.backend.spawn_calls), 1)
        self.assertTrue(self.backend.procs[pid_a].alive)
        # Ownership record preserved on failure.
        runtime = self.app.extensions["dashboard"].controller.runtime_dir
        self.assertTrue((runtime / "ownership" / "gpu-a.json").exists())

    def test_no_conflict_plain_start(self):
        resp = self.client.post("/api/gpu-b/start")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200, body)
        self.assertNotIn("stopped_by_guard", body)
        self.assertEqual(len(self.backend.spawn_calls), 1)
        self.assertEqual(self.backend.kill_calls, [])

    def test_ungrouped_service_never_stops_siblings(self):
        pid_b, _ = start_and_ready(self.app, self.backend, self.prober, "gpu-b", GPU_B_PORT)
        resp = self.client.post("/api/solo/start")
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(self.backend.procs[pid_b].alive)
        self.assertEqual(self.backend.kill_calls, [])
        self.assertEqual(len(self.backend.spawn_calls), 2)

    def test_already_running_does_not_spawn_again(self):
        start_and_ready(self.app, self.backend, self.prober, "gpu-b", GPU_B_PORT)
        resp = self.client.post("/api/gpu-b/start")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200, body)
        self.assertIn("already running", body["msg"])
        self.assertEqual(len(self.backend.spawn_calls), 1)
        self.assertEqual(self.backend.kill_calls, [])

    def test_status_shape_group_and_unknown_id_404(self):
        services = get_services(self.app)
        self.assertEqual(set(services), {"model-a", "model-b", "gpu-a", "gpu-b", "solo"})
        expected_keys = {
            "id",
            "name",
            "web_url",
            "group",
            "running",
            "state",
            "ownership",
            "can_start",
            "can_stop",
            "reason",
        }
        for svc in services.values():
            self.assertEqual(set(svc), expected_keys)
            self.assertIn(
                svc["state"],
                {
                    "stopped",
                    "starting",
                    "loading",
                    "ready",
                    "unhealthy",
                    "stopping",
                    "failed",
                    "unknown",
                },
            )
            self.assertIn(svc["ownership"], {"managed", "external", "unknown"})
        self.assertEqual(services["gpu-a"]["group"], "gpu")
        self.assertEqual(services["solo"]["group"], "")
        self.assertEqual(self.client.post("/api/nope/start").status_code, 404)
        self.assertEqual(self.client.post("/api/nope/stop").status_code, 404)

    def test_sse_once_frame(self):
        start_and_ready(self.app, self.backend, self.prober, "solo", SOLO_PORT)
        resp = self.client.get("/api/events?once=1")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.content_type)
        body = resp.get_data(as_text=True)
        self.assertTrue(body.startswith("retry: 3000\n\n"))
        frames = [chunk for chunk in body.split("\n\n") if chunk.startswith("data: ")]
        self.assertEqual(len(frames), 1)
        payload = json.loads(frames[0][len("data: "):])
        self.assertEqual(len(payload["services"]), 5)
        by_id = {s["id"]: s for s in payload["services"]}
        self.assertTrue(by_id["solo"]["running"])
        self.assertEqual(by_id["solo"]["state"], "ready")
        self.assertIn("check_time", payload)


if __name__ == "__main__":
    unittest.main(verbosity=2)

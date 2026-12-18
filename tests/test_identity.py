"""Shared-endpoint identity and switching tests (synthetic fixtures)."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fakes import (  # noqa: E402
    SHARED_PORT,
    SOLO_PORT,
    ROOT,
    get_services,
    make_app,
    make_config,
    raw_config,
    refresh,
    start_and_ready,
)
from config import validate_config  # noqa: E402


class AlternateEndpointTests(unittest.TestCase):
    def test_alternate_configured_health_url_counts_when_one_times_out(self):
        raw = raw_config()
        raw["services"][4]["health_urls"] = [
            f"http://127.0.0.1:{SOLO_PORT}/api/health",
            f"http://127.0.0.1:{SOLO_PORT}/",
        ]
        cfg = validate_config(raw, example_mode=False, source="synthetic")
        cfg["_meta"] = {"example_mode": False, "source": "synthetic"}
        app, backend, prober, clock, tmp = make_app(config=cfg)
        self.addCleanup(tmp.cleanup)
        prober.set_tcp(SOLO_PORT, True)
        prober.set_error(f"http://127.0.0.1:{SOLO_PORT}/api/health", "timeout")
        prober.set_http(f"http://127.0.0.1:{SOLO_PORT}/", 200, "<html>ok</html>")
        refresh(app)
        services = get_services(app)
        self.assertEqual(services["solo"]["state"], "ready")
        self.assertEqual(services["solo"]["ownership"], "external")
        self.assertTrue(services["solo"]["running"])
        # The first URL was still probed; the alternate answered.
        self.assertEqual(
            prober.http_call_count(f"http://127.0.0.1:{SOLO_PORT}/api/health"), 1
        )
        self.assertEqual(prober.http_call_count(f"http://127.0.0.1:{SOLO_PORT}/"), 1)


class SharedIdentityTests(unittest.TestCase):
    def setUp(self):
        self.app, self.backend, self.prober, self.clock, self.tmp = make_app()
        self.addCleanup(self.tmp.cleanup)
        self.client = self.app.test_client()

    def _models_url(self):
        return f"http://127.0.0.1:{SHARED_PORT}/v1/models"

    def test_shared_listener_reports_one_model_at_a_time(self):
        self.prober.set_tcp(SHARED_PORT, True)
        self.prober.set_models(SHARED_PORT, ["alpha-model"])
        refresh(self.app)
        services = get_services(self.app)
        ready = [s for s in services.values() if s["state"] == "ready"]
        self.assertEqual([s["id"] for s in ready], ["model-a"])
        self.assertEqual(services["model-a"]["ownership"], "external")
        self.assertFalse(services["model-a"]["can_stop"])
        self.assertEqual(services["model-a"]["reason"], "external")
        self.assertEqual(services["model-b"]["state"], "stopped")
        self.assertFalse(services["model-b"]["can_start"])
        self.assertEqual(services["model-b"]["reason"], "sibling-external")

        # Listener flips to model B.
        self.prober.set_models(SHARED_PORT, ["beta-model"])
        refresh(self.app)
        services = get_services(self.app)
        ready = [s for s in services.values() if s["state"] == "ready"]
        self.assertEqual([s["id"] for s in ready], ["model-b"])
        self.assertEqual(services["model-a"]["state"], "stopped")

    def test_verified_switch_from_active_to_inactive_and_back(self):
        pid_a, _ = start_and_ready(
            self.app, self.backend, self.prober, "model-a", SHARED_PORT, models=["alpha-model"]
        )
        services = get_services(self.app)
        self.assertEqual(services["model-a"]["state"], "ready")
        self.assertEqual(services["model-b"]["can_start"], True)
        self.assertEqual(services["model-b"]["reason"], "switch")

        # Switch A -> B: stops verified A once, launches B once.
        resp = self.client.post("/api/model-b/start")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200, body)
        self.assertEqual(body["stopped_by_guard"], ["model-a"])
        self.assertIn("guard stopped model-a", body["msg"])
        self.assertEqual(self.backend.kill_calls.count(pid_a), 1)
        self.assertFalse(self.backend.procs[pid_a].alive)
        self.assertEqual(len(self.backend.spawn_calls), 2)

        # B becomes ready on the shared endpoint.
        pid_b = sorted(p.pid for p in self.backend.procs.values() if p.alive)[-1]
        self.backend.bind_port(pid_b, SHARED_PORT)
        self.prober.set_tcp(SHARED_PORT, True)
        self.prober.set_models(SHARED_PORT, ["beta-model"])
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["model-b"]["state"], "ready")
        self.assertEqual(services["model-b"]["ownership"], "managed")
        self.assertEqual(services["model-a"]["state"], "stopped")
        self.assertEqual(sum(1 for s in services.values() if s["state"] == "ready"), 1)

        # Reverse B -> A.
        resp = self.client.post("/api/model-a/start")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200, body)
        self.assertEqual(body["stopped_by_guard"], ["model-b"])
        self.assertEqual(self.backend.kill_calls.count(pid_b), 1)
        self.assertEqual(len(self.backend.spawn_calls), 3)
        self.prober.set_tcp(SHARED_PORT, True)
        self.prober.set_models(SHARED_PORT, ["alpha-model"])
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["model-a"]["state"], "ready")
        self.assertEqual(services["model-b"]["state"], "stopped")

    def test_unknown_model_blocks_everything(self):
        self.prober.set_tcp(SHARED_PORT, True)
        self.prober.set_models(SHARED_PORT, ["gamma-model"])
        refresh(self.app)
        services = get_services(self.app)
        for sid in ("model-a", "model-b"):
            self.assertEqual(services[sid]["state"], "unknown")
            self.assertFalse(services[sid]["running"])
            self.assertFalse(services[sid]["can_start"])
            self.assertFalse(services[sid]["can_stop"])
            self.assertEqual(services[sid]["reason"], "identity-none")
        self.assertEqual(sum(1 for s in services.values() if s["state"] == "ready"), 0)

        for sid in ("model-a", "model-b"):
            resp = self.client.post(f"/api/{sid}/start")
            self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.backend.spawn_calls, [])
        self.assertEqual(self.backend.kill_calls, [])
        self.assertEqual(self.backend.native_calls, [])

    def test_ambiguous_malformed_and_unavailable_responses(self):
        self.prober.set_tcp(SHARED_PORT, True)
        for label, setter in (
            ("ambiguous", lambda: self.prober.set_models(SHARED_PORT, ["alpha-model", "beta-model"])),
            ("malformed", lambda: self.prober.set_http(self._models_url(), 200, '{"nope": []}')),
            ("timeout", lambda: self.prober.set_error(self._models_url(), "timeout")),
            ("http500", lambda: self.prober.set_http(self._models_url(), 500, '{"data": [{"id": "alpha-model"}]}')),
        ):
            with self.subTest(label=label):
                setter()
                refresh(self.app)
                services = get_services(self.app)
                for sid in ("model-a", "model-b"):
                    self.assertNotEqual(services[sid]["state"], "ready")
                    self.assertFalse(services[sid]["can_start"])
                self.assertEqual(sum(1 for s in services.values() if s["state"] == "ready"), 0)
                resp = self.client.post("/api/model-a/start")
                self.assertEqual(resp.status_code, 409)
                self.assertEqual(self.backend.spawn_calls, [])
                self.assertEqual(self.backend.kill_calls, [])

    def test_unmatched_sibling_never_stops_matched_model(self):
        # Matched model A is external (not managed by the dashboard).
        self.prober.set_tcp(SHARED_PORT, True)
        self.prober.set_models(SHARED_PORT, ["alpha-model"])
        refresh(self.app)
        before = get_services(self.app)
        self.assertEqual(before["model-a"]["state"], "ready")
        self.assertEqual(before["model-a"]["ownership"], "external")

        resp = self.client.post("/api/model-b/start")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.backend.spawn_calls, [])
        self.assertEqual(self.backend.kill_calls, [])
        self.assertEqual(self.backend.native_calls, [])

        resp = self.client.post("/api/model-b/stop")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["msg"], "nothing to stop")
        self.assertEqual(self.backend.kill_calls, [])
        self.assertEqual(self.backend.native_calls, [])
        after = get_services(self.app)
        self.assertEqual(after["model-a"]["state"], "ready")
        self.assertEqual(after["model-a"]["ownership"], "external")

    def test_alias_normalisation_matches_documented_variants(self):
        self.prober.set_tcp(SHARED_PORT, True)
        for variant in ("ALPHA-MODEL", "alpha_model.gguf", "models/alpha-model.bin"):
            with self.subTest(variant=variant):
                self.prober.set_models(SHARED_PORT, [variant])
                refresh(self.app)
                services = get_services(self.app)
                self.assertEqual(services["model-a"]["state"], "ready", services["model-a"])
                self.assertEqual(services["model-b"]["state"], "stopped")

    def test_single_models_fetch_per_cycle(self):
        self.prober.set_tcp(SHARED_PORT, True)
        self.prober.set_models(SHARED_PORT, ["alpha-model"])
        self.prober.reset_counts()
        refresh(self.app)
        # Both model cards point at the same /v1/models URL: one request per cycle.
        self.assertEqual(self.prober.http_call_count(self._models_url()), 1)


class ManagedLaunchIdentityTests(unittest.TestCase):
    def setUp(self):
        self.app, self.backend, self.prober, self.clock, self.tmp = make_app()
        self.addCleanup(self.tmp.cleanup)
        self.client = self.app.test_client()

    def test_wrong_alias_during_managed_launch_is_loading_not_ready(self):
        resp = self.client.post("/api/model-a/start")
        self.assertEqual(resp.status_code, 200)
        # Listener appears but still reports the other model.
        self.prober.set_tcp(SHARED_PORT, True)
        self.prober.set_models(SHARED_PORT, ["beta-model"])
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["model-a"]["state"], "loading")
        self.assertNotEqual(services["model-a"]["state"], "ready")
        # A unique match identifies exactly one service; never two ready cards.
        self.assertEqual(sum(1 for s in services.values() if s["state"] == "ready"), 1)
        self.assertEqual(services["model-b"]["state"], "ready")
        self.assertEqual(services["model-a"]["state"], "loading")

        # Now the alias matches -> ready, exactly one card.
        self.prober.set_models(SHARED_PORT, ["alpha-model"])
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["model-a"]["state"], "ready")
        self.assertEqual(services["model-b"]["state"], "stopped")


if __name__ == "__main__":
    unittest.main(verbosity=2)

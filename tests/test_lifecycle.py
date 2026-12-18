"""Lifecycle coordination tests: serialization, timeouts, failures."""
from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import validate_config  # noqa: E402
from fakes import (  # noqa: E402
    GPU_A_PORT,
    GPU_B_PORT,
    ROOT,
    SOLO_PORT,
    FakeHandle,
    get_services,
    make_app,
    make_config,
    raw_config,
    refresh,
    start_and_ready,
)
from ownership import RealBackend, argv_fingerprint  # noqa: E402


def config_with(mutator):
    raw = raw_config()
    mutator(raw)
    cfg = validate_config(raw, example_mode=False, source="synthetic")
    cfg["_meta"] = {"example_mode": False, "source": "synthetic"}
    return cfg


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.app, self.backend, self.prober, self.clock, self.tmp = make_app()
        self.addCleanup(self.tmp.cleanup)
        self.client = self.app.test_client()
        self.controller = self.app.extensions["dashboard"].controller

    def test_simultaneous_grouped_starts_spawn_at_most_one(self):
        barrier = threading.Barrier(3)

        def call(sid):
            client = self.app.test_client()
            barrier.wait(timeout=5)
            resp = client.post(f"/api/{sid}/start")
            return sid, resp.status_code, resp.get_json()

        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [pool.submit(call, sid) for sid in ("gpu-a", "gpu-b", "solo")]
            results = [f.result(timeout=10) for f in futs]

        by_sid = {sid: (code, body) for sid, code, body in results}
        gpu_codes = sorted([by_sid["gpu-a"][0], by_sid["gpu-b"][0]])
        # One grouped start accepted, the other rejected (busy/group-busy).
        self.assertEqual(gpu_codes[0], 200, results)
        self.assertIn(gpu_codes[1], (409,), results)
        # Independent group proceeds concurrently.
        self.assertEqual(by_sid["solo"][0], 200, results)
        spawned = [c["argv"][0] for c in self.backend.spawn_calls]
        self.assertEqual(spawned.count("C:/fake/solo/run.exe"), 1)
        gpu_spawns = sum(
            1 for s in spawned if s in ("C:/fake/gpu-a/serve.exe", "C:/fake/gpu-b/serve.exe")
        )
        self.assertEqual(gpu_spawns, 1)

    def test_duplicate_starts_single_spawn(self):
        barrier = threading.Barrier(2)

        def call():
            client = self.app.test_client()
            barrier.wait(timeout=5)
            resp = client.post("/api/gpu-a/start")
            return resp.status_code, resp.get_json()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [f.result(timeout=10) for f in [pool.submit(call), pool.submit(call)]]
        codes = [code for code, _ in results]
        self.assertIn(200, codes, results)
        self.assertTrue(all(code in (200, 409) for code in codes), results)
        self.assertEqual(len(self.backend.spawn_calls), 1)

    def test_slow_load_beyond_timeout_keeps_reservation_blocked(self):
        resp = self.client.post("/api/gpu-a/start")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["state"], "starting")

        self.clock.advance(30)
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["gpu-a"]["state"], "starting")
        self.assertEqual(services["gpu-a"]["reason"], "startup-timeout")
        self.assertTrue(services["gpu-a"]["running"])
        self.assertFalse(services["gpu-a"]["can_start"])

        dup = self.client.post("/api/gpu-a/start")
        self.assertEqual(dup.status_code, 200)
        self.assertEqual(dup.get_json()["msg"], "already starting")
        self.assertEqual(len(self.backend.spawn_calls), 1)

        conflict = self.client.post("/api/gpu-b/start")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(len(self.backend.spawn_calls), 1)

        # Eventually ready releases the reservation.
        pid_a = sorted(p.pid for p in self.backend.procs.values() if p.alive)[-1]
        self.backend.bind_port(pid_a, GPU_A_PORT)
        self.prober.set_tcp(GPU_A_PORT, True)
        self.prober.set_http(f"http://127.0.0.1:{GPU_A_PORT}/health", 200, "ok")
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["gpu-a"]["state"], "ready")
        self.assertTrue(services["gpu-b"]["can_start"])

        resp = self.client.post("/api/gpu-b/start")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["stopped_by_guard"], ["gpu-a"])
        self.assertEqual(len(self.backend.spawn_calls), 2)

    def test_failed_spawn_reports_stopped_sibling_and_no_retry(self):
        start_and_ready(self.app, self.backend, self.prober, "gpu-a", GPU_A_PORT)
        self.backend.spawn_error = "boom"
        resp = self.client.post("/api/gpu-b/start")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 500, body)
        self.assertFalse(body["ok"])
        self.assertEqual(body["reason"], "spawn-failed")
        self.assertEqual(body["stopped_by_guard"], ["gpu-a"])
        self.assertIn("after stopping gpu-a", body["msg"])
        self.assertEqual(self.controller._reservations, {})

        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["gpu-b"]["state"], "failed")
        self.assertEqual(services["gpu-b"]["reason"], "spawn-failed")
        self.assertFalse(services["gpu-b"]["running"])
        self.assertEqual(services["gpu-a"]["state"], "stopped")
        # No silent restart of another model.
        self.assertEqual(len(self.backend.spawn_calls), 2)

        # Retry after the failure clears works.
        self.backend.spawn_error = None
        retry = self.client.post("/api/gpu-b/start")
        self.assertEqual(retry.status_code, 200, retry.get_json())
        self.assertEqual(len(self.backend.spawn_calls), 3)

    def test_failed_native_stop_and_surviving_child_blocks_switch(self):
        cfg = config_with(
            lambda raw: raw["services"][2].update(
                {"stop_native": ["C:/fake/gpu-a/native-stop.exe"]}
            )
        )
        app, backend, prober, clock, tmp = make_app(config=cfg)
        self.addCleanup(tmp.cleanup)
        client = app.test_client()
        pid_a, _ = start_and_ready(app, backend, prober, "gpu-a", GPU_A_PORT)
        backend.procs[pid_a].resists_kill = True
        backend.native_stop_handler = lambda b, argv, cwd, timeout: {
            "ran": True,
            "returncode": 1,
            "timed_out": False,
            "error": None,
        }

        resp = client.post("/api/gpu-b/start")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 409, body)
        self.assertEqual(body["reason"], "terminate-failed")
        self.assertIn("still running", body["msg"])
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertEqual(len(backend.native_calls), 1)
        self.assertTrue(backend.procs[pid_a].alive)
        runtime = app.extensions["dashboard"].controller.runtime_dir
        self.assertTrue((runtime / "ownership" / "gpu-a.json").exists())

    def test_native_stop_success_and_shared_scope_skip(self):
        cfg = config_with(
            lambda raw: [
                raw["services"][2].update({"stop_native": ["C:/fake/shared/stop.exe"], "cwd": "C:/fake/shared"}),
                raw["services"][3].update({"stop_native": ["C:/fake/shared/stop.exe"], "cwd": "C:/fake/shared"}),
            ]
        )
        app, backend, prober, clock, tmp = make_app(config=cfg)
        self.addCleanup(tmp.cleanup)
        client = app.test_client()

        pid_a, _ = start_and_ready(app, backend, prober, "gpu-a", GPU_A_PORT)
        # Both services share the same native stop command -> skip it, terminate verified.
        resp = client.post("/api/gpu-a/stop")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200, body)
        self.assertIn("native stop skipped", body["msg"])
        self.assertEqual(backend.native_calls, [])
        self.assertIn(pid_a, backend.kill_calls)

        # Single-scope native stop runs, and its success ends the service.
        cfg2 = config_with(
            lambda raw: raw["services"][2].update(
                {"stop_native": ["C:/fake/gpu-a/stop.exe"]}
            )
        )
        app2, backend2, prober2, clock2, tmp2 = make_app(config=cfg2)
        self.addCleanup(tmp2.cleanup)
        client2 = app2.test_client()
        pid_a2, _ = start_and_ready(app2, backend2, prober2, "gpu-a", GPU_A_PORT)

        def native_ok(b, argv, cwd, timeout):
            b.exit_process(pid_a2, 0)
            return {"ran": True, "returncode": 0, "timed_out": False, "error": None}

        backend2.native_stop_handler = native_ok
        resp = client2.post("/api/gpu-a/stop")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200, body)
        self.assertEqual(len(backend2.native_calls), 1)
        self.assertEqual(backend2.kill_calls, [])

    def test_http_500_is_unhealthy_not_ready(self):
        pid, _ = start_and_ready(self.app, self.backend, self.prober, "solo", SOLO_PORT)
        self.prober.set_http(f"http://127.0.0.1:{SOLO_PORT}/health", 500, "boom")
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["solo"]["state"], "unhealthy")
        self.assertTrue(services["solo"]["running"])
        self.assertEqual(services["solo"]["ownership"], "managed")
        self.assertEqual(services["solo"]["reason"], "http-500")
        self.assertTrue(services["solo"]["can_stop"])
        self.assertFalse(services["solo"]["can_start"])

        open_resp = self.client.get("/open/solo")
        self.assertEqual(open_resp.status_code, 409)

        again = self.client.post("/api/solo/start")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()["msg"], "already running")
        self.assertEqual(len(self.backend.spawn_calls), 1)

        self.prober.set_http(f"http://127.0.0.1:{SOLO_PORT}/health", 200, "ok")
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["solo"]["state"], "ready")
        open_ok = self.client.get("/open/solo")
        self.assertEqual(open_ok.status_code, 302)

    def test_invalid_launch_rejected_before_stopping_siblings(self):
        pid_a, _ = start_and_ready(self.app, self.backend, self.prober, "gpu-a", GPU_A_PORT)
        self.backend.invalid_launch["gpu-b"] = "path-missing"
        resp = self.client.post("/api/gpu-b/start")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 400, body)
        self.assertEqual(body["reason"], "path-missing")
        self.assertTrue(self.backend.procs[pid_a].alive)
        self.assertEqual(self.backend.kill_calls, [])
        self.assertEqual(len(self.backend.spawn_calls), 1)
        self.assertEqual(self.controller._reservations, {})

    def test_external_service_cannot_be_stopped(self):
        self.prober.set_tcp(SOLO_PORT, True)
        self.prober.set_http(f"http://127.0.0.1:{SOLO_PORT}/health", 200, "ok")
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["solo"]["state"], "ready")
        self.assertEqual(services["solo"]["ownership"], "external")
        self.assertFalse(services["solo"]["can_stop"])
        self.assertFalse(services["solo"]["can_start"])

        resp = self.client.post("/api/solo/stop")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 409, body)
        self.assertEqual(body["reason"], "external")
        self.assertEqual(self.backend.kill_calls, [])
        self.assertEqual(self.backend.native_calls, [])

    def test_incomplete_shutdown_reports_409_and_preserves_record(self):
        pid, _ = start_and_ready(self.app, self.backend, self.prober, "solo", SOLO_PORT)
        self.backend.procs[pid].resists_kill = True
        resp = self.client.post("/api/solo/stop")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 409, body)
        self.assertEqual(body["reason"], "terminate-failed")
        self.assertTrue(self.backend.procs[pid].alive)
        runtime = self.controller.runtime_dir
        self.assertTrue((runtime / "ownership" / "solo.json").exists())

        self.backend.procs[pid].resists_kill = False
        refresh(self.app)
        self.assertEqual(get_services(self.app)["solo"]["state"], "ready")
        ok = self.client.post("/api/solo/stop")
        self.assertEqual(ok.status_code, 200, ok.get_json())
        self.assertEqual(ok.get_json()["stopped"], True)
        self.assertFalse((runtime / "ownership" / "solo.json").exists())
        self.assertFalse(self.backend.procs[pid].alive)

    def test_lock_released_after_exception(self):
        original = self.controller.observe_cycle

        def boom():
            raise RuntimeError("injected")

        self.controller.observe_cycle = boom
        resp = self.client.post("/api/gpu-a/start")
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.get_json()["reason"], "internal-error")
        self.controller.observe_cycle = original

        lock = self.controller._locks["group:gpu"]
        self.assertTrue(lock.acquire(blocking=False))
        lock.release()
        ok = self.client.post("/api/gpu-a/start")
        self.assertEqual(ok.status_code, 200, ok.get_json())
        self.assertEqual(len(self.backend.spawn_calls), 1)


class PersistenceReliabilityTests(unittest.TestCase):
    """Phase 1.5 regressions: persistence, wrappers, restart, timeouts."""

    def _create_second_app(self, app, backend, prober, clock, runtime_dir):
        from app import create_app

        return create_app(
            config=make_config(),
            root=ROOT,
            runtime_dir=runtime_dir,
            backend=backend,
            prober=prober,
            clock=clock,
            start_monitor=False,
        )

    def test_ownership_write_failure_keeps_group_blocked_and_never_respawns(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        client = app.test_client()
        with mock.patch.object(ctrl.store, "save_atomic", side_effect=OSError("disk full")):
            resp = client.post("/api/gpu-a/start")
            body = resp.get_json()
            self.assertFalse(body.get("ok"), body)
            self.assertEqual(body.get("reason"), "ownership-save-failed")
            self.assertEqual(len(backend.spawn_calls), 1)
            alive = [p for p in backend.procs.values() if p.alive]
            self.assertEqual(len(alive), 1)
            pid_a = alive[0].pid

            refresh(app)
            a = get_services(app)["gpu-a"]
            self.assertNotIn(a["state"], ("failed", "stopped"))
            self.assertFalse(a["can_start"])
            self.assertFalse(a["can_stop"])
            self.assertTrue(backend.procs[pid_a].alive)
            self.assertEqual(backend.kill_calls, [])

            blocked = client.post("/api/gpu-b/start")
            self.assertEqual(blocked.status_code, 409, blocked.get_json())
            self.assertEqual(len(backend.spawn_calls), 1)
            retry = client.post("/api/gpu-a/start")
            self.assertIn(retry.status_code, (200, 409))
            self.assertEqual(len(backend.spawn_calls), 1)
            self.assertEqual(backend.kill_calls, [])
            self.assertTrue(backend.procs[pid_a].alive)

        # Once persistence works again, the observation retries the same identity.
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertIn(a["state"], ("starting", "loading"), a)
        self.assertFalse(a["can_start"])
        self.assertEqual(len(backend.spawn_calls), 1)

        backend.bind_port(pid_a, GPU_A_PORT)
        prober.set_tcp(GPU_A_PORT, True)
        prober.set_http(f"http://127.0.0.1:{GPU_A_PORT}/health", 200, "ok")
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertEqual(a["state"], "ready")
        self.assertEqual(a["ownership"], "managed")

    def test_ownership_write_failure_recovers_across_restart(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        with mock.patch.object(ctrl.store, "save_atomic", side_effect=OSError("disk")):
            resp = app.test_client().post("/api/gpu-a/start")
            self.assertEqual(resp.get_json().get("reason"), "ownership-save-failed")
        pid_a = [p.pid for p in backend.procs.values() if p.alive][0]

        app2 = self._create_second_app(app, backend, prober, clock, ctrl.runtime_dir)
        client2 = app2.test_client()
        refresh(app2)
        a = get_services(app2)["gpu-a"]
        self.assertNotIn(a["state"], ("failed", "stopped"))
        self.assertTrue(a["running"])
        self.assertEqual(len(backend.spawn_calls), 1)
        blocked = client2.post("/api/gpu-b/start")
        self.assertEqual(blocked.status_code, 409, blocked.get_json())
        self.assertEqual(backend.kill_calls, [])
        self.assertTrue(backend.procs[pid_a].alive)

    def test_wrapper_disappears_child_unbound_then_delayed_listener(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        created = {}

        def hook(b, argv, cwd, log_path):
            wrapper = b.add_proc(exe=argv[0], argv=argv)
            created["wrapper"] = wrapper
            return FakeHandle(b, b.info_for(wrapper), wrapper.pid)

        backend.spawn_hook = hook
        client = app.test_client()
        resp = client.post("/api/gpu-a/start")
        self.assertEqual(resp.status_code, 200, resp.get_json())
        wrapper = created["wrapper"]
        child = backend.add_proc(exe="C:/fake/gpu-a/child.exe", ppid=wrapper.pid, alive=True)
        backend.exit_process(wrapper.pid, 0)

        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertNotIn(a["state"], ("failed", "stopped"))
        self.assertEqual(a["reason"], "launcher-exited-unverified")
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertEqual(backend.kill_calls, [])

        clock.advance(30)
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertEqual(a["reason"], "launcher-exited-unverified")
        blocked = client.post("/api/gpu-b/start")
        self.assertEqual(blocked.status_code, 409, blocked.get_json())
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertEqual(backend.kill_calls, [])
        self.assertTrue(backend.procs[child.pid].alive)

        # Delayed listener: readiness becomes observable, but ownership is unavailable.
        backend.bind_port(child.pid, GPU_A_PORT)
        prober.set_tcp(GPU_A_PORT, True)
        prober.set_http(f"http://127.0.0.1:{GPU_A_PORT}/health", 200, "ok")
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertEqual(a["state"], "ready")
        self.assertIn(a["ownership"], ("unknown", "external"))
        self.assertFalse(a["can_stop"])
        blocked2 = client.post("/api/gpu-b/start")
        self.assertEqual(blocked2.status_code, 409, blocked2.get_json())
        self.assertEqual(backend.kill_calls, [])
        self.assertEqual(len(backend.spawn_calls), 1)

    def test_wrapper_disappears_no_verifiable_ancestry_stays_blocked(self):
        cfg = config_with(
            lambda raw: raw["services"][2].update(
                {"start": ["cmd", "/c", "C:/fake/gpu-a/run.cmd"]}
            )
        )
        app, backend, prober, clock, tmp = make_app(config=cfg)
        self.addCleanup(tmp.cleanup)
        created = {}

        def hook(b, argv, cwd, log_path):
            wrapper = b.add_proc(exe=argv[0], argv=argv)
            created["wrapper"] = wrapper
            return FakeHandle(b, b.info_for(wrapper), wrapper.pid)

        backend.spawn_hook = hook
        client = app.test_client()
        self.assertEqual(client.post("/api/gpu-a/start").status_code, 200)
        backend.exit_process(created["wrapper"].pid, 0)

        refresh(app)
        clock.advance(30)
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertEqual(a["reason"], "launcher-exited-unverified")
        self.assertNotIn(a["state"], ("failed", "stopped"))
        blocked = client.post("/api/gpu-b/start")
        self.assertEqual(blocked.status_code, 409, blocked.get_json())
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertEqual(backend.kill_calls, [])

    def test_wrapper_uncertainty_survives_restart(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        created = {}

        def hook(b, argv, cwd, log_path):
            wrapper = b.add_proc(exe=argv[0], argv=argv)
            created["wrapper"] = wrapper
            return FakeHandle(b, b.info_for(wrapper), wrapper.pid)

        backend.spawn_hook = hook
        self.assertEqual(app.test_client().post("/api/gpu-a/start").status_code, 200)
        wrapper = created["wrapper"]
        backend.add_proc(exe="C:/fake/gpu-a/child.exe", ppid=wrapper.pid, alive=True)
        backend.exit_process(wrapper.pid, 0)

        app2 = self._create_second_app(app, backend, prober, clock, ctrl.runtime_dir)
        client2 = app2.test_client()
        refresh(app2)
        a = get_services(app2)["gpu-a"]
        self.assertEqual(a["reason"], "launcher-exited-unverified")
        self.assertNotIn(a["state"], ("failed", "stopped"))
        self.assertEqual(client2.post("/api/gpu-b/start").status_code, 409)
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertEqual(backend.kill_calls, [])

    def test_direct_exit_without_children_is_confirmed_failure(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        created = {}

        def hook(b, argv, cwd, log_path):
            wrapper = b.add_proc(exe=argv[0], argv=argv)
            created["wrapper"] = wrapper
            return FakeHandle(b, b.info_for(wrapper), wrapper.pid)

        backend.spawn_hook = hook
        client = app.test_client()
        self.assertEqual(client.post("/api/gpu-a/start").status_code, 200)
        backend.exit_process(created["wrapper"].pid, 2)
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertEqual(a["state"], "failed")
        self.assertEqual(a["reason"], "exit-code-2")
        allowed = client.post("/api/gpu-b/start")
        self.assertEqual(allowed.status_code, 200, allowed.get_json())
        self.assertEqual(len(backend.spawn_calls), 2)

    def test_intent_save_failure_does_not_stop_sibling(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        client = app.test_client()
        pid_a, _ = start_and_ready(app, backend, prober, "gpu-a", GPU_A_PORT)

        with mock.patch.object(ctrl.pending_store, "save_atomic", side_effect=OSError("disk")):
            resp = client.post("/api/gpu-b/start")
            body = resp.get_json()
            self.assertEqual(resp.status_code, 500, body)
            self.assertFalse(body.get("ok"))
            self.assertEqual(body.get("reason"), "launch-intent-save-failed")
            self.assertEqual(len(backend.spawn_calls), 1)
            self.assertTrue(backend.procs[pid_a].alive)
            self.assertEqual(backend.kill_calls, [])
            self.assertEqual(backend.native_calls, [])

        retry = client.post("/api/gpu-b/start")
        self.assertEqual(retry.status_code, 200, retry.get_json())
        self.assertEqual(retry.get_json()["stopped_by_guard"], ["gpu-a"])
        self.assertEqual(len(backend.spawn_calls), 2)

    def test_restart_restores_pending_reservation_before_and_after_deadline(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        self.assertEqual(app.test_client().post("/api/gpu-a/start").status_code, 200)
        pid_a = [p.pid for p in backend.procs.values() if p.alive][0]
        runtime = ctrl.runtime_dir

        app2 = self._create_second_app(app, backend, prober, clock, runtime)
        client2 = app2.test_client()
        refresh(app2)
        a = get_services(app2)["gpu-a"]
        self.assertIn(a["state"], ("starting", "loading"), a)
        self.assertEqual(client2.post("/api/gpu-b/start").status_code, 409)
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertEqual(backend.kill_calls, [])
        self.assertTrue(backend.procs[pid_a].alive)

        clock.advance(30)
        refresh(app2)
        a = get_services(app2)["gpu-a"]
        self.assertIn(a["state"], ("starting", "loading"), a)
        self.assertEqual(a["reason"], "startup-timeout")
        self.assertEqual(client2.post("/api/gpu-b/start").status_code, 409)
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertEqual(backend.kill_calls, [])

        backend.bind_port(pid_a, GPU_A_PORT)
        prober.set_tcp(GPU_A_PORT, True)
        prober.set_http(f"http://127.0.0.1:{GPU_A_PORT}/health", 200, "ok")
        refresh(app2)
        a = get_services(app2)["gpu-a"]
        self.assertEqual(a["state"], "ready")
        self.assertEqual(a["ownership"], "managed")
        switched = client2.post("/api/gpu-b/start")
        self.assertEqual(switched.status_code, 200, switched.get_json())
        self.assertEqual(switched.get_json()["stopped_by_guard"], ["gpu-a"])
        self.assertEqual(len(backend.spawn_calls), 2)
        self.assertFalse(backend.procs[pid_a].alive)

    def test_cleanup_failure_after_stop_is_conservative_until_recovered(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        client = app.test_client()
        start_and_ready(app, backend, prober, "gpu-a", GPU_A_PORT)
        rec_path = Path(ctrl.runtime_dir) / "ownership" / "gpu-a.json"
        self.assertTrue(rec_path.exists())

        with mock.patch.object(ctrl.store, "remove", side_effect=OSError("disk")):
            resp = client.post("/api/gpu-a/stop")
            body = resp.get_json()
            self.assertEqual(resp.status_code, 409, body)
            self.assertEqual(body.get("reason"), "state-cleanup-failed")
            self.assertTrue(rec_path.exists())
            refresh(app)
            a = get_services(app)["gpu-a"]
            self.assertFalse(a["can_start"])
            self.assertEqual(a["reason"], "state-cleanup-failed")

        # Once filesystem cleanup works, the observation retries and releases the block.
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertEqual(a["state"], "stopped")
        self.assertTrue(a["can_start"])
        self.assertFalse(rec_path.exists())

    def test_monitor_discards_probe_results_that_predate_action(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        monitor = app.extensions["dashboard"].monitor
        orig = ctrl.observe_cycle
        calls = {"n": 0}

        def wrapper():
            calls["n"] += 1
            result = orig()
            if calls["n"] == 1:
                with ctrl._state_lock:
                    ctrl._action_epoch += 1
            return result

        ctrl.observe_cycle = wrapper
        monitor.refresh_once()
        self.assertEqual(calls["n"], 2)

    def test_old_record_unready_is_protected_from_switch_explicit_stop_works(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        self.assertEqual(app.test_client().post("/api/gpu-a/start").status_code, 200)
        pid_a = [p.pid for p in backend.procs.values() if p.alive][0]
        pending_path = Path(ctrl.runtime_dir) / "pending" / "gpu-a.json"
        self.assertTrue(pending_path.exists())
        pending_path.unlink()  # simulate an old Phase 1+2 ownership-only unready record

        app2 = self._create_second_app(app, backend, prober, clock, ctrl.runtime_dir)
        client2 = app2.test_client()
        refresh(app2)
        a = get_services(app2)["gpu-a"]
        self.assertNotEqual(a["state"], "ready")
        self.assertTrue(a["running"])
        blocked = client2.post("/api/gpu-b/start")
        self.assertEqual(blocked.status_code, 409, blocked.get_json())
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertEqual(backend.kill_calls, [])
        self.assertTrue(backend.procs[pid_a].alive)

        stopped = client2.post("/api/gpu-a/stop")
        self.assertEqual(stopped.status_code, 200, stopped.get_json())
        self.assertFalse(backend.procs[pid_a].alive)


class LauncherValidationTests(unittest.TestCase):
    def test_real_validator_checks_launcher_scripts(self):
        tmp = tempfile.TemporaryDirectory(prefix="dash validate ")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bat = root / "run server.bat"
        bat.write_text("@echo off\r\n", encoding="utf-8")
        py = root / "serve me.py"
        py.write_text("print('ok')\n", encoding="utf-8")
        backend = RealBackend()

        def svc(start):
            return {"id": "x", "cwd": str(root), "start": start}

        self.assertEqual(
            backend.validate_launch(svc([sys.executable, str(py)]), root), None
        )
        self.assertEqual(
            backend.validate_launch(svc([sys.executable, str(root / "missing.py")]), root),
            "script-missing",
        )
        self.assertEqual(
            backend.validate_launch(svc([sys.executable, "missing.py"]), root),
            "script-missing",
        )
        self.assertEqual(
            backend.validate_launch(svc([sys.executable, "-m", "http.server"]), root), None
        )
        self.assertEqual(
            backend.validate_launch(svc([sys.executable, "-c", "print(1)"]), root), None
        )
        if os.name == "nt":
            self.assertEqual(
                backend.validate_launch(svc(["cmd", "/c", str(bat)]), root), None
            )
            self.assertEqual(
                backend.validate_launch(svc(["cmd", "/c", "run server.bat"]), root), None
            )
            self.assertEqual(
                backend.validate_launch(svc(["cmd", "/c", str(root / "missing.bat")]), root),
                "script-missing",
            )
            self.assertEqual(
                backend.validate_launch(svc(["cmd", "/c", "missing.cmd"]), root),
                "script-missing",
            )
        if shutil.which("py"):
            self.assertEqual(
                backend.validate_launch(svc(["py", "-3", str(py)]), root), None
            )
            self.assertEqual(
                backend.validate_launch(svc(["py", "-3", "missing.py"]), root),
                "script-missing",
            )
            self.assertEqual(
                backend.validate_launch(svc(["py", "-3", "-m", "http.server"]), root), None
            )

    def test_invalid_script_target_never_stops_ready_sibling(self):
        tmp = tempfile.TemporaryDirectory(prefix="dash invalid target ")
        self.addCleanup(tmp.cleanup)
        missing_py = str(Path(tmp.name) / "missing_server.py")
        cfg = config_with(
            lambda raw: raw["services"][3].update(
                {"cwd": tmp.name, "start": [sys.executable, missing_py]}
            )
        )
        app, backend, prober, clock, tmp_app = make_app(config=cfg)
        self.addCleanup(tmp_app.cleanup)
        pid_a, _ = start_and_ready(app, backend, prober, "gpu-a", GPU_A_PORT)
        actual_reason = RealBackend().validate_launch(cfg["services"][3], ROOT)
        self.assertEqual(actual_reason, "script-missing")
        backend.invalid_launch["gpu-b"] = actual_reason

        resp = app.test_client().post("/api/gpu-b/start")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 400, body)
        self.assertEqual(body.get("reason"), "script-missing")
        self.assertTrue(backend.procs[pid_a].alive)
        self.assertEqual(backend.kill_calls, [])
        self.assertEqual(backend.native_calls, [])
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertEqual(get_services(app)["gpu-a"]["state"], "ready")


class TimeoutPolicyTests(unittest.TestCase):
    def _config(self, mutate):
        raw = raw_config()
        mutate(raw)
        cfg = validate_config(raw, example_mode=False, source="synthetic")
        cfg["_meta"] = {"example_mode": False, "source": "synthetic"}
        return cfg

    def test_default_startup_timeout_is_90_seconds(self):
        cfg = self._config(lambda raw: raw["dashboard"].pop("startup_timeout_seconds", None))
        self.assertEqual(cfg["dashboard"]["startup_timeout_seconds"], 90)
        self.assertTrue(all(s["startup_timeout_seconds"] == 90 for s in cfg["services"]))
        app, backend, prober, clock, tmp = make_app(config=cfg)
        self.addCleanup(tmp.cleanup)
        client = app.test_client()
        self.assertEqual(client.post("/api/gpu-a/start").status_code, 200)

        clock.advance(60)
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertNotEqual(a["reason"], "startup-timeout")
        self.assertIn(a["state"], ("starting", "loading"))
        self.assertEqual(client.post("/api/gpu-b/start").status_code, 409)
        self.assertEqual(len(backend.spawn_calls), 1)

        clock.advance(35)
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertEqual(a["reason"], "startup-timeout")
        self.assertIn(a["state"], ("starting", "loading"))

        pid_a = [p.pid for p in backend.procs.values() if p.alive][0]
        backend.bind_port(pid_a, GPU_A_PORT)
        prober.set_tcp(GPU_A_PORT, True)
        prober.set_http(f"http://127.0.0.1:{GPU_A_PORT}/health", 200, "ok")
        refresh(app)
        self.assertEqual(get_services(app)["gpu-a"]["state"], "ready")

    def test_short_service_timeout_warns_and_keeps_group_blocked(self):
        cfg = self._config(
            lambda raw: raw["services"][2].update({"startup_timeout_seconds": 5})
        )
        self.assertEqual(cfg["services"][2]["startup_timeout_seconds"], 5)
        self.assertEqual(cfg["services"][3]["startup_timeout_seconds"], 25)
        app, backend, prober, clock, tmp = make_app(config=cfg)
        self.addCleanup(tmp.cleanup)
        client = app.test_client()
        self.assertEqual(client.post("/api/gpu-a/start").status_code, 200)

        clock.advance(6)
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertEqual(a["reason"], "startup-timeout")
        self.assertTrue(a["running"])
        self.assertEqual(client.post("/api/gpu-b/start").status_code, 409)
        self.assertEqual(len(backend.spawn_calls), 1)
        clock.advance(30)
        refresh(app)
        self.assertEqual(get_services(app)["gpu-a"]["reason"], "startup-timeout")
        self.assertEqual(client.post("/api/gpu-b/start").status_code, 409)

        pid_a = [p.pid for p in backend.procs.values() if p.alive][0]
        backend.bind_port(pid_a, GPU_A_PORT)
        prober.set_tcp(GPU_A_PORT, True)
        prober.set_http(f"http://127.0.0.1:{GPU_A_PORT}/health", 200, "ok")
        refresh(app)
        self.assertEqual(get_services(app)["gpu-a"]["state"], "ready")
        switched = client.post("/api/gpu-b/start")
        self.assertEqual(switched.status_code, 200, switched.get_json())
        self.assertEqual(len(backend.spawn_calls), 2)

    def test_loading_budget_excludes_sibling_stop_time(self):
        def mutate(raw):
            raw["services"][2].update({"stop_native": ["C:/fake/gpu-a/native-stop.exe"]})
            raw["services"][3]["startup_timeout_seconds"] = 5

        cfg = self._config(mutate)
        self.assertEqual(cfg["services"][2]["startup_timeout_seconds"], 25)
        self.assertEqual(cfg["services"][3]["startup_timeout_seconds"], 5)
        app, backend, prober, clock, tmp = make_app(config=cfg)
        self.addCleanup(tmp.cleanup)
        client = app.test_client()
        pid_a, _ = start_and_ready(app, backend, prober, "gpu-a", GPU_A_PORT)

        def slow_native(b, argv, cwd, timeout):
            clock.advance(8)
            b.exit_process(pid_a, 0)
            return {"ran": True, "returncode": 0, "timed_out": False, "error": None}

        backend.native_stop_handler = slow_native
        resp = client.post("/api/gpu-b/start")
        self.assertEqual(resp.status_code, 200, resp.get_json())
        refresh(app)
        b = get_services(app)["gpu-b"]
        self.assertIn(b["state"], ("starting", "loading"))
        self.assertEqual(b["reason"], "starting")
        self.assertNotEqual(b["reason"], "startup-timeout")


class ConfigurationChangeTests(unittest.TestCase):
    """Phase 1.6: changed launch configuration must not inherit old ownership."""

    def _changed_config(self, *changes):
        def mutate(raw):
            svc = next(s for s in raw["services"] if s["id"] == "gpu-a")
            for change in changes:
                if change == "argv":
                    svc["start"] = list(svc["start"]) + ["--changed-arg"]
                elif change == "cwd":
                    svc["cwd"] = "C:/fake/gpu-a-moved"
                elif change == "name_timeout":
                    svc["name"] = "GPU A renamed"
                    svc["startup_timeout_seconds"] = 77
        return config_with(mutate)

    def _restart(self, cfg, backend, prober, clock, runtime):
        app2, _, _, _, _ = make_app(
            config=cfg,
            backend=backend,
            prober=prober,
            clock=clock,
            runtime_dir=str(runtime),
        )
        return app2

    def _start_ready(self, app, backend, prober):
        pid, _ = start_and_ready(app, backend, prober, "gpu-a", GPU_A_PORT)
        pending = Path(app.extensions["dashboard"].controller.runtime_dir) / "pending" / "gpu-a.json"
        self.assertFalse(pending.exists())
        return pid

    def _start_pending_only(self, app, backend):
        ctrl = app.extensions["dashboard"].controller
        with mock.patch.object(ctrl.store, "save_atomic", side_effect=OSError("disk full")):
            resp = app.test_client().post("/api/gpu-a/start")
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.get_json()["reason"], "ownership-save-failed")
        pid = sorted(p.pid for p in backend.procs.values() if p.alive)[-1]
        pending = Path(ctrl.runtime_dir) / "pending" / "gpu-a.json"
        self.assertTrue(pending.exists())
        self.assertFalse((Path(ctrl.runtime_dir) / "ownership" / "gpu-a.json").exists())
        return pid, pending

    def _assert_blocked(self, app, backend, pid, *, spawns=1, check_sibling=True):
        services = get_services(app)
        a = services["gpu-a"]
        self.assertEqual(a["reason"], "configuration-changed")
        self.assertNotEqual(a["state"], "ready")
        self.assertNotEqual(a["ownership"], "managed")
        self.assertFalse(a["can_start"])
        self.assertFalse(a["can_stop"])
        if check_sibling:
            self.assertEqual(services["gpu-b"]["reason"], "configuration-changed")
            self.assertFalse(services["gpu-b"]["can_start"])
        client = app.test_client()
        for path in ("/api/gpu-a/start", "/api/gpu-a/stop", "/api/gpu-b/start"):
            resp = client.post(path)
            self.assertEqual(resp.status_code, 409, (path, resp.get_json()))
        self.assertEqual(backend.kill_calls, [])
        self.assertEqual(backend.native_calls, [])
        self.assertEqual(len(backend.spawn_calls), spawns)
        self.assertTrue(backend.procs[pid].alive)

    def test_changed_argv_and_cwd_ownership_only_block_live_launch(self):
        for change in ("argv", "cwd"):
            with self.subTest(change=change):
                app, backend, prober, clock, tmp = make_app()
                self.addCleanup(tmp.cleanup)
                pid = self._start_ready(app, backend, prober)
                app2 = self._restart(
                    self._changed_config(change), backend, prober, clock, tmp.name
                )
                refresh(app2)
                self._assert_blocked(app2, backend, pid, spawns=1)
                # Unrelated group remains usable while the affected group is held.
                solo = app2.test_client().post("/api/solo/start")
                self.assertEqual(solo.status_code, 200, solo.get_json())
                self.assertEqual(len(backend.spawn_calls), 2)

    def test_changed_config_pending_only_blocked_and_preserves_evidence(self):
        for change in ("argv", "cwd"):
            with self.subTest(change=change):
                app, backend, prober, clock, tmp = make_app()
                self.addCleanup(tmp.cleanup)
                pid, pending = self._start_pending_only(app, backend)
                before = pending.read_bytes()
                app2 = self._restart(
                    self._changed_config(change), backend, prober, clock, tmp.name
                )
                refresh(app2)
                self._assert_blocked(app2, backend, pid, spawns=1)
                self.assertEqual(pending.read_bytes(), before)
                self.assertFalse(
                    (Path(app.extensions["dashboard"].controller.runtime_dir) / "ownership" / "gpu-a.json").exists()
                )

    def test_changed_config_live_process_closed_port_still_blocks(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        pid = self._start_ready(app, backend, prober)
        prober.set_tcp(GPU_A_PORT, False)
        app2 = self._restart(self._changed_config("argv"), backend, prober, clock, tmp.name)
        refresh(app2)
        self._assert_blocked(app2, backend, pid, spawns=1)

    def test_malformed_or_missing_fingerprint_blocks_destructive_actions(self):
        for mode in ("missing", "malformed"):
            with self.subTest(mode=mode):
                app, backend, prober, clock, tmp = make_app()
                self.addCleanup(tmp.cleanup)
                pid = self._start_ready(app, backend, prober)
                rec_path = Path(app.extensions["dashboard"].controller.runtime_dir) / "ownership" / "gpu-a.json"
                rec = json.loads(rec_path.read_text(encoding="utf-8"))
                if mode == "missing":
                    rec.pop("argv_fingerprint")
                else:
                    rec["argv_fingerprint"] = "not-a-valid-fingerprint"
                rec_path.write_text(json.dumps(rec), encoding="utf-8")
                refresh(app)
                self._assert_blocked(app, backend, pid, spawns=1)

    def test_name_and_timeout_only_edits_keep_normal_management(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        pid = self._start_ready(app, backend, prober)
        cfg2 = self._changed_config("name_timeout")
        app2 = self._restart(cfg2, backend, prober, clock, tmp.name)
        refresh(app2)
        a = get_services(app2)["gpu-a"]
        self.assertEqual(a["state"], "ready")
        self.assertEqual(a["ownership"], "managed")
        self.assertTrue(a["can_stop"])
        self.assertNotEqual(a["reason"], "configuration-changed")
        self.assertEqual(backend.kill_calls, [])
        self.assertEqual(backend.native_calls, [])
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertTrue(backend.procs[pid].alive)

    def test_pending_only_name_and_timeout_edits_reconcile_normally(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        pid, _pending = self._start_pending_only(app, backend)
        cfg2 = self._changed_config("name_timeout")
        app2 = self._restart(cfg2, backend, prober, clock, tmp.name)
        refresh(app2)
        a = get_services(app2)["gpu-a"]
        self.assertNotEqual(a["reason"], "configuration-changed")
        self.assertEqual(a["ownership"], "managed")
        self.assertIn(a["state"], ("starting", "loading"))
        self.assertTrue(backend.procs[pid].alive)
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertEqual(backend.kill_calls, [])

    def test_restoring_old_command_and_cwd_restores_managed_ready(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        pid = self._start_ready(app, backend, prober)
        app2 = self._restart(self._changed_config("argv"), backend, prober, clock, tmp.name)
        refresh(app2)
        self._assert_blocked(app2, backend, pid, spawns=1)
        app3 = self._restart(make_config(), backend, prober, clock, tmp.name)
        refresh(app3)
        a = get_services(app3)["gpu-a"]
        self.assertEqual(a["state"], "ready")
        self.assertEqual(a["ownership"], "managed")
        self.assertTrue(a["can_stop"])
        self.assertEqual(a["reason"], "ready")
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertEqual(backend.kill_calls, [])
        self.assertTrue(backend.procs[pid].alive)

    def test_confirmed_shutdown_then_resolve_and_new_launch_with_changed_config(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        pid = self._start_ready(app, backend, prober)
        cfg2 = self._changed_config("argv")
        app2 = self._restart(cfg2, backend, prober, clock, tmp.name)
        refresh(app2)
        self._assert_blocked(app2, backend, pid, spawns=1)
        backend.exit_process(pid, 0)
        prober.set_tcp(GPU_A_PORT, False)
        refresh(app2)
        ctrl2 = app2.extensions["dashboard"].controller
        ok, reason = ctrl2.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
        self.assertEqual((ok, reason), (True, "resolved"))
        refresh(app2)
        self.assertTrue(get_services(app2)["gpu-a"]["can_start"])
        resp = app2.test_client().post("/api/gpu-a/start")
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(len(backend.spawn_calls), 2)
        self.assertFalse(backend.procs[pid].alive)
        new_pid = sorted(p.pid for p in backend.procs.values() if p.alive)[-1]
        self.assertNotEqual(new_pid, pid)
        rec = json.loads(
            (Path(ctrl2.runtime_dir) / "ownership" / "gpu-a.json").read_text(encoding="utf-8")
        )
        new_svc = next(s for s in cfg2["services"] if s["id"] == "gpu-a")
        self.assertEqual(
            rec["argv_fingerprint"], argv_fingerprint(new_svc["start"], new_svc.get("cwd"))
        )

    def test_confirmed_shutdown_direct_new_launch_with_changed_cwd(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        pid = self._start_ready(app, backend, prober)
        cfg2 = self._changed_config("cwd")
        app2 = self._restart(cfg2, backend, prober, clock, tmp.name)
        refresh(app2)
        self._assert_blocked(app2, backend, pid, spawns=1)
        backend.exit_process(pid, 0)
        prober.set_tcp(GPU_A_PORT, False)
        refresh(app2)
        resp = app2.test_client().post("/api/gpu-a/start")
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(len(backend.spawn_calls), 2)
        self.assertFalse(backend.procs[pid].alive)
        rec = json.loads(
            (Path(tmp.name) / "ownership" / "gpu-a.json").read_text(encoding="utf-8")
        )
        new_svc = next(s for s in cfg2["services"] if s["id"] == "gpu-a")
        self.assertEqual(
            rec["argv_fingerprint"], argv_fingerprint(new_svc["start"], new_svc.get("cwd"))
        )

    def test_pending_only_stale_mismatch_resolve_allows_new_launch(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        pid, _pending = self._start_pending_only(app, backend)
        cfg2 = self._changed_config("argv")
        app2 = self._restart(cfg2, backend, prober, clock, tmp.name)
        refresh(app2)
        self._assert_blocked(app2, backend, pid, spawns=1)
        backend.exit_process(pid, 0)
        prober.set_tcp(GPU_A_PORT, False)
        refresh(app2)
        ctrl2 = app2.extensions["dashboard"].controller
        ok, reason = ctrl2.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
        self.assertEqual((ok, reason), (True, "resolved"))
        refresh(app2)
        resp = app2.test_client().post("/api/gpu-a/start")
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(len(backend.spawn_calls), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)

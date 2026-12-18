"""Process ownership tests: PID reuse, wrappers, restarts, protection."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fakes import (  # noqa: E402
    GPU_A_PORT,
    ROOT,
    SOLO_PORT,
    FakeBackend,
    FakeClock,
    FakeHandle,
    FakeProc,
    FakeProber,
    get_services,
    make_app,
    make_config,
    refresh,
    start_and_ready,
)
from ownership import argv_fingerprint  # noqa: E402


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.app, self.backend, self.prober, self.clock, self.tmp = make_app()
        self.addCleanup(self.tmp.cleanup)
        self.client = self.app.test_client()
        self.controller = self.app.extensions["dashboard"].controller

    def test_legacy_pid_file_never_authorizes_termination(self):
        unrelated = self.backend.add_proc(exe="C:/other/unrelated.exe", alive=True)
        runtime = self.controller.runtime_dir
        (Path(runtime) / ".pids").mkdir(parents=True, exist_ok=True)
        (Path(runtime) / ".pids" / "solo.pid").write_text(str(unrelated.pid), encoding="utf-8")
        # Also a legacy file next to the app, if it existed, is not consulted.
        resp = self.client.post("/api/solo/stop")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["msg"], "nothing to stop")
        self.assertTrue(self.backend.procs[unrelated.pid].alive)
        self.assertEqual(self.backend.kill_calls, [])
        self.assertEqual(self.backend.native_calls, [])

    def test_pid_reuse_never_terminates_unrelated_process(self):
        pid, _ = start_and_ready(self.app, self.backend, self.prober, "solo", SOLO_PORT)
        old = self.backend.procs[pid]
        # Old process exits; OS hands the same PID to an unrelated process.
        old.alive = False
        self.prober.set_tcp(SOLO_PORT, False)
        self.backend.procs[pid] = FakeProc(
            pid=pid,
            create_time=old.create_time + 500.0,
            exe="C:/other/unrelated.exe",
            alive=True,
        )
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["solo"]["state"], "stopped")
        self.assertEqual(self.backend.kill_calls, [])
        resp = self.client.post("/api/solo/stop")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self.backend.procs[pid].alive)
        self.assertEqual(self.backend.kill_calls, [])
        self.assertEqual(self.backend.native_calls, [])

    def test_wrapper_exit_with_verified_child_stays_managed(self):
        def spawn_hook(backend, argv, cwd, log_path):
            wrapper = backend.add_proc(exe=argv[0], argv=argv)
            child = backend.add_proc(exe="C:/fake/child.exe", ppid=wrapper.pid, argv=["child"])
            return FakeHandle(backend, backend.info_for(wrapper), wrapper.pid)

        self.backend.spawn_hook = spawn_hook
        resp = self.client.post("/api/solo/start")
        self.assertEqual(resp.status_code, 200)
        wrapper = [p for p in self.backend.procs.values() if p.argv == ["C:/fake/solo/run.exe", "--port", str(SOLO_PORT)]][0]
        child = [p for p in self.backend.procs.values() if p.ppid == wrapper.pid][0]
        self.backend.bind_port(child.pid, SOLO_PORT)
        self.prober.set_tcp(SOLO_PORT, True)
        self.prober.set_http(f"http://127.0.0.1:{SOLO_PORT}/health", 200, "ok")

        # Wrapper exits 0 while child keeps serving.
        self.backend.exit_process(wrapper.pid, 0)
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["solo"]["state"], "ready")
        self.assertEqual(services["solo"]["ownership"], "managed")
        self.assertTrue(self.backend.procs[child.pid].alive)

        resp = self.client.post("/api/solo/stop")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200, body)
        self.assertIn(child.pid, self.backend.kill_calls)
        self.assertFalse(self.backend.procs[child.pid].alive)
        self.assertFalse((Path(self.controller.runtime_dir) / "ownership" / "solo.json").exists())

    def test_child_discovered_after_spawn_is_tracked(self):
        def spawn_hook(backend, argv, cwd, log_path):
            wrapper = backend.add_proc(exe=argv[0], argv=argv)
            return FakeHandle(backend, backend.info_for(wrapper), wrapper.pid)

        self.backend.spawn_hook = spawn_hook
        resp = self.client.post("/api/solo/start")
        self.assertEqual(resp.status_code, 200)
        wrapper = [p for p in self.backend.procs.values() if p.argv == ["C:/fake/solo/run.exe", "--port", str(SOLO_PORT)]][0]
        # Child appears after the initial ownership record was written.
        child = self.backend.add_proc(exe="C:/fake/late-child.exe", ppid=wrapper.pid)
        self.backend.bind_port(child.pid, SOLO_PORT)
        self.prober.set_tcp(SOLO_PORT, True)
        self.prober.set_http(f"http://127.0.0.1:{SOLO_PORT}/health", 200, "ok")
        refresh(self.app)
        record = json.loads(
            (Path(self.controller.runtime_dir) / "ownership" / "solo.json").read_text(encoding="utf-8")
        )
        self.assertEqual([d["pid"] for d in record["descendants"]], [child.pid])

        self.backend.exit_process(wrapper.pid, 0)
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["solo"]["state"], "ready")
        self.assertEqual(services["solo"]["ownership"], "managed")
        resp = self.client.post("/api/solo/stop")
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertFalse(self.backend.procs[child.pid].alive)

    def test_dashboard_restart_revalidates_existing_record(self):
        pid, _ = start_and_ready(self.app, self.backend, self.prober, "solo", SOLO_PORT)
        runtime = self.controller.runtime_dir
        # New app/controller on the same runtime dir, same simulated machine state.
        from app import create_app

        app2 = create_app(
            config=make_config(),
            root=ROOT,
            runtime_dir=runtime,
            backend=self.backend,
            prober=self.prober,
            clock=self.clock,
            start_monitor=False,
        )
        services = get_services(app2)
        self.assertEqual(services["solo"]["state"], "ready")
        self.assertEqual(services["solo"]["ownership"], "managed")
        client2 = app2.test_client()
        resp = client2.post("/api/solo/stop")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200, body)
        self.assertFalse(self.backend.procs[pid].alive)
        self.assertFalse((Path(runtime) / "ownership" / "solo.json").exists())

    def test_unverifiable_child_is_protected(self):
        def spawn_hook(backend, argv, cwd, log_path):
            wrapper = backend.add_proc(exe=argv[0], argv=argv)
            child = backend.add_proc(exe="C:/fake/child.exe", ppid=wrapper.pid)
            return FakeHandle(backend, backend.info_for(wrapper), wrapper.pid)

        self.backend.spawn_hook = spawn_hook
        resp = self.client.post("/api/solo/start")
        self.assertEqual(resp.status_code, 200)
        wrapper = [p for p in self.backend.procs.values() if p.argv == ["C:/fake/solo/run.exe", "--port", str(SOLO_PORT)]][0]
        child = [p for p in self.backend.procs.values() if p.ppid == wrapper.pid][0]
        self.backend.bind_port(child.pid, SOLO_PORT)
        self.prober.set_tcp(SOLO_PORT, True)
        self.prober.set_http(f"http://127.0.0.1:{SOLO_PORT}/health", 200, "ok")
        child.denied = True
        refresh(self.app)
        source = get_services(self.app)
        self.assertEqual(source["solo"]["ownership"], "managed")
        self.assertEqual(source["solo"]["state"], "ready")
        self.assertFalse(source["solo"]["can_stop"])
        self.assertEqual(source["solo"]["reason"], "process-unverified")

        resp = self.client.post("/api/solo/stop")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 409, body)
        self.assertEqual(body["reason"], "process-unverified")
        self.assertEqual(self.backend.kill_calls, [])
        self.assertEqual(self.backend.native_calls, [])
        self.assertTrue(self.backend.procs[wrapper.pid].alive)
        self.assertTrue(self.backend.procs[child.pid].alive)

        child.denied = False
        refresh(self.app)
        resp = self.client.post("/api/solo/stop")
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertFalse(self.backend.procs[wrapper.pid].alive)
        self.assertFalse(self.backend.procs[child.pid].alive)

    def test_unverifiable_root_is_not_managed(self):
        pid, _ = start_and_ready(self.app, self.backend, self.prober, "solo", SOLO_PORT)
        self.backend.procs[pid].denied = True
        refresh(self.app)
        services = get_services(self.app)
        self.assertEqual(services["solo"]["ownership"], "unknown")
        self.assertFalse(services["solo"]["can_stop"])
        resp = self.client.post("/api/solo/stop")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["reason"], "ownership-unknown")
        self.assertEqual(self.backend.kill_calls, [])
        self.assertTrue(self.backend.procs[pid].alive)

    def test_ownership_record_stores_fingerprint_not_raw_arguments(self):
        start_and_ready(self.app, self.backend, self.prober, "solo", SOLO_PORT)
        path = Path(self.controller.runtime_dir) / "ownership" / "solo.json"
        text = path.read_text(encoding="utf-8")
        record = json.loads(text)
        self.assertNotIn("argv", record)
        self.assertNotIn("cwd", record)
        self.assertNotIn("--alias", text)
        self.assertNotIn("--port", text)
        self.assertIn("argv_fingerprint", record)
        self.assertEqual(len(record["argv_fingerprint"]), 64)
        self.assertIn("create_time", record)
        self.assertIn("exe", record)
        self.assertEqual(
            set(record),
            {"version", "service_id", "pid", "create_time", "exe", "argv_fingerprint", "descendants"},
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)


class StateDamageTests(unittest.TestCase):
    def _app(self):
        return make_app()

    def test_damaged_ownership_record_blocks_stop_and_sibling_start(self):
        app, backend, prober, clock, tmp = self._app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        client = app.test_client()
        pid_a, _ = start_and_ready(app, backend, prober, "gpu-a", GPU_A_PORT)
        rec_path = Path(ctrl.runtime_dir) / "ownership" / "gpu-a.json"
        rec_path.write_text("{not json", encoding="utf-8")

        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertEqual(a["ownership"], "unknown")
        self.assertFalse(a["can_stop"])
        self.assertEqual(a["reason"], "state-record-damaged")
        blocked = client.post("/api/gpu-b/start")
        self.assertEqual(blocked.status_code, 409, blocked.get_json())
        self.assertEqual(backend.kill_calls, [])
        self.assertTrue(backend.procs[pid_a].alive)

    def test_unreadable_ownership_path_is_protected(self):
        app, backend, prober, clock, tmp = self._app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        pid_a, _ = start_and_ready(app, backend, prober, "gpu-a", GPU_A_PORT)
        rec_path = Path(ctrl.runtime_dir) / "ownership" / "gpu-a.json"
        rec_path.unlink()
        rec_path.mkdir()
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertEqual(a["ownership"], "unknown")
        self.assertFalse(a["can_stop"])
        self.assertIn(a["reason"], ("state-record-damaged", "process-unverified"))
        self.assertTrue(backend.procs[pid_a].alive)
        self.assertEqual(backend.kill_calls, [])

    def test_operator_resolve_requires_confirmation_and_refuses_live_endpoint(self):
        from app import create_app

        tmp = tempfile.TemporaryDirectory(prefix="dash resolve-")
        self.addCleanup(tmp.cleanup)
        runtime = Path(tmp.name)
        pending = runtime / "pending"
        pending.mkdir(parents=True, exist_ok=True)
        (pending / "gpu-a.json").write_text("{broken", encoding="utf-8")
        clock = FakeClock()
        backend = FakeBackend(clock)
        prober = FakeProber()
        app = create_app(
            config=make_config(),
            root=ROOT,
            runtime_dir=runtime,
            backend=backend,
            prober=prober,
            clock=clock,
            start_monitor=False,
        )
        ctrl = app.extensions["dashboard"].controller
        self.assertEqual(
            ctrl.pending_launches(),
            [{"service_id": "gpu-a", "phase": "damaged", "reason": "pending-record-damaged"}],
        )
        self.assertEqual(ctrl.resolve_unresolved_launch("gpu-a"), (False, "confirmation-required"))
        prober.set_tcp(GPU_A_PORT, True)
        self.assertEqual(
            ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True),
            (False, "endpoint-still-open"),
        )
        prober.set_tcp(GPU_A_PORT, False)
        self.assertEqual(
            ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True),
            (True, "resolved"),
        )
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertTrue(a["can_start"])
        self.assertEqual(a["state"], "stopped")

    def test_damaged_pending_record_blocks_group_without_launching(self):
        from app import create_app

        tmp = tempfile.TemporaryDirectory(prefix="dash damaged-")
        self.addCleanup(tmp.cleanup)
        runtime = Path(tmp.name)
        pending = runtime / "pending"
        pending.mkdir(parents=True, exist_ok=True)
        (pending / "gpu-a.json").write_text("{broken", encoding="utf-8")
        clock = FakeClock()
        backend = FakeBackend(clock)
        prober = FakeProber()
        app = create_app(
            config=make_config(),
            root=ROOT,
            runtime_dir=runtime,
            backend=backend,
            prober=prober,
            clock=clock,
            start_monitor=False,
        )
        client = app.test_client()
        refresh(app)
        a = get_services(app)["gpu-a"]
        self.assertFalse(a["can_start"])
        self.assertIn(a["reason"], ("pending-record-damaged", "state-record-damaged"))
        self.assertEqual(client.post("/api/gpu-a/start").status_code, 409)
        self.assertEqual(client.post("/api/gpu-b/start").status_code, 409)
        self.assertEqual(backend.spawn_calls, [])
        self.assertEqual(backend.kill_calls, [])


class RecoveryGapTests(unittest.TestCase):
    """Phase 1.6: live pending identity, guarded cleanup, runtime lock."""

    def _pending_payload(self, pid, create_time, exe, launch_id="launch-1", phase="active"):
        cfg = make_config()
        svc = next(s for s in cfg["services"] if s["id"] == "gpu-a")
        clock = FakeClock()
        rec = {
            "version": 1,
            "launch_id": launch_id,
            "service_id": "gpu-a",
            "group_key": "group:gpu",
            "fingerprint": argv_fingerprint(svc["start"], svc.get("cwd")),
            "phase": phase,
            "started_at": clock.now(),
            "deadline": clock.now() + 25.0,
        }
        if pid is not None:
            rec["pid"] = pid
            if create_time is not None:
                rec["create_time"] = create_time
            if exe is not None:
                rec["exe"] = exe
        return rec

    def _write_pending(self, runtime, rec, sid="gpu-a"):
        pending = Path(runtime) / "pending"
        pending.mkdir(parents=True, exist_ok=True)
        path = pending / f"{sid}.json"
        path.write_text(json.dumps(rec), encoding="utf-8")
        return path

    def _fresh_with_pending(self, rec):
        import app as app_module

        tmp = tempfile.TemporaryDirectory(prefix="dash recovery-")
        self.addCleanup(tmp.cleanup)
        runtime = Path(tmp.name)
        clock = FakeClock()
        backend = FakeBackend(clock)
        prober = FakeProber()
        path = self._write_pending(runtime, rec)
        before = path.read_bytes()
        app = app_module.create_app(
            config=make_config(),
            root=ROOT,
            runtime_dir=runtime,
            backend=backend,
            prober=prober,
            clock=clock,
            start_monitor=False,
        )
        ctrl = app.extensions["dashboard"].controller
        return app, ctrl, backend, prober, clock, runtime, path, before

    def _assert_no_destructive(self, backend, spawns=None):
        self.assertEqual(backend.kill_calls, [])
        self.assertEqual(backend.native_calls, [])
        if spawns is not None:
            self.assertEqual(len(backend.spawn_calls), spawns)

    def test_reproduction_a_resolve_fresh_controller_cannot_clear_live_pending(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        with mock.patch.object(ctrl.store, "save_atomic", side_effect=OSError("disk full")):
            resp = app.test_client().post("/api/gpu-a/start")
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.get_json()["reason"], "ownership-save-failed")
        self.assertEqual(len(backend.spawn_calls), 1)
        proc = next(p for p in backend.procs.values() if p.alive)
        self.assertFalse(prober.tcp("127.0.0.1", GPU_A_PORT))
        runtime = Path(ctrl.runtime_dir)
        pending_path = runtime / "pending" / "gpu-a.json"
        self.assertTrue(pending_path.exists())
        record = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertEqual(record["pid"], proc.pid)
        self.assertIn("create_time", record)
        self.assertTrue(record["exe"])
        self.assertFalse((runtime / "ownership" / "gpu-a.json").exists())
        pending_before = pending_path.read_bytes()

        # Fresh controller, no refresh/status/start before resolve: reproduces CLI.
        fresh, _, _, _, _ = make_app(
            backend=backend, prober=prober, clock=clock, runtime_dir=str(runtime)
        )
        fresh_ctrl = fresh.extensions["dashboard"].controller
        ok, reason = fresh_ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
        self.assertFalse(ok)
        self.assertEqual(reason, "pending-process-still-running")
        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertEqual(backend.kill_calls, [])
        self.assertEqual(backend.native_calls, [])
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertTrue(backend.procs[proc.pid].alive)

        third, _, _, _, _ = make_app(
            backend=backend, prober=prober, clock=clock, runtime_dir=str(runtime)
        )
        blocked = third.test_client().post("/api/gpu-b/start")
        self.assertEqual(blocked.status_code, 409, blocked.get_json())
        self.assertEqual(len(backend.spawn_calls), 1)
        self.assertTrue(backend.procs[proc.pid].alive)

    def test_resolve_refuses_attached_live_handle_before_any_refresh(self):
        app, backend, prober, clock, tmp = make_app()
        self.addCleanup(tmp.cleanup)
        ctrl = app.extensions["dashboard"].controller
        with mock.patch.object(ctrl.store, "save_atomic", side_effect=OSError("disk full")):
            resp = app.test_client().post("/api/gpu-a/start")
        self.assertEqual(resp.status_code, 500)
        pending_path = Path(ctrl.runtime_dir) / "pending" / "gpu-a.json"
        before = pending_path.read_bytes()
        ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
        self.assertEqual((ok, reason), (False, "pending-process-still-running"))
        self.assertEqual(pending_path.read_bytes(), before)
        self._assert_no_destructive(backend, spawns=1)

    def test_resolve_missing_confirmation_never_changes_state(self):
        proc = FakeProc(pid=9001, create_time=123.0, exe="C:/fake/gpu-a/serve.exe", alive=True)
        # use helper backend after pending write
        from app import create_app

        with tempfile.TemporaryDirectory(prefix="dash confirm-") as td:
            runtime = Path(td)
            clock = FakeClock()
            backend = FakeBackend(clock)
            prober = FakeProber()
            # construct matching proc through backend API
            p = backend.add_proc(exe="C:/fake/gpu-a/serve.exe", alive=True)
            path = self._write_pending(
                runtime, self._pending_payload(p.pid, p.create_time, p.exe)
            )
            before = path.read_bytes()
            app = create_app(
                config=make_config(),
                root=ROOT,
                runtime_dir=runtime,
                backend=backend,
                prober=prober,
                clock=clock,
                start_monitor=False,
            )
            ctrl = app.extensions["dashboard"].controller
            ok, reason = ctrl.resolve_unresolved_launch("gpu-a")
            self.assertEqual((ok, reason), (False, "confirmation-required"))
            self.assertEqual(path.read_bytes(), before)
            self._assert_no_destructive(backend, spawns=0)
            self.assertTrue(backend.procs[p.pid].alive)

    def test_resolve_refuses_live_pending_only_pid_even_without_port(self):
        rec_holder = {}
        p = None

        def make_rec():
            return self._pending_payload(p.pid, p.create_time, p.exe)

        # build via direct temp so backend/proc available to helper
        from app import create_app

        with tempfile.TemporaryDirectory(prefix="dash livepend-") as td:
            runtime = Path(td)
            clock = FakeClock()
            backend = FakeBackend(clock)
            prober = FakeProber()
            p = backend.add_proc(exe="C:/fake/gpu-a/serve.exe", alive=True)
            path = self._write_pending(runtime, self._pending_payload(p.pid, p.create_time, p.exe))
            before = path.read_bytes()
            app = create_app(
                config=make_config(),
                root=ROOT,
                runtime_dir=runtime,
                backend=backend,
                prober=prober,
                clock=clock,
                start_monitor=False,
            )
            ctrl = app.extensions["dashboard"].controller
            self.assertFalse(prober.tcp("127.0.0.1", GPU_A_PORT))
            ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
            self.assertFalse(ok)
            self.assertEqual(reason, "pending-process-still-running")
            self.assertEqual(path.read_bytes(), before)
            self._assert_no_destructive(backend, spawns=0)
            self.assertTrue(backend.procs[p.pid].alive)

    def test_resolve_refuses_denied_lookup_and_incomplete_identity(self):
        from app import create_app

        for case in ("denied", "incomplete_ct", "incomplete_exe", "no_pid_active"):
            with self.subTest(case=case):
                with tempfile.TemporaryDirectory(prefix="dash denied-") as td:
                    runtime = Path(td)
                    clock = FakeClock()
                    backend = FakeBackend(clock)
                    prober = FakeProber()
                    if case == "denied":
                        p = backend.add_proc(
                            exe="C:/fake/gpu-a/serve.exe", alive=True, denied=True
                        )
                        rec = self._pending_payload(p.pid, p.create_time, "C:/fake/gpu-a/serve.exe")
                        expected = "unverified-process-may-be-running"
                    elif case == "incomplete_ct":
                        p = backend.add_proc(exe="C:/fake/gpu-a/serve.exe", alive=True)
                        rec = self._pending_payload(p.pid, None, p.exe)
                        expected = "unverified-process-may-be-running"
                    elif case == "incomplete_exe":
                        p = backend.add_proc(exe="C:/fake/gpu-a/serve.exe", alive=True)
                        rec = self._pending_payload(p.pid, p.create_time, None)
                        expected = "unverified-process-may-be-running"
                    else:
                        p = None
                        rec = self._pending_payload(None, None, None, phase="launched")
                        expected = "unverified-process-may-be-running"
                    path = self._write_pending(runtime, rec)
                    before = path.read_bytes()
                    app = create_app(
                        config=make_config(),
                        root=ROOT,
                        runtime_dir=runtime,
                        backend=backend,
                        prober=prober,
                        clock=clock,
                        start_monitor=False,
                    )
                    ctrl = app.extensions["dashboard"].controller
                    ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
                    self.assertEqual((ok, reason), (False, expected))
                    self.assertEqual(path.read_bytes(), before)
                    self._assert_no_destructive(backend, spawns=0)
                    if p is not None:
                        self.assertTrue(backend.procs[p.pid].alive)

    def test_resolve_reused_pid_is_not_treated_or_killed_as_original(self):
        from app import create_app

        for case in ("ct_mismatch", "exe_mismatch"):
            with self.subTest(case=case):
                with tempfile.TemporaryDirectory(prefix="dash reuse-") as td:
                    runtime = Path(td)
                    clock = FakeClock()
                    backend = FakeBackend(clock)
                    prober = FakeProber()
                    reused = backend.add_proc(exe="C:/other/unrelated.exe", alive=True, create_time=500.0)
                    if case == "ct_mismatch":
                        rec = self._pending_payload(reused.pid, 100.0, "C:/fake/gpu-a/serve.exe")
                    else:
                        rec = self._pending_payload(reused.pid, 500.0, "C:/fake/gpu-a/serve.exe")
                    path = self._write_pending(runtime, rec)
                    app = create_app(
                        config=make_config(),
                        root=ROOT,
                        runtime_dir=runtime,
                        backend=backend,
                        prober=prober,
                        clock=clock,
                        start_monitor=False,
                    )
                    ctrl = app.extensions["dashboard"].controller
                    ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
                    self.assertEqual((ok, reason), (True, "resolved"))
                    self.assertFalse(path.exists())
                    self._assert_no_destructive(backend, spawns=0)
                    self.assertTrue(backend.procs[reused.pid].alive)

    def test_resolve_refuses_surviving_child_of_gone_wrapper(self):
        from app import create_app

        with tempfile.TemporaryDirectory(prefix="dash child-") as td:
            runtime = Path(td)
            clock = FakeClock()
            backend = FakeBackend(clock)
            prober = FakeProber()
            wrapper = backend.add_proc(
                exe="cmd.exe", alive=False, argv=["cmd", "/c", "x"], create_time=200.0
            )
            child = backend.add_proc(
                exe="C:/fake/child.exe", ppid=wrapper.pid, alive=True, create_time=201.0
            )
            rec = self._pending_payload(wrapper.pid, wrapper.create_time, wrapper.exe)
            path = self._write_pending(runtime, rec)
            before = path.read_bytes()
            app = create_app(
                config=make_config(),
                root=ROOT,
                runtime_dir=runtime,
                backend=backend,
                prober=prober,
                clock=clock,
                start_monitor=False,
            )
            ctrl = app.extensions["dashboard"].controller
            ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
            self.assertEqual((ok, reason), (False, "child-process-still-running"))
            self.assertEqual(path.read_bytes(), before)
            self._assert_no_destructive(backend, spawns=0)
            self.assertTrue(backend.procs[child.pid].alive)

    def test_resolve_refuses_open_endpoint_with_pending_identity(self):
        from app import create_app

        with tempfile.TemporaryDirectory(prefix="dash endpoint-") as td:
            runtime = Path(td)
            clock = FakeClock()
            backend = FakeBackend(clock)
            prober = FakeProber()
            rec = self._pending_payload(999999, 123.0, "C:/fake/gpu-a/gone.exe")
            path = self._write_pending(runtime, rec)
            before = path.read_bytes()
            prober.set_tcp(GPU_A_PORT, True)
            app = create_app(
                config=make_config(),
                root=ROOT,
                runtime_dir=runtime,
                backend=backend,
                prober=prober,
                clock=clock,
                start_monitor=False,
            )
            ctrl = app.extensions["dashboard"].controller
            ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
            self.assertEqual((ok, reason), (False, "endpoint-still-open"))
            self.assertEqual(path.read_bytes(), before)
            self._assert_no_destructive(backend, spawns=0)

    def test_resolve_refuses_replaced_record(self):
        from app import create_app

        with tempfile.TemporaryDirectory(prefix="dash replace-") as td:
            runtime = Path(td)
            clock = FakeClock()
            backend = FakeBackend(clock)
            prober = FakeProber()
            rec = self._pending_payload(999999, 123.0, "C:/fake/gpu-a/gone.exe", launch_id="launch-1")
            path = self._write_pending(runtime, rec)
            app = create_app(
                config=make_config(),
                root=ROOT,
                runtime_dir=runtime,
                backend=backend,
                prober=prober,
                clock=clock,
                start_monitor=False,
            )
            ctrl = app.extensions["dashboard"].controller
            orig = ctrl._endpoints_released

            def replace(svc):
                self._write_pending(
                    runtime,
                    self._pending_payload(
                        999999, 123.0, "C:/fake/gpu-a/gone.exe", launch_id="launch-2"
                    ),
                )
                return orig(svc)

            with mock.patch.object(ctrl, "_endpoints_released", side_effect=replace):
                ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
            self.assertEqual((ok, reason), (False, "pending-record-changed"))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["launch_id"], "launch-2")
            self._assert_no_destructive(backend, spawns=0)

    def test_resolve_cleanup_failure_keeps_conservative_block(self):
        from app import create_app

        with tempfile.TemporaryDirectory(prefix="dash cleanfail-") as td:
            runtime = Path(td)
            clock = FakeClock()
            backend = FakeBackend(clock)
            prober = FakeProber()
            rec = self._pending_payload(999999, 123.0, "C:/fake/gpu-a/gone.exe")
            path = self._write_pending(runtime, rec)
            before = path.read_bytes()
            app = create_app(
                config=make_config(),
                root=ROOT,
                runtime_dir=runtime,
                backend=backend,
                prober=prober,
                clock=clock,
                start_monitor=False,
            )
            ctrl = app.extensions["dashboard"].controller
            with mock.patch.object(
                ctrl.pending_store, "remove", side_effect=OSError("access denied")
            ):
                ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
                self.assertEqual((ok, reason), (False, "state-cleanup-failed"))
                self.assertEqual(path.read_bytes(), before)
                self._assert_no_destructive(backend, spawns=0)
                refresh(app)
                cards = get_services(app)
                self.assertFalse(cards["gpu-a"]["can_start"])
                self.assertFalse(cards["gpu-b"]["can_start"])
                resp = app.test_client().post("/api/gpu-b/start")
                self.assertEqual(resp.status_code, 409, resp.get_json())
                self._assert_no_destructive(backend, spawns=0)
            # Legitimate retry once filesystem permits cleanup succeeds.
            ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
            self.assertEqual((ok, reason), (True, "resolved"))
            self.assertFalse(path.exists())
            refresh(app)
            self.assertTrue(get_services(app)["gpu-a"]["can_start"])

    def test_resolve_unreadable_pending_is_not_absent(self):
        from app import create_app

        with tempfile.TemporaryDirectory(prefix="dash unreadable-") as td:
            runtime = Path(td)
            clock = FakeClock()
            backend = FakeBackend(clock)
            prober = FakeProber()
            rec = self._pending_payload(999999, 123.0, "C:/fake/gpu-a/gone.exe")
            path = self._write_pending(runtime, rec)
            before = path.read_bytes()
            app = create_app(
                config=make_config(),
                root=ROOT,
                runtime_dir=runtime,
                backend=backend,
                prober=prober,
                clock=clock,
                start_monitor=False,
            )
            ctrl = app.extensions["dashboard"].controller
            with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
                ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
            self.assertEqual((ok, reason), (False, "pending-record-unreadable"))
            self.assertEqual(path.read_bytes(), before)
            self._assert_no_destructive(backend, spawns=0)

    def test_resolve_directory_pending_path_fails_conservatively(self):
        from app import create_app

        with tempfile.TemporaryDirectory(prefix="dash dirpend-") as td:
            runtime = Path(td)
            clock = FakeClock()
            backend = FakeBackend(clock)
            prober = FakeProber()
            pending = runtime / "pending"
            pending.mkdir(parents=True, exist_ok=True)
            path = pending / "gpu-a.json"
            path.mkdir()
            app = create_app(
                config=make_config(),
                root=ROOT,
                runtime_dir=runtime,
                backend=backend,
                prober=prober,
                clock=clock,
                start_monitor=False,
            )
            ctrl = app.extensions["dashboard"].controller
            ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
            self.assertFalse(ok)
            self.assertIn(reason, ("state-cleanup-failed", "pending-record-damaged"))
            self.assertTrue(path.is_dir())
            self._assert_no_destructive(backend, spawns=0)
            # refresh must still block, not treat it as absent
            refresh(app)
            self.assertFalse(get_services(app)["gpu-a"]["can_start"])

    def test_resolve_confirmed_clean_exit_clears_launch_for_operator(self):
        from app import create_app

        with tempfile.TemporaryDirectory(prefix="dash cleanexit-") as td:
            runtime = Path(td)
            clock = FakeClock()
            backend = FakeBackend(clock)
            prober = FakeProber()
            rec = self._pending_payload(999999, 123.0, "C:/fake/gpu-a/gone.exe")
            path = self._write_pending(runtime, rec)
            app = create_app(
                config=make_config(),
                root=ROOT,
                runtime_dir=runtime,
                backend=backend,
                prober=prober,
                clock=clock,
                start_monitor=False,
            )
            ctrl = app.extensions["dashboard"].controller
            ok, reason = ctrl.resolve_unresolved_launch("gpu-a", confirm_shutdown=True)
            self.assertEqual((ok, reason), (True, "resolved"))
            self.assertFalse(path.exists())
            self._assert_no_destructive(backend, spawns=0)
            refresh(app)
            self.assertTrue(get_services(app)["gpu-a"]["can_start"])
            resp = app.test_client().post("/api/gpu-a/start")
            self.assertEqual(resp.status_code, 200, resp.get_json())
            self.assertEqual(len(backend.spawn_calls), 1)


class RuntimeLockTests(unittest.TestCase):
    def test_cross_process_lock_blocks_cli_and_independent_runtime_works(self):
        with tempfile.TemporaryDirectory(prefix="dash lock-a-") as a, tempfile.TemporaryDirectory(
            prefix="dash lock-b-"
        ) as b:
            marker = Path(a) / "locked.txt"
            code = (
                "import os, sys, time; sys.path.insert(0, sys.argv[1]); "
                "from ownership import RuntimeLock; "
                "lock = RuntimeLock(sys.argv[2]); assert lock.acquire(); "
                "open(sys.argv[3], 'w').write('locked'); "
                "deadline = time.time() + 30\n"
                "while time.time() < deadline and not os.path.exists(sys.argv[4]):\n"
                "    time.sleep(0.05)\n"
                "lock.release()"
            )
            stop_marker = Path(a) / "stop.txt"
            base_python = getattr(sys, "_base_executable", sys.executable)
            proc = subprocess.Popen(
                [base_python, "-c", code, str(ROOT), a, str(marker), str(stop_marker)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.time() + 10
                while time.time() < deadline and not marker.exists():
                    if proc.poll() is not None:
                        self.fail("lock holder exited early: " + (proc.stderr.read() or ""))
                    time.sleep(0.05)
                self.assertTrue(marker.exists(), "lock holder did not acquire lock")
                from ownership import RuntimeLock

                contended = RuntimeLock(a)
                self.assertFalse(contended.acquire())
                unrelated = RuntimeLock(b)
                self.assertTrue(unrelated.acquire())
                unrelated.release()

                from app import run_resolution

                ok, reason = run_resolution(
                    make_config(), ROOT, "gpu-a", True, runtime_dir=a
                )
                self.assertEqual((ok, reason), (False, "dashboard-running"))
            finally:
                stop_marker.write_text("stop", encoding="utf-8")
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                if proc.stderr is not None:
                    proc.stderr.close()
            # After holder exit the same runtime lock is acquirable again.
            from ownership import RuntimeLock

            after = RuntimeLock(a)
            self.assertTrue(after.acquire())
            after.release()

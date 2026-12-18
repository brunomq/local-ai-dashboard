"""Windows integration: disposable processes on ephemeral loopback ports only."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

import psutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import validate_config  # noqa: E402
from fakes import ROOT  # noqa: E402
from manager import Controller, Prober, RealClock  # noqa: E402
from ownership import RealBackend  # noqa: E402

SERVER_SOURCE = """\
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1])

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"ok": True, "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass

ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
"""


DELAY_SERVER_SOURCE = """\
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1])
PIDFILE = sys.argv[2]
DELAY = float(sys.argv[3])
with open(PIDFILE, "w", encoding="utf-8") as fh:
    fh.write(str(os.getpid()))
time.sleep(DELAY)

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass

ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
"""


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http_ok(url, timeout=1.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def wait_http(url, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if http_ok(url, 0.5):
            return True
        time.sleep(0.05)
    return False


def port_closed(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return False
    except OSError:
        return True


@unittest.skipUnless(os.name == "nt", "Windows-only integration test")
class WindowsIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dash win int "))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.server_py = self.tmp / "fake server.py"
        self.server_py.write_text(SERVER_SOURCE, encoding="utf-8")
        self.procs = []
        self.owned_pids = []
        self.controllers = []

    def _kill_owned_pid(self, pid):
        try:
            proc = psutil.Process(int(pid))
            if proc.is_running():
                proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass

    def tearDown(self):
        # Clean up only fixture-owned processes: tracked PIDs and verified
        # ownership-record PIDs created under this test's temporary state dir.
        owned = set(int(p) for p in self.owned_pids)
        own_dir = self.tmp / "state" / "ownership"
        if own_dir.is_dir():
            for path in own_dir.glob("*.json"):
                try:
                    rec = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                entries = [rec] + list(rec.get("descendants") or [])
                for entry in entries:
                    try:
                        proc = psutil.Process(int(entry.get("pid")))
                        if abs(proc.create_time() - float(entry.get("create_time", 0))) <= 0.05:
                            owned.add(proc.pid)
                    except Exception:
                        pass
        for pid in owned:
            self._kill_owned_pid(pid)
        for proc in self.procs:
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            except Exception:
                pass
        for ctrl in self.controllers:
            try:
                ctrl.backend.reap()
            except Exception:
                pass
        time.sleep(0.1)

    def _spawn_unrelated(self, port):
        proc = subprocess.Popen(
            [sys.executable, str(self.server_py), str(port)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs.append(proc)
        self.assertTrue(wait_http(f"http://127.0.0.1:{port}/health"), "unrelated listener failed")
        return proc

    def _controller(self, start_argv, port, service_id, startup_timeout=None):
        raw = {
            "dashboard": {
                "host": "127.0.0.1",
                "port": free_port(),
                "poll_seconds": 0.2,
                "startup_timeout_seconds": 15,
                "stop_timeout_seconds": 8,
            },
            "services": [
                {
                    "id": service_id,
                    "name": "Windows test service",
                    "cwd": str(self.tmp),
                    "start": start_argv,
                    "health_urls": [f"http://127.0.0.1:{port}/health"],
                    "web_url": f"http://127.0.0.1:{port}/",
                    "log": "logs/win-test.log",
                }
            ],
        }
        if startup_timeout is not None:
            raw["services"][0]["startup_timeout_seconds"] = startup_timeout
        cfg = validate_config(raw, example_mode=False, source="windows-test")
        cfg["_meta"] = {"example_mode": False, "source": "windows-test"}
        ctrl = Controller(
            cfg,
            root=self.tmp,
            runtime_dir=self.tmp / "state",
            backend=RealBackend(),
            prober=Prober(),
            clock=RealClock(),
        )
        self.controllers.append(ctrl)
        return ctrl

    def _start_ready_stop(self, ctrl, service_id, port):
        services = ctrl.observe_cycle()
        self.assertEqual(services[0]["state"], "stopped")
        code, body = ctrl.request_start(service_id)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["state"], "starting")

        deadline = time.time() + 15
        last = None
        while time.time() < deadline:
            last = ctrl.observe_cycle()[0]
            if last["state"] == "ready":
                break
            time.sleep(0.1)
        self.assertEqual(last["state"], "ready", last)
        self.assertEqual(last["ownership"], "managed", last)
        self.assertTrue(http_ok(f"http://127.0.0.1:{port}/health", 1.0))
        self.assertTrue((self.tmp / "state" / "ownership" / f"{service_id}.json").exists())

        code, body = ctrl.request_stop(service_id)
        self.assertEqual(code, 200, body)
        self.assertTrue(body["stopped"])
        self.assertTrue(port_closed(port), f"port {port} still open after verified stop")
        self.assertFalse((self.tmp / "state" / "ownership" / f"{service_id}.json").exists())

    def test_batch_wrapper_with_spaces_and_unrelated_listener_isolated(self):
        port = free_port()
        unrelated_port = free_port()
        unrelated = self._spawn_unrelated(unrelated_port)

        bat = self.tmp / "run service.bat"
        bat.write_text(
            "@echo off\r\n"
            f'"{sys.executable}" "{self.server_py}" %1\r\n',
            encoding="utf-8",
        )
        ctrl = self._controller(["cmd", "/c", str(bat), str(port)], port, "win-svc")
        self._start_ready_stop(ctrl, "win-svc", port)

        # Unrelated listener is still alive and answering after the stop.
        self.assertIsNone(unrelated.poll(), "unrelated listener was terminated")
        self.assertTrue(http_ok(f"http://127.0.0.1:{unrelated_port}/health", 1.0))

    def test_detached_wrapper_child_slow_bind_is_protected_and_cleaned(self):
        port = free_port()
        unrelated_port = free_port()
        unrelated = self._spawn_unrelated(unrelated_port)
        delay_server = self.tmp / "delay server.py"
        delay_server.write_text(DELAY_SERVER_SOURCE, encoding="utf-8")
        pidfile = self.tmp / "delayed child.pid"
        bat = self.tmp / "detach wrapper.bat"
        bat.write_text(
            "@echo off\r\n"
            f'start "" /b "{sys.executable}" "{delay_server}" {port} "{pidfile}" 1.5\r\n',
            encoding="utf-8",
        )
        ctrl = self._controller(
            ["cmd", "/c", str(bat)], port, "win-slow", startup_timeout=1.0
        )
        child_pid = None
        try:
            code, body = ctrl.request_start("win-slow")
            self.assertEqual(code, 200, body)
            deadline = time.time() + 12
            while time.time() < deadline and not pidfile.exists():
                time.sleep(0.05)
            self.assertTrue(pidfile.exists(), "detached child never wrote its pid file")
            child_pid = int(pidfile.read_text(encoding="utf-8").strip())
            self.owned_pids.append(child_pid)
            self.assertTrue(wait_http(f"http://127.0.0.1:{port}/health", 12.0))

            # Keep observing past the short startup timeout; the wrapper exits
            # before the child binds, so the launch must never be marked failed.
            last = None
            for _ in range(16):
                time.sleep(0.2)
                last = ctrl.observe_cycle()[0]
            self.assertIsNotNone(last)
            self.assertNotIn(last["state"], ("failed", "stopped"), last)
            self.assertIn(last["ownership"], ("unknown", "managed"), last)
            self.assertTrue(psutil.pid_exists(child_pid))
            self.assertTrue(http_ok(f"http://127.0.0.1:{port}/health", 1.0))
            self.assertIsNone(unrelated.poll(), "unrelated listener was terminated")
            self.assertTrue(http_ok(f"http://127.0.0.1:{unrelated_port}/health", 1.0))
            if last["ownership"] == "unknown":
                self.assertFalse(last["can_stop"])
                self.assertEqual(last["reason"], "launcher-exited-unverified")
        finally:
            if child_pid is not None:
                self._kill_owned_pid(child_pid)
                deadline = time.time() + 8
                while time.time() < deadline and not port_closed(port):
                    time.sleep(0.1)
                self.assertTrue(port_closed(port), "fixture child did not release its port")
            self.assertIsNone(unrelated.poll(), "unrelated listener should still be alive")

    @unittest.skipUnless(shutil.which("py") is not None, "py launcher not available")
    def test_py_launcher_and_absolute_python_resolution(self):
        port = free_port()
        ctrl = self._controller(["py", "-3", str(self.server_py), str(port)], port, "win-py")
        self._start_ready_stop(ctrl, "win-py", port)

        port2 = free_port()
        ctrl2 = self._controller(
            [sys.executable, str(self.server_py), str(port2)], port2, "win-abs"
        )
        self._start_ready_stop(ctrl2, "win-abs", port2)


if __name__ == "__main__":
    unittest.main(verbosity=2)

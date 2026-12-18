"""Synthetic test fixtures for the Local AI Dashboard.

All fixtures are synthetic — never derived from a real host configuration.
"""
from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import validate_config  # noqa: E402
from manager import Controller, HttpResult  # noqa: E402
from ownership import ProcessInfo, SpawnError  # noqa: E402

SHARED_PORT = 18087
GPU_A_PORT = 18002
GPU_B_PORT = 18003
SOLO_PORT = 18004


def raw_config():
    return {
        "dashboard": {
            "host": "127.0.0.1",
            "port": 8899,
            "poll_seconds": 1,
            "startup_timeout_seconds": 25,
            "stop_timeout_seconds": 10,
        },
        "services": [
            {
                "id": "model-a",
                "name": "Model A",
                "group": "llm",
                "cwd": "C:/fake/llm-a",
                "start": ["C:/fake/llm-a/server.exe", "--alias", "alpha-model"],
                "aliases": ["alpha-model"],
                "health_urls": [f"http://127.0.0.1:{SHARED_PORT}/v1/models"],
                "web_url": f"http://127.0.0.1:{SHARED_PORT}/",
                "log": "logs/model-a.log",
            },
            {
                "id": "model-b",
                "name": "Model B",
                "group": "llm",
                "cwd": "C:/fake/llm-b",
                "start": ["C:/fake/llm-b/server.exe", "--alias", "beta-model"],
                "aliases": ["beta-model"],
                "health_urls": [f"http://127.0.0.1:{SHARED_PORT}/v1/models"],
                "web_url": f"http://127.0.0.1:{SHARED_PORT}/",
                "log": "logs/model-b.log",
            },
            {
                "id": "gpu-a",
                "name": "GPU A",
                "group": "gpu",
                "cwd": "C:/fake/gpu-a",
                "start": ["C:/fake/gpu-a/serve.exe", "--port", str(GPU_A_PORT)],
                "health_urls": [f"http://127.0.0.1:{GPU_A_PORT}/health"],
                "web_url": f"http://127.0.0.1:{GPU_A_PORT}/",
                "log": "logs/gpu-a.log",
            },
            {
                "id": "gpu-b",
                "name": "GPU B",
                "group": "gpu",
                "cwd": "C:/fake/gpu-b",
                "start": ["C:/fake/gpu-b/serve.exe", "--port", str(GPU_B_PORT)],
                "health_urls": [f"http://127.0.0.1:{GPU_B_PORT}/health"],
                "web_url": f"http://127.0.0.1:{GPU_B_PORT}/",
                "log": "logs/gpu-b.log",
            },
            {
                "id": "solo",
                "name": "Solo",
                "cwd": "C:/fake/solo",
                "start": ["C:/fake/solo/run.exe", "--port", str(SOLO_PORT)],
                "health_urls": [f"http://127.0.0.1:{SOLO_PORT}/health"],
                "web_url": f"http://127.0.0.1:{SOLO_PORT}/",
                "log": "logs/solo.log",
            },
        ],
    }


def make_config():
    cfg = validate_config(raw_config(), example_mode=False, source="synthetic")
    cfg["_meta"] = {"example_mode": False, "source": "synthetic"}
    return cfg


class FakeClock:
    def __init__(self, start=1_700_000_000.0):
        self._now = float(start)

    def now(self):
        return self._now

    def sleep(self, seconds):
        self._now += max(0.0, float(seconds))

    def advance(self, seconds):
        self._now += float(seconds)


class FakeProber:
    """Network double: every call is in-memory and counted."""

    def __init__(self):
        self.open_ports = set()
        self.routes = {}  # (method, url) -> HttpResult | callable
        self.tcp_calls = []
        self.http_calls = []

    def set_tcp(self, port, is_open=True, host="127.0.0.1"):
        key = (host, int(port))
        if is_open:
            self.open_ports.add(key)
        else:
            self.open_ports.discard(key)

    def set_http(self, url, status=200, text="", method="GET"):
        self.routes[(method.upper(), url)] = HttpResult(status, text, None)

    def set_error(self, url, error="timeout", method="GET"):
        self.routes[(method.upper(), url)] = HttpResult(None, "", error)

    def set_models(self, port, model_ids, host="127.0.0.1", status=200):
        body = json.dumps({"data": [{"id": mid} for mid in model_ids]})
        self.set_http(f"http://{host}:{port}/v1/models", status=status, text=body)

    def tcp(self, host, port, timeout=0.15):
        self.tcp_calls.append((host, int(port)))
        return (host, int(port)) in self.open_ports

    def http_get(self, url, timeout=2.0, method="GET"):
        method = method.upper()
        self.http_calls.append((method, url))
        handler = self.routes.get((method, url))
        if handler is None:
            return HttpResult(None, "", "conn")
        if callable(handler):
            return handler(url, timeout, method)
        return handler

    def reset_counts(self):
        self.tcp_calls.clear()
        self.http_calls.clear()

    def http_call_count(self, url, method="GET"):
        return sum(1 for m, u in self.http_calls if u == url and m == method.upper())


@dataclass
class FakeProc:
    pid: int
    create_time: float
    exe: str
    ppid: int = 0
    name: str = "fake"
    alive: bool = True
    exit_code: int | None = None
    denied: bool = False
    resists_kill: bool = False
    argv: list = field(default_factory=list)


class FakeHandle:
    def __init__(self, backend, info, pid):
        self.backend = backend
        self.info = info
        self.pid = pid

    def poll(self):
        proc = self.backend.procs.get(self.pid)
        if proc is None:
            return 0
        if proc.alive:
            return None
        return proc.exit_code if proc.exit_code is not None else 0


class FakeBackend:
    """In-memory process backend; real OS calls are impossible here."""

    def __init__(self, clock):
        self.clock = clock
        self.procs: dict[int, FakeProc] = {}
        self._next_pid = 5000
        self._next_ct = 100.0
        self.spawn_calls = []
        self.kill_calls = []
        self.native_calls = []
        self.spawn_error = None
        self.spawn_hook = None
        self.native_stop_handler = None
        self.invalid_launch = {}  # service id -> reason
        self.launch_validated = []
        self.prober = None
        self.port_map = {}  # pid -> (port, host)

    def bind_port(self, pid, port, host="127.0.0.1"):
        self.port_map[int(pid)] = (int(port), host)

    def _release_ports(self, proc):
        if self.prober is None:
            return
        mapped = self.port_map.pop(proc.pid, None)
        if mapped is not None:
            port, host = mapped
            self.prober.set_tcp(port, False, host=host)

    def add_proc(self, exe, *, ppid=0, alive=True, create_time=None, denied=False, argv=None, exit_code=None):
        pid = self._next_pid
        self._next_pid += 1
        if create_time is None:
            self._next_ct += 1.0
            create_time = self._next_ct
        proc = FakeProc(
            pid=pid,
            create_time=float(create_time),
            exe=exe,
            ppid=ppid,
            alive=alive,
            exit_code=exit_code,
            denied=denied,
            argv=list(argv or []),
        )
        self.procs[pid] = proc
        return proc

    def info_for(self, proc: FakeProc) -> ProcessInfo:
        return ProcessInfo(
            pid=proc.pid,
            create_time=proc.create_time,
            exe=proc.exe,
            ppid=proc.ppid,
            name=proc.name,
        )

    def spawn(self, argv, *, cwd=None, log_path=None):
        self.spawn_calls.append({"argv": list(argv), "cwd": cwd, "log_path": log_path})
        if self.spawn_error:
            raise SpawnError(self.spawn_error)
        if self.spawn_hook is not None:
            return self.spawn_hook(self, argv, cwd, log_path)
        proc = self.add_proc(exe=argv[0], argv=argv)
        return FakeHandle(self, self.info_for(proc), proc.pid)

    def spawn_default(self, argv, cwd=None, log_path=None):
        proc = self.add_proc(exe=argv[0], argv=argv)
        return FakeHandle(self, self.info_for(proc), proc.pid)

    def lookup(self, pid):
        proc = self.procs.get(int(pid))
        if proc is None:
            return "gone", None
        if proc.denied:
            return "denied", None
        if not proc.alive:
            return "gone", None
        return "ok", self.info_for(proc)

    def children(self, pid, min_create_time=0.0):
        out = []
        roots = [int(pid)]
        changed = True
        while changed:
            changed = False
            for proc in self.procs.values():
                if proc.alive and proc.ppid in roots and proc.pid not in roots:
                    roots.append(proc.pid)
                    changed = True
        for proc in self.procs.values():
            if (
                proc.alive
                and proc.pid in roots
                and proc.pid != int(pid)
                and float(proc.create_time) >= float(min_create_time or 0.0) - 0.05
            ):
                out.append(self.info_for(proc))
        return out

    def reap(self):
        return None

    def kill(self, pid):
        pid = int(pid)
        self.kill_calls.append(pid)
        proc = self.procs.get(pid)
        if proc is not None and proc.alive and not proc.resists_kill:
            proc.alive = False
            proc.exit_code = -9
            self._release_ports(proc)

    def run_native_stop(self, argv, cwd, timeout):
        self.native_calls.append({"argv": list(argv), "cwd": cwd, "timeout": timeout})
        if self.native_stop_handler is not None:
            return self.native_stop_handler(self, argv, cwd, timeout)
        return {"ran": True, "returncode": 0, "timed_out": False, "error": None}

    def validate_launch(self, service, root):
        self.launch_validated.append(service["id"])
        return self.invalid_launch.get(service["id"])

    # convenience for tests
    def exit_process(self, pid, code=0):
        proc = self.procs[int(pid)]
        proc.alive = False
        proc.exit_code = code
        self._release_ports(proc)


def make_controller(backend=None, prober=None, clock=None, runtime_dir=None, config=None, root=None):
    clock = clock or FakeClock()
    backend = backend or FakeBackend(clock)
    prober = prober or FakeProber()
    backend.prober = prober
    tmp = None
    if runtime_dir is None:
        tmp = tempfile.TemporaryDirectory(prefix="dash-test-")
        runtime_dir = tmp.name
    controller = Controller(
        config or make_config(),
        root=Path(root) if root else ROOT,
        runtime_dir=runtime_dir,
        backend=backend,
        prober=prober,
        clock=clock,
    )
    return controller, backend, prober, clock, tmp


def make_app(backend=None, prober=None, clock=None, runtime_dir=None, config=None, root=None):
    from app import create_app

    clock = clock or FakeClock()
    backend = backend or FakeBackend(clock)
    prober = prober or FakeProber()
    backend.prober = prober
    tmp = None
    if runtime_dir is None:
        tmp = tempfile.TemporaryDirectory(prefix="dash-test-")
        runtime_dir = tmp.name
    app = create_app(
        config=config or make_config(),
        root=Path(root) if root else ROOT,
        runtime_dir=runtime_dir,
        backend=backend,
        prober=prober,
        clock=clock,
        start_monitor=False,
    )
    return app, backend, prober, clock, tmp


def get_services(app):
    client = app.test_client()
    resp = client.get("/api/status")
    assert resp.status_code == 200, resp.status_code
    return {s["id"]: s for s in resp.get_json()["services"]}


def start_and_ready(app, backend, prober, sid, port, path="/health", models=None, status=200):
    """POST start and simulate the service reaching readiness."""
    client = app.test_client()
    before = len(backend.spawn_calls)
    resp = client.post(f"/api/{sid}/start")
    assert resp.status_code == 200, (resp.status_code, resp.get_json())
    assert len(backend.spawn_calls) == before + 1, backend.spawn_calls
    # Find the newest spawned alive process (wrapper root).
    alive_pids = sorted(p.pid for p in backend.procs.values() if p.alive)
    pid = alive_pids[-1]
    backend.bind_port(pid, port)
    prober.set_tcp(port, True)
    if models is not None:
        prober.set_models(port, models)
    else:
        prober.set_http(f"http://127.0.0.1:{port}{path}", status=status, text='{"status":"ok"}')
    monitor = app.extensions["dashboard"].monitor
    monitor.refresh_once()
    return pid, resp


def refresh(app):
    monitor = app.extensions["dashboard"].monitor
    return monitor.refresh_once()


def activate(spawn_id, prober, backend, port, path="/health", status=200, alive_pid=None):
    """Simulate a launched process listening/healthy for tests."""
    prober.set_tcp(port, True)
    prober.set_http(f"http://127.0.0.1:{port}{path}", status=status, text='{"status":"ok"}')
    if alive_pid is not None:
        prober.set_http(
            f"http://127.0.0.1:{port}/v1/models",
            status=200,
            text=json.dumps({"data": [{"id": "alpha-model"}]}),
        )

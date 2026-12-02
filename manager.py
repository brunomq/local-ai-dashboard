"""Service manager: start/stop/health via PIDs + HTTP only. NO tasklist/psutil."""
from __future__ import annotations
import socket
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse
ROOT = Path(__file__).resolve().parent
PID_DIR = ROOT / ".pids"
LOG_DIR = ROOT / "logs"
PID_DIR.mkdir(exist_ok=True)
LOG_DIR.mkdir(exist_ok=True)
def pid_file(service_id: str) -> Path:
    return PID_DIR / f"{service_id}.pid"
def is_port_open(host: str, port: int, timeout: float = 0.15) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False
def is_http_up(url: str, timeout: float = 3.0) -> bool:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status < 600
    except Exception:
        try:
            from urllib.parse import urlparse
            p = urlparse(url)
            return is_port_open(p.hostname or "127.0.0.1", p.port or 80)
        except Exception:
            return False
def check_running(service: dict) -> bool:
    """A listening socket on one of the service's own ports means it is up.

    TCP connect is ~0 ms for a live local service and caps at the timeout for a
    dead one, so this stays cheap enough to run on every UI poll. Only probe a
    service's own ports — never a global process/port sweep.
    """
    for port in service_ports(service):
        if is_port_open("127.0.0.1", port):
            return True
    return False
def check_all(services, max_workers: int = 8) -> dict:
    """Probe all services concurrently — sequential probes made /api/status
    take ~18 s when several services were down."""
    from concurrent.futures import ThreadPoolExecutor
    def one(svc):
        return svc["id"], check_running(svc)
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        return dict(ex.map(one, services))
def service_ports(service: dict) -> list:
    """Every local port this service is expected to answer on."""
    urls = list(service.get("health_urls", []))
    if service.get("web_url"):
        urls.append(service["web_url"])
    ports = []
    for u in urls:
        try:
            p = urlparse(u)
            port = p.port or (443 if p.scheme == "https" else 80)
            if port not in ports:
                ports.append(port)
        except Exception:
            continue
    return ports
def listener_pid(port: int):
    """PID owning a listening TCP socket. Reads the connection table, not processes."""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
            if parts[1].rsplit(":", 1)[-1] == str(port):
                try:
                    return int(parts[4])
                except ValueError:
                    return None
    return None
def _kill_tree(pid: int) -> str:
    """Kill a PID *and its children* — plain /PID only kills the cmd wrapper."""
    if pid in (0, 4):
        return "refusing to kill system pid"
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       capture_output=True, timeout=15)
        return f"pid {pid} killed"
    except Exception as e:
        return f"pid {pid} kill failed: {e}"
def start_service(service: dict) -> dict:
    if check_running(service):
        for port in service_ports(service):
            pid = listener_pid(port)
            if pid:
                pid_file(service["id"]).write_text(str(pid))
                return {"ok": True, "msg": f"already running (adopted pid {pid})"}
        return {"ok": True, "msg": "already running"}
    log_path = ROOT / service.get("log", f"logs/{service['id']}.log")
    log_path.parent.mkdir(exist_ok=True)
    log_f = open(log_path, "ab")
    flags = getattr(subprocess, "DETACHED_PROCESS", 0)
    proc = subprocess.Popen(service["start"], cwd=service.get("cwd") or None, stdout=log_f, stderr=subprocess.STDOUT, creationflags=flags)
    pid_file(service["id"]).write_text(str(proc.pid))
    return {"ok": True, "msg": f"started (pid {proc.pid}), see {log_path.name}"}
def stop_service(service: dict) -> dict:
    results = []
    if service.get("stop_native"):
        try:
            subprocess.run(service["stop_native"], cwd=service.get("cwd") or None, capture_output=True, timeout=20)
            results.append("native stop sent")
        except Exception as e:
            results.append(f"native stop failed: {e}")
    pf = pid_file(service["id"])
    if pf.exists():
        try:
            results.append(_kill_tree(int(pf.read_text().strip())))
        except Exception as e:
            results.append(f"pid file unreadable: {e}")
        finally:
            try:
                pf.unlink()
            except OSError:
                pass
    # Still answering? Kill whoever holds its port (catches hand-started servers
    # and .bat wrappers whose child survived the tree kill).
    if check_running(service):
        for port in service_ports(service):
            pid = listener_pid(port)
            if pid:
                results.append(_kill_tree(pid))
                break
    # Verify instead of trusting taskkill's exit code.
    stopped = False
    for _ in range(10):
        time.sleep(0.5)
        if not check_running(service):
            stopped = True
            break
    if not results:
        results.append("nothing to stop")
    results.append("stopped" if stopped else "STILL RUNNING after stop")
    return {"ok": stopped, "stopped": stopped, "msg": "; ".join(results)}
def group_siblings(service: dict, services: dict) -> list:
    """Other members of this service's exclusive group (e.g. GPU-heavy TTS: one at a time)."""
    group = service.get("group")
    if not group:
        return []
    return [s for s in services.values() if s["id"] != service["id"] and s.get("group") == group]
def free_group(service: dict, services: dict) -> dict:
    """Stop running siblings in the same group so `service` gets the VRAM to itself.

    Returns {"stopped": [ids], "blocked": [ids]}. `blocked` means a sibling still answered
    after its stop, so the caller must refuse the start rather than overcommit the GPU.
    """
    stopped, blocked = [], []
    for sib in group_siblings(service, services):
        if not check_running(sib):
            continue
        result = stop_service(sib)
        (stopped if result.get("stopped") else blocked).append(sib["id"])
    return {"stopped": stopped, "blocked": blocked}

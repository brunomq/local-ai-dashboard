"""Process ownership records and backend.

Importing this module has no side effects.  Real process access is done through
psutil + subprocess in ``RealBackend``; tests inject a fake backend with the
same small interface.

Ownership records are atomic JSON files under ``<runtime>/ownership/<id>.json``
and are kept strictly separate from legacy integer ``.pids`` files.  Legacy
``.pid`` files are never read for termination.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

RECORD_VERSION = 1
PENDING_VERSION = 1
CREATE_TIME_TOLERANCE = 0.05
LAUNCHER_BASENAMES = {
    "cmd",
    "cmd.exe",
    "py",
    "py.exe",
    "python",
    "python.exe",
    "python3",
    "python3.exe",
    "powershell",
    "powershell.exe",
    "pwsh",
    "pwsh.exe",
    "sh",
    "bash",
    "wsl",
    "wsl.exe",
}


def launch_is_launcher(argv) -> bool:
    """Conservative classification: launchers may detach children before exit."""
    if not argv:
        return True
    base = Path(str(argv[0]).replace("\\", "/")).name.lower()
    if base in LAUNCHER_BASENAMES:
        return True
    return any(
        str(token).lower().endswith((".bat", ".cmd", ".ps1", ".sh"))
        for token in list(argv)[1:]
    )


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"), ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


class RuntimeLock:
    """Runtime-scoped OS file lock shared by server startup and resolving CLI.

    The lock file's existence is never used as a check; only the OS lock
    matters, so a stale file left behind by a crash does not block startup.
    """

    def __init__(self, runtime_dir):
        self.path = Path(runtime_dir) / "dashboard.lock"
        self._fh = None

    def acquire(self) -> bool:
        if self._fh is not None:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.path, "a+b", buffering=0)
        except OSError:
            return False
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                fh.close()
            except OSError:
                pass
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is None:
            return
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass


class SpawnError(RuntimeError):
    """Raised when a process could not be spawned or exited immediately."""


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    create_time: float
    exe: str
    ppid: int = 0
    name: str = ""


def argv_fingerprint(argv, cwd) -> str:
    """Opaque fingerprint of argv + cwd; raw arguments are never stored."""
    payload = json.dumps(
        {"argv": list(argv), "cwd": cwd or ""},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _norm_exe(path: str) -> str:
    return str(path or "").replace("\\", "/").rstrip("/").lower()


class RealSpawnHandle:
    """Handle for a process spawned by RealBackend.

    ``poll()`` reports the wrapper/process exit code when observed, ``None``
    while it is still running.  A wrapper exiting does not imply failure —
    callers combine this with ownership verification and endpoint state.
    """

    def __init__(self, proc: subprocess.Popen, info: ProcessInfo | None):
        self.proc = proc
        self.info = info

    def poll(self):
        return self.proc.poll()


class RealBackend:
    """Windows-first process backend using psutil (detached subprocess launches)."""

    def __init__(self):
        self._handles = {}
        self._handles_lock = threading.Lock()

    def spawn(self, argv, *, cwd=None, log_path=None):
        child_env = dict(os.environ)
        child_env.pop("WERKZEUG_SERVER_FD", None)
        child_env.pop("WERKZEUG_RUN_MAIN", None)

        log_f = None
        try:
            if log_path:
                log_path = Path(log_path)
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_f = open(log_path, "ab")
            kwargs = {
                "cwd": cwd or None,
                "stdin": subprocess.DEVNULL,
                "stdout": log_f if log_f is not None else subprocess.DEVNULL,
                "stderr": subprocess.STDOUT if log_f is not None else subprocess.DEVNULL,
                "env": child_env,
                "close_fds": True,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
            else:
                kwargs["start_new_session"] = True
            proc = subprocess.Popen(list(argv), **kwargs)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise SpawnError(type(exc).__name__) from exc
        finally:
            # Parent must not keep the log handle open for the child's lifetime.
            if log_f is not None:
                try:
                    log_f.close()
                except OSError:
                    pass

        import psutil

        info = None
        try:
            p = psutil.Process(proc.pid)
            info = ProcessInfo(
                pid=p.pid,
                create_time=float(p.create_time()),
                exe=_safe_exe(p),
                ppid=_safe_ppid(p),
                name=_safe_name(p),
            )
        except Exception:
            info = None
        handle = RealSpawnHandle(proc, info)
        with self._handles_lock:
            self._handles[proc.pid] = handle
        return handle

    def reap(self) -> None:
        """Keep live Popen handles referenced and reap completed children."""
        finished = []
        with self._handles_lock:
            items = list(self._handles.items())
        for pid, handle in items:
            try:
                code = handle.proc.poll()
            except Exception:
                code = 0
            if code is not None:
                try:
                    handle.proc.wait(timeout=0)
                except Exception:
                    pass
                finished.append(pid)
        if finished:
            with self._handles_lock:
                for pid in finished:
                    self._handles.pop(pid, None)

    def lookup(self, pid: int):
        """Return (\"ok\", ProcessInfo) | (\"gone\", None) | (\"denied\", None)."""
        import psutil

        try:
            p = psutil.Process(int(pid))
            with p.oneshot():
                info = ProcessInfo(
                    pid=p.pid,
                    create_time=float(p.create_time()),
                    exe=_safe_exe(p),
                    ppid=_safe_ppid(p),
                    name=_safe_name(p),
                )
            return "ok", info
        except psutil.NoSuchProcess:
            return "gone", None
        except psutil.ZombieProcess:
            return "gone", None
        except (psutil.AccessDenied, PermissionError):
            return "denied", None
        except Exception:
            return "denied", None

    def children(self, pid: int, min_create_time: float = 0.0):
        """Currently observable descendants of ``pid`` (recursive).

        Falls back to a process snapshot for ppid relationships when the root
        has already exited, and never adopts by name/port/alias.
        """
        import psutil

        out_map = {}
        try:
            parent = psutil.Process(int(pid))
            kids = parent.children(recursive=True)
            for p in kids:
                try:
                    with p.oneshot():
                        info = ProcessInfo(
                            pid=p.pid,
                            create_time=float(p.create_time()),
                            exe=_safe_exe(p),
                            ppid=_safe_ppid(p),
                            name=_safe_name(p),
                        )
                    if info.create_time >= float(min_create_time or 0.0) - CREATE_TIME_TOLERANCE:
                        out_map[info.pid] = info
                except Exception:
                    continue
            return list(out_map.values())
        except Exception:
            pass

        # Root is gone/inaccessible: snapshot ppid links (Windows keeps ppid).
        try:
            snapshot = []
            for p in psutil.process_iter(["pid", "ppid", "create_time", "exe", "name"]):
                try:
                    info_dict = p.info
                    snapshot.append(
                        ProcessInfo(
                            pid=int(info_dict.get("pid") or 0),
                            create_time=float(info_dict.get("create_time") or 0.0),
                            exe=str(info_dict.get("exe") or ""),
                            ppid=int(info_dict.get("ppid") or 0),
                            name=str(info_dict.get("name") or ""),
                        )
                    )
                except Exception:
                    continue
            roots = {int(pid)}
            changed = True
            while changed:
                changed = False
                for info in snapshot:
                    if info.pid in roots:
                        continue
                    if info.ppid in roots:
                        if info.create_time >= float(min_create_time or 0.0) - CREATE_TIME_TOLERANCE:
                            roots.add(info.pid)
                            out_map[info.pid] = info
                            changed = True
            return list(out_map.values())
        except Exception:
            return []

    def kill(self, pid: int) -> None:
        import psutil

        try:
            psutil.Process(int(pid)).kill()
        except Exception:
            pass

    def run_native_stop(self, argv, cwd, timeout: float) -> dict:
        child_env = dict(os.environ)
        child_env.pop("WERKZEUG_SERVER_FD", None)
        child_env.pop("WERKZEUG_RUN_MAIN", None)
        try:
            proc = subprocess.run(
                list(argv),
                cwd=cwd or None,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                env=child_env,
                close_fds=True,
            )
            return {"ran": True, "returncode": proc.returncode, "timed_out": False, "error": None}
        except subprocess.TimeoutExpired:
            return {"ran": True, "returncode": None, "timed_out": True, "error": "timeout"}
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return {"ran": False, "returncode": None, "timed_out": False, "error": type(exc).__name__}

    def validate_launch(self, service: dict, root: Path) -> str | None:
        """Check cwd, argv[0] and unambiguous launcher script args without running.

        Returns a short safe reason: path-missing, command-missing, script-missing.
        """
        cwd = service.get("cwd")
        eff_cwd = None
        if cwd:
            cwd_path = Path(cwd)
            if not cwd_path.is_absolute():
                cwd_path = Path(os.getcwd()) / cwd_path
            if not cwd_path.is_dir():
                return "path-missing"
            eff_cwd = cwd_path
        else:
            eff_cwd = Path(os.getcwd())
        argv = service.get("start") or []
        if not argv:
            return "command-missing"
        argv0 = argv[0]
        if os.path.isabs(argv0):
            if not Path(argv0).is_file():
                return "command-missing"
        elif "/" in argv0 or "\\" in argv0:
            if not (eff_cwd / argv0).is_file():
                return "command-missing"
        elif shutil.which(argv0) is None:
            return "command-missing"

        # Validate script arguments for unambiguous launcher forms.
        base = Path(str(argv0).replace("\\", "/")).name.lower()
        script = None
        if base in ("cmd", "cmd.exe"):
            for i, token in enumerate(argv[1:], start=1):
                low = str(token).lower()
                if low in ("/c", "/k") and i + 1 < len(argv):
                    candidate = str(argv[i + 1]).strip().strip('"')
                    if candidate.lower().endswith((".bat", ".cmd")):
                        script = candidate
                    break
        elif base in ("py", "py.exe") or base in (
            "python",
            "python.exe",
            "python3",
            "python3.exe",
        ):
            i = 1
            while i < len(argv):
                token = str(argv[i])
                low = token.lower()
                if low in ("-m", "-c"):
                    script = None
                    break
                if token.startswith("-"):
                    i += 1
                    continue
                if low.endswith(".py"):
                    script = token
                break
        if script:
            script_path = Path(script)
            if not script_path.is_absolute():
                script_path = eff_cwd / script_path
            if not script_path.is_file():
                return "script-missing"
        return None


def _safe_exe(p) -> str:
    try:
        return p.exe() or ""
    except Exception:
        return ""


def _safe_ppid(p) -> int:
    try:
        return int(p.ppid())
    except Exception:
        return 0


def _safe_name(p) -> str:
    try:
        return p.name() or ""
    except Exception:
        return ""


@dataclass
class Verification:
    service_id: str
    record: dict | None
    verified: list[ProcessInfo]
    uncertain: bool
    status: str  # none | verified | stale | protected
    root: ProcessInfo | None = None
    damaged: bool = False
    unrecorded: list[ProcessInfo] = field(default_factory=list)


def record_matches(info: ProcessInfo, pid: int, create_time: float, exe: str) -> bool:
    if info is None or info.pid != int(pid):
        return False
    if abs(float(info.create_time) - float(create_time)) > CREATE_TIME_TOLERANCE:
        return False
    if exe and info.exe and _norm_exe(exe) != _norm_exe(info.exe):
        return False
    return True


class OwnershipStore:
    """Atomic ownership records for managed services (separate from legacy .pids)."""

    def __init__(self, runtime_dir, backend):
        self.dir = Path(runtime_dir) / "ownership"
        self.backend = backend

    def path(self, service_id: str) -> Path:
        return self.dir / f"{service_id}.json"

    def load_status(self, service_id: str) -> tuple[dict | None, bool]:
        """Return (record, damaged).  A present-but-unusable file is damaged."""
        path = self.path(service_id)
        try:
            st = path.stat()
        except FileNotFoundError:
            return None, False
        except OSError:
            return None, True
        if not stat.S_ISREG(st.st_mode):
            return None, True
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, True
        if not isinstance(data, dict):
            return None, True
        if data.get("version") != RECORD_VERSION or data.get("service_id") != service_id:
            return None, True
        if not isinstance(data.get("pid"), int):
            return None, True
        if not isinstance(data.get("create_time"), (int, float)):
            return None, True
        return data, False

    def load(self, service_id: str) -> dict | None:
        record, _damaged = self.load_status(service_id)
        return record

    def save_atomic(self, record: dict) -> None:
        _atomic_write_json(self.path(record["service_id"]), record)

    def remove(self, service_id: str) -> None:
        try:
            self.path(service_id).unlink()
        except FileNotFoundError:
            return

    def build(self, service_id: str, argv, cwd, info: ProcessInfo, descendants=None) -> dict:
        return {
            "version": RECORD_VERSION,
            "service_id": service_id,
            "pid": int(info.pid),
            "create_time": float(info.create_time),
            "exe": info.exe or "",
            "argv_fingerprint": argv_fingerprint(argv, cwd),
            "descendants": [
                {"pid": int(d.pid), "create_time": float(d.create_time), "exe": d.exe or ""}
                for d in (descendants or [])
            ],
        }

    def verify(self, service_id: str) -> Verification:
        record, damaged = self.load_status(service_id)
        if damaged:
            return Verification(service_id, None, [], True, "protected", None, damaged=True)
        if not record:
            return Verification(service_id, None, [], False, "none")

        verified: list[ProcessInfo] = []
        uncertain = False
        root_info = None

        status, info = self.backend.lookup(record["pid"])
        if status == "ok" and info is not None:
            if record_matches(info, record["pid"], record["create_time"], record.get("exe", "")):
                root_info = info
                verified.append(info)
            # else: PID reused by an unrelated process — never ours, never kill
        elif status == "denied":
            uncertain = True

        for desc in record.get("descendants") or []:
            if not isinstance(desc, dict) or not isinstance(desc.get("pid"), int):
                uncertain = True
                continue
            d_status, d_info = self.backend.lookup(desc["pid"])
            if d_status == "ok" and d_info is not None:
                if record_matches(
                    d_info, desc["pid"], desc.get("create_time", 0), desc.get("exe", "")
                ):
                    if all(v.pid != d_info.pid for v in verified):
                        verified.append(d_info)
                # mismatch -> ignored (PID reused)
            elif d_status == "denied":
                uncertain = True

        if verified:
            return Verification(service_id, record, verified, uncertain, "verified", root_info)

        # No recorded process is verifiably alive: look for live orphaned
        # children by ancestry (ppid scan) so wrapper exit is never assumed.
        unrecorded: list[ProcessInfo] = []
        scan_roots = [(record["pid"], record.get("create_time", 0.0))]
        for desc in record.get("descendants") or []:
            if isinstance(desc, dict) and isinstance(desc.get("pid"), int):
                scan_roots.append((desc["pid"], desc.get("create_time", 0.0)))
        for scan_pid, scan_ct in scan_roots:
            try:
                kids = self.backend.children(
                    scan_pid, min_create_time=float(scan_ct or 0.0)
                )
            except TypeError:
                kids = self.backend.children(scan_pid)
            except Exception:
                kids = []
            for kid in kids:
                if all(v.pid != kid.pid for v in verified + unrecorded):
                    unrecorded.append(kid)

        if unrecorded:
            return Verification(
                service_id,
                record,
                [],
                True,
                "protected",
                None,
                unrecorded=unrecorded,
            )
        if uncertain:
            return Verification(service_id, record, [], True, "protected")
        return Verification(service_id, record, [], False, "stale")

    def refresh(self, verification: Verification) -> None:
        """Track newly observed descendants of every verified live process."""
        if verification.status != "verified" or verification.record is None:
            return
        record = verification.record
        changed = False
        descendants = list(record.get("descendants") or [])
        known = {(d.get("pid"), round(float(d.get("create_time", 0)), 3)) for d in descendants}
        root_pid = record.get("pid")

        parents = list(verification.verified)
        seen_parents = set()
        idx = 0
        while idx < len(parents):
            parent = parents[idx]
            idx += 1
            if parent.pid in seen_parents:
                continue
            seen_parents.add(parent.pid)
            try:
                kids = self.backend.children(
                    parent.pid, min_create_time=float(parent.create_time)
                )
            except TypeError:
                kids = self.backend.children(parent.pid)
            except Exception:
                kids = []
            for info in kids:
                key = (info.pid, round(float(info.create_time), 3))
                if key not in known:
                    descendants.append(
                        {
                            "pid": int(info.pid),
                            "create_time": float(info.create_time),
                            "exe": info.exe or "",
                        }
                    )
                    known.add(key)
                    changed = True
                    # A surviving verified child may have its own children.
                    verification.verified.append(info)
                    parents.append(info)

        # Drop entries whose PID is confirmed gone or reused; keep inaccessible ones.
        kept = []
        for entry in descendants:
            status, info = self.backend.lookup(entry.get("pid"))
            if status == "ok" and info is not None:
                if record_matches(
                    info, entry["pid"], entry.get("create_time", 0), entry.get("exe", "")
                ):
                    if all(v.pid != info.pid for v in verification.verified):
                        verification.verified.append(info)
                    kept.append(entry)
                else:
                    changed = True  # stale/reused → prune
            elif status == "denied":
                kept.append(entry)  # preserve uncertain entry
            else:
                changed = True  # gone → prune
        if kept != (record.get("descendants") or []):
            record["descendants"] = kept
            changed = True
        if changed:
            self.save_atomic(record)
            verification.record = record


class PendingStore:
    """Durable pending-launch records (separate from ownership records)."""

    def __init__(self, runtime_dir):
        self.dir = Path(runtime_dir) / "pending"

    def path(self, service_id: str) -> Path:
        return self.dir / f"{service_id}.json"

    def inspect(self, service_id: str) -> tuple[str, dict | None]:
        """Return (status, record); status in missing|ok|damaged|unreadable.

        An unreadable file is never reported as missing.
        """
        path = self.path(service_id)
        try:
            st = path.stat()
        except FileNotFoundError:
            return "missing", None
        except OSError:
            return "unreadable", None
        if not stat.S_ISREG(st.st_mode):
            return "damaged", None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return "missing", None
        except OSError:
            return "unreadable", None
        except ValueError:
            return "damaged", None
        if not isinstance(data, dict):
            return "damaged", None
        if data.get("version") != PENDING_VERSION:
            return "damaged", None
        for key in ("launch_id", "service_id", "group_key", "fingerprint", "phase", "started_at", "deadline"):
            if key not in data:
                return "damaged", None
        if data.get("service_id") != service_id:
            return "damaged", None
        if not isinstance(data.get("started_at"), (int, float)) or not isinstance(data.get("deadline"), (int, float)):
            return "damaged", None
        return "ok", data

    def load_status(self, service_id: str) -> tuple[dict | None, bool]:
        status, record = self.inspect(service_id)
        if status == "ok":
            return record, False
        if status == "missing":
            return None, False
        return None, True

    def save_atomic(self, record: dict) -> None:
        _atomic_write_json(self.path(record["service_id"]), record)

    def remove(self, service_id: str) -> None:
        try:
            self.path(service_id).unlink()
        except FileNotFoundError:
            return

    def existing_ids(self) -> list[str]:
        if not self.dir.is_dir():
            return []
        return sorted(p.stem for p in self.dir.glob("*.json"))

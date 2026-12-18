"""Service lifecycle manager: observations, identity, ownership and coordinator.

Nothing here runs on import.  All process/network/time access goes through
injectable backends so tests can run against synthetic fixtures without
touching real services.

Phase 1.5 reliability model:
- a durable pending-launch record (state/pending/<id>.json) is persisted before
  any sibling stop or spawn and kept until verified readiness, verified
  complete exit, or verified successful stop;
- ownership persistence failures keep the group reserved and retry only the
  same verified process identity;
- launcher exit alone never proves failure (conservative blocked state);
- pending reservations/rules are restored across dashboard restarts;
- every transition is guarded by launch_id + current reservation identity.
"""
from __future__ import annotations

import hashlib
import json
import socket
import stat as stat_module
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from config import ConfigError, normalize_alias, url_endpoint
from ownership import (
    OwnershipStore,
    PendingStore,
    ProcessInfo,
    RealBackend,
    SpawnError,
    Verification,
    argv_fingerprint,
    launch_is_launcher,
)

ACTIVE_STATES = {"starting", "loading", "ready", "unhealthy", "stopping"}
STATES = {
    "stopped",
    "starting",
    "loading",
    "ready",
    "unhealthy",
    "stopping",
    "failed",
    "unknown",
}


# ---------------------------------------------------------------------------
# clock / prober abstractions
# ---------------------------------------------------------------------------

class RealClock:
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass
class HttpResult:
    status: int | None
    text: str = ""
    error: str | None = None


class Prober:
    """Bounded TCP + HTTP probes.  HTTP failures never fall back to TCP."""

    def tcp(self, host: str, port: int, timeout: float = 0.15) -> bool:
        try:
            with socket.create_connection((host, int(port)), timeout=timeout):
                return True
        except OSError:
            return False

    def http_get(self, url: str, timeout: float = 2.0, method: str = "GET") -> HttpResult:
        try:
            req = urllib.request.Request(url, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = b"" if method == "HEAD" else resp.read(65536)
                return HttpResult(int(resp.status), body.decode("utf-8", "replace"), None)
        except urllib.error.HTTPError as exc:
            try:
                body = b"" if method == "HEAD" else exc.read(65536)
            except Exception:
                body = b""
            return HttpResult(int(exc.code), body.decode("utf-8", "replace"), None)
        except socket.timeout:
            return HttpResult(None, "", "timeout")
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower():
                return HttpResult(None, "", "timeout")
            return HttpResult(None, "", "conn")
        except (TimeoutError, OSError):
            return HttpResult(None, "", "timeout")
        except Exception:
            return HttpResult(None, "", "error")


@dataclass
class Reservation:
    service_id: str
    group_key: str
    kind: str  # start | stop
    started_at: float
    deadline: float
    handle: object = None
    launch_id: str = ""
    fingerprint: str = ""
    phase: str = "intent"
    restored: bool = False
    ownership_saved: bool = False
    ownership_pending: bool = False
    launch_error: str | None = None
    pid: int | None = None
    create_time: float | None = None
    exe: str = ""
    blocked_reason: str | None = None
    stopped_ids: list = field(default_factory=list)


@dataclass
class _Plan:
    urls: list = field(default_factory=list)
    opts: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# controller
# ---------------------------------------------------------------------------

class Controller:
    def __init__(
        self,
        config: dict,
        *,
        root,
        runtime_dir=None,
        backend=None,
        prober=None,
        clock=None,
    ):
        self.config = config
        self.root = Path(root)
        self.dashboard = config["dashboard"]
        self.example_mode = bool(config.get("_meta", {}).get("example_mode", False))
        self.services = {s["id"]: s for s in config["services"]}
        self.order = [s["id"] for s in config["services"]]
        self.backend = backend or RealBackend()
        self.prober = prober or Prober()
        self.clock = clock or RealClock()
        self.runtime_dir = Path(runtime_dir) if runtime_dir else self.root / "state"
        self.store = OwnershipStore(self.runtime_dir, self.backend)
        self.pending_store = PendingStore(self.runtime_dir)

        self._locks = {self._key(svc): threading.Lock() for svc in self.services.values()}
        self._state_lock = threading.RLock()
        self._observe_lock = threading.Lock()
        self._ownership_lock = threading.RLock()
        self._reservations: dict[str, Reservation] = {}
        self._failures: dict[str, dict] = {}
        self._action_epoch = 0
        self._damaged_pending: dict[str, str] = {}
        self._cleanup_blocked: dict[str, str] = {}
        self.on_change = None

        self.shared_endpoints = self._build_shared_endpoints()
        self._restore_pending()

    # -- configuration helpers ------------------------------------------------

    def _key(self, svc: dict) -> str:
        group = svc.get("group") or ""
        return f"group:{group}" if group else f"id:{svc['id']}"

    @staticmethod
    def _valid_fingerprint(value) -> bool:
        return (
            isinstance(value, str)
            and len(value) == 64
            and all(ch in "0123456789abcdef" for ch in value)
        )

    @staticmethod
    def _norm_exe_path(path) -> str:
        return str(path or "").replace("\\", "/").rstrip("/").lower()

    def _configuration_mismatch(
        self,
        svc: dict,
        verification: Verification | None = None,
        pending_record: dict | None = None,
        reservation: Reservation | None = None,
    ) -> dict:
        """Compare the *current* launch config with every saved fingerprint.

        Fresh value is compared independently with pending/reservation and
        ownership fingerprints.  Missing or malformed saved fingerprints never
        match.  This is the single source of truth used by observation,
        capabilities, cleanup and API actions.
        """
        current = argv_fingerprint(svc["start"], svc.get("cwd"))
        sources = []
        if pending_record is not None:
            saved = pending_record.get("fingerprint")
            if not self._valid_fingerprint(saved) or saved != current:
                sources.append("pending")
        if (
            reservation is not None
            and reservation.kind == "start"
            and reservation.service_id == svc["id"]
        ):
            saved = reservation.fingerprint
            if not self._valid_fingerprint(saved) or saved != current:
                sources.append("reservation")
        if verification is not None and verification.record is not None:
            saved = verification.record.get("argv_fingerprint")
            if not self._valid_fingerprint(saved) or saved != current:
                sources.append("ownership")
        return {"mismatch": bool(sources), "sources": sorted(set(sources)), "current": current}

    @staticmethod
    def _state_snapshot(path: Path):
        try:
            st = path.stat()
        except FileNotFoundError:
            return ("missing",)
        except OSError:
            return ("unreadable",)
        if not stat_module.S_ISREG(st.st_mode):
            return ("other",)
        try:
            return ("file", hashlib.sha256(path.read_bytes()).hexdigest())
        except FileNotFoundError:
            return ("missing",)
        except OSError:
            return ("unreadable",)

    def _attached_start_handle_alive(self, sid: str) -> bool:
        with self._state_lock:
            reservations = [
                r
                for r in self._reservations.values()
                if r.kind == "start" and r.service_id == sid and r.handle is not None
            ]
        for res in reservations:
            try:
                if res.handle.poll() is None:
                    return True
            except Exception:
                return True
        return False

    def _pending_identity_evidence(self, svc: dict, record: dict | None) -> tuple[bool, bool, str | None]:
        """Return (active, uncertain, reason) for a pending launch record.

        Matching live PID/creation time/normalized executable (or surviving
        children of a gone wrapper) is active evidence.  Denied lookup or
        incomplete identity is uncertain evidence that must veto cleanup.
        A conclusively reused PID is neither adopted nor treated as original.
        """
        if record is None:
            return False, False, None
        phase = str(record.get("phase") or "")
        pid = record.get("pid")
        if pid is None:
            if phase in ("intent", "blocked"):
                return False, False, None
            return False, True, "unverified-process-may-be-running"
        if not isinstance(pid, int) or isinstance(pid, bool):
            return False, True, "unverified-process-may-be-running"
        ct = record.get("create_time")
        exe = record.get("exe")
        if (
            not isinstance(ct, (int, float))
            or isinstance(ct, bool)
            or not isinstance(exe, str)
            or not exe.strip()
        ):
            return False, True, "unverified-process-may-be-running"
        try:
            status, info = self.backend.lookup(pid)
        except Exception:
            return False, True, "unverified-process-may-be-running"
        if status == "denied":
            return False, True, "unverified-process-may-be-running"
        if status == "ok" and info is not None:
            if info.pid != pid:
                return False, True, "unverified-process-may-be-running"
            if not info.exe:
                return False, True, "unverified-process-may-be-running"
            ct_match = abs(float(info.create_time) - float(ct)) <= 0.05
            exe_match = self._norm_exe_path(info.exe) == self._norm_exe_path(exe)
            if not ct_match or not exe_match:
                # Conclusively reused by an unrelated process: never adopt,
                # terminate or treat it as the original launch.
                return False, False, None
            return True, False, "pending-process-still-running"
        if status == "gone":
            try:
                try:
                    kids = self.backend.children(pid, min_create_time=float(ct))
                except TypeError:
                    kids = self.backend.children(pid)
            except Exception:
                return False, True, "unverified-process-may-be-running"
            if kids:
                return True, False, "child-process-still-running"
            return False, False, None
        return False, True, "unverified-process-may-be-running"

    def _mismatch_is_stale(self, svc: dict) -> tuple[bool, str | None]:
        """Return (stale_mismatch, reason) with fresh evidence checks."""
        sid = svc["id"]
        key = self._key(svc)
        with self._state_lock:
            cleanup_blocked = self._cleanup_blocked.get(sid)
            damaged_pending = self._damaged_pending.get(sid)
            res = self._reservations.get(key)
        if cleanup_blocked:
            return False, "state-cleanup-failed"
        if damaged_pending:
            return False, "pending-record-damaged"
        with self._ownership_lock:
            verification = self.store.verify(sid)
        p_status, p_record = self.pending_store.inspect(sid)
        if p_status == "unreadable":
            return False, "pending-record-unreadable"
        if p_status == "damaged":
            return False, "pending-record-damaged"
        res_for = (
            res
            if res is not None and res.service_id == sid and res.kind == "start"
            else None
        )
        p_cmp = p_record if p_status == "ok" else None
        mismatch = self._configuration_mismatch(svc, verification, p_cmp, res_for)
        if not mismatch["mismatch"]:
            return False, "no-mismatch"
        if res_for is not None:
            if p_status != "ok" or str(p_record.get("launch_id") or "") != res_for.launch_id:
                return False, "pending-record-changed"
        if verification.status in ("verified", "protected"):
            return False, "configuration-changed"
        act, unc, why = self._pending_identity_evidence(svc, p_cmp)
        if act or unc or self._attached_start_handle_alive(sid):
            return False, why or "configuration-changed"
        if not self._endpoints_released(svc):
            return False, "configuration-changed"
        return True, None

    def _clear_stale_mismatch(self, svc: dict) -> tuple[bool, str | None]:
        sid = svc["id"]
        key = self._key(svc)
        pending_path = self.pending_store.path(sid)
        owner_path = self.store.path(sid)
        snap_p = self._state_snapshot(pending_path)
        snap_o = self._state_snapshot(owner_path)
        if snap_p[0] == "unreadable":
            return False, "pending-record-unreadable"
        if snap_o[0] == "unreadable":
            return False, "state-record-unreadable"
        stale, why = self._mismatch_is_stale(svc)
        if not stale:
            return False, why
        if self._state_snapshot(pending_path) != snap_p or self._state_snapshot(owner_path) != snap_o:
            return False, "pending-record-changed"
        with self._state_lock:
            res_before = self._reservations.get(key)
        res_for = (
            res_before
            if res_before is not None
            and res_before.service_id == sid
            and res_before.kind == "start"
            else None
        )
        p_status, p_record = self.pending_store.inspect(sid)
        launch_id = (
            str(p_record.get("launch_id") or "") if p_status == "ok" and p_record else None
        )
        if res_for is not None:
            if launch_id is None or res_for.launch_id != launch_id:
                return False, "pending-record-changed"
        try:
            with self._ownership_lock:
                if self._state_snapshot(pending_path) != snap_p or self._state_snapshot(owner_path) != snap_o:
                    return False, "pending-record-changed"
                if p_status == "ok":
                    st2, rec2 = self.pending_store.inspect(sid)
                    if st2 != "ok" or not rec2 or str(rec2.get("launch_id") or "") != (launch_id or ""):
                        return False, "pending-record-changed"
                self.store.remove(sid)
                self.pending_store.remove(sid)
        except OSError:
            with self._state_lock:
                self._cleanup_blocked[sid] = "state-cleanup-failed"
                self._action_epoch += 1
            return False, "state-cleanup-failed"
        with self._state_lock:
            res = self._reservations.get(key)
            if (
                res is not None
                and res.service_id == sid
                and res.kind == "start"
                and launch_id is not None
                and res.launch_id == launch_id
            ):
                self._reservations.pop(key, None)
            self._failures.pop(sid, None)
            self._cleanup_blocked.pop(sid, None)
            self._action_epoch += 1
        self._notify_change()
        return True, "stale-record-cleared"

    def _siblings(self, svc: dict) -> list[dict]:
        group = svc.get("group") or ""
        if not group:
            return []
        return [
            s
            for s in self.services.values()
            if s["id"] != svc["id"] and (s.get("group") or "") == group
        ]

    def _timeout_for(self, svc: dict) -> float:
        return float(
            svc.get(
                "startup_timeout_seconds",
                self.dashboard.get("startup_timeout_seconds", 90),
            )
        )

    def _readiness_plan(self, svc: dict) -> _Plan:
        readiness = svc.get("readiness")
        if readiness and readiness.get("type") == "http":
            opts = {
                "method": readiness.get("method", "GET"),
                "expect_status": readiness.get("expect_status"),
                "contains": readiness.get("contains"),
                "json_equals": readiness.get("json_equals"),
                "timeout": float(readiness.get("timeout", 2.0)),
                "source": "readiness",
            }
            return _Plan(list(readiness.get("urls", [])), opts)

        # Legacy health_urls are alternate endpoints: any configured check that
        # answers successfully counts.  Shared-endpoint model readiness still
        # requires the /v1/models identity match in _eval_service.
        urls = list(svc.get("health_urls") or [])
        if not urls and svc.get("web_url"):
            urls = [svc["web_url"]]
        opts = {
            "method": "GET",
            "expect_status": None,
            "contains": None,
            "json_equals": None,
            "timeout": 2.0,
            "source": "legacy",
        }
        return _Plan(urls, opts)

    def _all_urls(self, svc: dict) -> list[str]:
        urls = list(svc.get("health_urls") or [])
        if svc.get("web_url"):
            urls.append(svc["web_url"])
        readiness = svc.get("readiness")
        if readiness and readiness.get("type") == "http":
            urls.extend(readiness.get("urls", []))
        return urls

    def _service_endpoints(self, svc: dict) -> list[tuple]:
        eps = []
        for url in self._all_urls(svc):
            ep = url_endpoint(url)
            if ep not in eps:
                eps.append(ep)
        return eps

    def _build_shared_endpoints(self) -> dict:
        ep_services: dict[tuple, list[str]] = {}
        ep_base: dict[tuple, str] = {}
        for svc in self.services.values():
            for url in self._all_urls(svc):
                ep = url_endpoint(url)
                if svc["id"] not in ep_services.setdefault(ep, []):
                    ep_services[ep].append(svc["id"])
                if ep not in ep_base:
                    parsed = urlparse(url)
                    ep_base[ep] = f"{parsed.scheme}://{parsed.netloc}"
        shared = {}
        for ep, ids in ep_services.items():
            if len(ids) > 1:
                shared[ep] = {"services": ids, "base_url": ep_base[ep]}
        return shared

    @staticmethod
    def _http_key(url: str, method: str = "GET") -> tuple:
        parsed = urlparse(url)
        return (method.upper(), url_endpoint(url), parsed.path or "/", parsed.query)

    # -- pending launch persistence -----------------------------------------

    def _restore_pending(self) -> None:
        """Restore durable pending launches before the first observation/action."""
        for sid in self.pending_store.existing_ids():
            svc = self.services.get(sid)
            record, damaged = self.pending_store.load_status(sid)
            if damaged:
                if svc is not None:
                    self._damaged_pending[sid] = "pending-record-damaged"
                continue
            if not record or svc is None:
                continue
            key = self._key(svc)
            if key in self._reservations:
                self._damaged_pending[sid] = "pending-record-damaged"
                continue
            phase = str(record.get("phase") or "intent")
            res = Reservation(
                service_id=sid,
                group_key=key,
                kind="start",
                started_at=float(record["started_at"]),
                deadline=float(record["deadline"]),
                handle=None,
                launch_id=str(record["launch_id"]),
                fingerprint=str(record["fingerprint"]),
                phase=phase,
                restored=True,
                pid=record.get("pid"),
                create_time=record.get("create_time"),
                exe=str(record.get("exe") or ""),
            )
            if phase == "blocked" and record.get("reason"):
                res.blocked_reason = str(record["reason"])
            if phase == "ownership-pending":
                res.ownership_pending = True
                res.launch_error = "ownership-save-failed"
            self._reservations[key] = res

    def _pending_record(self, svc: dict, res: Reservation) -> dict:
        record = {
            "version": 1,
            "launch_id": res.launch_id,
            "service_id": svc["id"],
            "group_key": res.group_key,
            "fingerprint": res.fingerprint,
            "phase": res.phase,
            "started_at": float(res.started_at),
            "deadline": float(res.deadline),
        }
        if res.pid is not None:
            record["pid"] = int(res.pid)
            record["create_time"] = float(res.create_time or 0.0)
            record["exe"] = res.exe or ""
        if res.blocked_reason:
            record["reason"] = res.blocked_reason
        return record

    def _save_pending_best_effort(self, svc: dict, res: Reservation, *, phase=None) -> bool:
        if phase is not None:
            res.phase = phase
        try:
            self.pending_store.save_atomic(self._pending_record(svc, res))
            return True
        except OSError:
            return False

    def _identity_matches_res(self, res: Reservation, info: ProcessInfo) -> bool:
        if res.pid is None or info.pid != int(res.pid):
            return False
        if res.create_time is not None and abs(info.create_time - float(res.create_time)) > 0.05:
            return False
        if res.exe and info.exe and res.exe.replace("\\", "/").lower() != info.exe.replace("\\", "/").lower():
            return False
        return True

    def _children_of(self, info: ProcessInfo):
        try:
            kids = self.backend.children(info.pid, min_create_time=info.create_time)
        except TypeError:
            kids = self.backend.children(info.pid)
        except Exception:
            kids = []
        return kids

    def _scan_res_children(self, res: Reservation):
        if res.pid is None:
            return []
        try:
            return self.backend.children(
                res.pid, min_create_time=float(res.create_time or 0.0)
            )
        except TypeError:
            return self.backend.children(res.pid)
        except Exception:
            return []

    def _attempt_save_ownership(
        self,
        svc: dict,
        res: Reservation,
        info: ProcessInfo,
        verifications: dict,
    ) -> bool:
        sid = svc["id"]
        mismatch = self._configuration_mismatch(svc, None, None, res)
        if mismatch["mismatch"]:
            res.blocked_reason = "configuration-changed"
            return False
        record = self.store.build(
            sid, svc["start"], svc.get("cwd"), info, self._children_of(info)
        )
        if record.get("argv_fingerprint") != res.fingerprint:
            res.blocked_reason = "launch-record-mismatch"
            return False
        try:
            with self._ownership_lock:
                self.store.save_atomic(record)
        except OSError:
            res.ownership_pending = True
            res.ownership_saved = False
            res.launch_error = "ownership-save-failed"
            res.phase = "ownership-pending"
            return False
        res.ownership_saved = True
        res.ownership_pending = False
        res.launch_error = None
        res.pid = info.pid
        res.create_time = info.create_time
        res.exe = info.exe or res.exe
        with self._ownership_lock:
            verification = self.store.verify(sid)
            if verification.status == "verified":
                try:
                    self.store.refresh(verification)
                except Exception:
                    pass
        verifications[sid] = verification
        if not self._save_pending_best_effort(svc, res, phase="active"):
            res.launch_error = "pending-save-failed"
            res.blocked_reason = "pending-save-failed"
        else:
            res.phase = "active"
        return True

    def _reconcile_reservations(self, now: float, verifications: dict, *, skip_ids=None) -> None:
        skip_ids = set(skip_ids or ())
        with self._state_lock:
            res_list = [r for r in self._reservations.values() if r.kind == "start"]
        for res in res_list:
            svc = self.services.get(res.service_id)
            if svc is None:
                continue
            sid = svc["id"]
            if sid in skip_ids:
                continue
            v = verifications.get(sid)

            if res.blocked_reason in ("launcher-exited-unverified", "pending-launch-unverified"):
                continue
            if res.blocked_reason == "state-record-damaged" or res.blocked_reason == "launch-record-mismatch":
                continue

            # Durable ownership already recorded for this launch.
            if res.ownership_saved and v is not None and v.status == "verified":
                continue

            if v is not None and v.damaged:
                res.blocked_reason = "state-record-damaged"
                continue

            if v is not None and v.status == "verified":
                rec = v.record or {}
                if rec.get("argv_fingerprint") != res.fingerprint:
                    res.blocked_reason = "launch-record-mismatch"
                    continue
                if res.pid is not None:
                    entries = [rec] + list(rec.get("descendants") or [])
                    ct = float(res.create_time or 0.0)
                    matched = any(
                        e.get("pid") == res.pid
                        and abs(float(e.get("create_time", 0)) - ct) <= 0.05
                        for e in entries
                    )
                    if not matched:
                        res.blocked_reason = "launch-record-mismatch"
                        continue
                res.ownership_saved = True
                res.ownership_pending = False
                if res.launch_error in ("ownership-save-failed", "pending-save-failed"):
                    res.launch_error = None
                res.phase = "active"
                self._save_pending_best_effort(svc, res, phase="active")
                continue

            # Live process handle whose ownership write still needs (re)trying.
            if res.handle is not None:
                if res.ownership_saved:
                    continue
                polled_exited = False
                try:
                    polled_exited = res.handle.poll() is not None
                except Exception:
                    polled_exited = True
                if polled_exited:
                    # Never rebuild ownership from an exited wrapper: its
                    # children are not verified ancestry.
                    continue
                info = getattr(res.handle, "info", None)
                if info is not None:
                    self._attempt_save_ownership(svc, res, info, verifications)
                else:
                    res.ownership_pending = True
                    res.launch_error = "process-identity-unavailable"
                continue

            # Restored reservation without an ownership record yet.
            if res.phase == "intent" or res.pid is None or res.create_time is None:
                if res.restored:
                    res.blocked_reason = "pending-launch-unverified"
                    res.phase = "blocked"
                    self._save_pending_best_effort(svc, res, phase="blocked")
                continue

            if v is not None and v.status == "stale" and v.record and v.record.get("argv_fingerprint") == res.fingerprint:
                res.ownership_saved = True
                res.ownership_pending = False
                res.phase = "active"
                continue

            # Crash between spawn and ownership save: retry only the same identity.
            if v is not None and v.status == "protected":
                if v.unrecorded or v.uncertain:
                    res.blocked_reason = "launcher-exited-unverified" if launch_is_launcher(svc["start"]) or v.unrecorded else "process-unverified"
                continue

            status, info = self.backend.lookup(res.pid)
            if status == "ok" and info is not None and self._identity_matches_res(res, info):
                self._attempt_save_ownership(svc, res, info, verifications)
            elif status == "denied":
                res.blocked_reason = "process-unverified"
            else:
                # Process gone before a durable ownership record: keep protected
                # whenever ancestry may be hidden; direct launch is resolved in eval.
                if launch_is_launcher(svc["start"]):
                    res.blocked_reason = "launcher-exited-unverified"
                    res.phase = "blocked"
                    self._save_pending_best_effort(svc, res, phase="blocked")

    # -- epoch / notifications -----------------------------------------------

    @property
    def action_epoch(self) -> int:
        with self._state_lock:
            return self._action_epoch

    def _bump_epoch(self) -> None:
        with self._state_lock:
            self._action_epoch += 1

    def _notify_change(self) -> None:
        callback = self.on_change
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    # -- observation ----------------------------------------------------------

    def _parallel_tcp(self, endpoints: list[tuple]) -> dict:
        results = {ep: False for ep in endpoints}
        if not endpoints:
            return results
        with ThreadPoolExecutor(max_workers=min(8, len(endpoints))) as pool:
            futures = {
                pool.submit(self.prober.tcp, ep[0], ep[1], 0.15): ep for ep in endpoints
            }
            for fut, ep in futures.items():
                try:
                    results[ep] = bool(fut.result())
                except Exception:
                    results[ep] = False
        return results

    def _parallel_http(self, requests_map: dict) -> dict:
        results = {}
        if not requests_map:
            return results
        with ThreadPoolExecutor(max_workers=min(8, len(requests_map))) as pool:
            futures = {}
            for key, (url, method, timeout) in requests_map.items():
                futures[pool.submit(self.prober.http_get, url, timeout, method)] = key
            for fut, key in futures.items():
                try:
                    results[key] = fut.result()
                except Exception:
                    results[key] = HttpResult(None, "", "error")
        return results

    @staticmethod
    def _check_http_result(result, opts: dict) -> tuple[bool, str]:
        if result is None:
            return False, "check-failed"
        if result.error == "timeout":
            return False, "check-timeout"
        if result.error:
            return False, "check-failed"
        if result.status is None:
            return False, "check-failed"
        expect = opts.get("expect_status")
        if expect is None:
            ok = 200 <= result.status < 400
        else:
            ok = result.status in expect
        if not ok:
            return False, f"http-{result.status}"
        contains = opts.get("contains")
        if contains is not None and contains not in (result.text or ""):
            return False, "check-content"
        json_equals = opts.get("json_equals")
        if json_equals:
            try:
                payload = json.loads(result.text or "")
            except Exception:
                return False, "check-json"
            node = payload
            path = json_equals["path"].replace("[", ".").replace("]", "")
            for part in [p for p in path.split(".") if p != ""]:
                if isinstance(node, list) and part.isdigit():
                    node = node[int(part)]
                elif isinstance(node, dict) and part in node:
                    node = node[part]
                else:
                    return False, "check-json"
            if node != json_equals.get("value"):
                return False, "check-json"
        return True, "ok"

    def _resolve_identity(self, ep: tuple, result) -> tuple[str, str | None]:
        meta = self.shared_endpoints[ep]
        if result is None or result.error or result.status is None:
            return "unavailable", None
        if not (200 <= result.status < 300):
            return "unavailable", None
        try:
            payload = json.loads(result.text or "")
        except Exception:
            return "malformed", None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            return "malformed", None
        model_ids = []
        for item in payload["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                return "malformed", None
            model_ids.append(normalize_alias(item["id"]))
        if not model_ids:
            return "none", None
        present = set(model_ids)
        candidates = []
        for sid in meta["services"]:
            aliases = {normalize_alias(a) for a in self.services[sid].get("aliases", [])}
            if aliases & present:
                candidates.append(sid)
        if len(candidates) == 1:
            return "matched", candidates[0]
        if len(candidates) > 1:
            return "ambiguous", None
        return "none", None

    def observe_cycle(self) -> list[dict]:
        """Run one full observation cycle and return JSON-ready service cards."""
        with self._observe_lock:
            reap = getattr(self.backend, "reap", None)
            if callable(reap):
                try:
                    reap()
                except Exception:
                    pass
            return self._observe_locked()

    def _observe_locked(self) -> list[dict]:
        now = self.clock.now()
        with self._state_lock:
            failures = dict(self._failures)
            damaged_pending = dict(self._damaged_pending)
            cleanup_blocked = dict(self._cleanup_blocked)
            reservations_at_start = dict(self._reservations)

        services = [self.services[sid] for sid in self.order]

        # 1. Ownership verification; compute configuration mismatch before any
        # refresh or reconciliation can retry an ownership write.
        verifications: dict[str, Verification] = {}
        with self._ownership_lock:
            for svc in services:
                verifications[svc["id"]] = self.store.verify(svc["id"])
        mismatch_candidates: dict[str, dict] = {}
        for svc in services:
            sid = svc["id"]
            key = self._key(svc)
            res = reservations_at_start.get(key)
            res_for = res if res is not None and res.service_id == sid and res.kind == "start" else None
            p_status, p_record = self.pending_store.inspect(sid)
            mismatch_candidates[sid] = self._configuration_mismatch(
                svc,
                verifications[sid],
                p_record if p_status == "ok" else None,
                res_for,
            )
        mismatch_skip = {
            sid for sid, info in mismatch_candidates.items() if info["mismatch"]
        }
        with self._ownership_lock:
            for svc in services:
                sid = svc["id"]
                verification = verifications[sid]
                if verification.status == "verified" and sid not in mismatch_skip:
                    try:
                        self.store.refresh(verification)
                    except Exception:
                        pass

        # 1b. Reconcile pending launches (restart/ownership retry), then retry
        # conservative cleanup blocks when evidence allows.  Mismatched
        # services are never reconciled, transitioned or cleaned automatically.
        self._reconcile_reservations(now, verifications, skip_ids=mismatch_skip)

        for sid in list(cleanup_blocked):
            if sid in mismatch_skip:
                continue
            svc = self.services.get(sid)
            if svc is None:
                continue
            v = verifications.get(sid)
            if v is not None and v.status == "verified":
                continue
            p_status, p_record = self.pending_store.inspect(sid)
            if p_status in ("unreadable", "damaged"):
                continue
            if p_status == "ok":
                act, unc, _why = self._pending_identity_evidence(svc, p_record)
                if act or unc or self._attached_start_handle_alive(sid):
                    continue
            if not self._endpoints_released(svc):
                continue
            try:
                with self._ownership_lock:
                    self.store.remove(sid)
                    self.pending_store.remove(sid)
            except OSError:
                continue
            with self._state_lock:
                self._cleanup_blocked.pop(sid, None)
                self._action_epoch += 1
            cleanup_blocked.pop(sid, None)

        # 2. TCP probes (unique endpoints, parallel).
        svc_eps = {sid: self._service_endpoints(svc) for sid, svc in self.services.items()}
        all_eps = sorted({ep for eps in svc_eps.values() for ep in eps})
        tcp_results = self._parallel_tcp(all_eps)

        # 3. Build one deduplicated HTTP request batch per cycle.
        requests_map: dict = {}
        identity_keys: dict = {}
        for ep, meta in self.shared_endpoints.items():
            if tcp_results.get(ep):
                url = meta["base_url"].rstrip("/") + "/v1/models"
                key = self._http_key(url, "GET")
                requests_map[key] = (url, "GET", 2.0)
                identity_keys[ep] = key

        plans: dict[str, _Plan] = {}
        for svc in services:
            plan = self._readiness_plan(svc)
            plans[svc["id"]] = plan
            for url in plan.urls:
                if not tcp_results.get(url_endpoint(url)):
                    continue
                method = plan.opts.get("method", "GET")
                key = self._http_key(url, method)
                if key not in requests_map:
                    requests_map[key] = (url, method, float(plan.opts.get("timeout", 2.0)))

        http_results = self._parallel_http(requests_map)

        # 4. Shared endpoint identity resolution (one /v1/models per endpoint).
        identity: dict[tuple, tuple[str, str | None]] = {}
        for ep in self.shared_endpoints:
            if ep not in identity_keys:
                identity[ep] = ("inactive", None)
            else:
                identity[ep] = self._resolve_identity(ep, http_results.get(identity_keys[ep]))

        with self._state_lock:
            reservations = dict(self._reservations)

        # 4b. Classify configuration mismatch as live/uncertain versus
        # conclusively stale (no live process, surviving child or endpoint).
        active_mismatch: set[str] = set()
        stale_mismatch: set[str] = set()
        for sid, info in mismatch_candidates.items():
            if not info["mismatch"]:
                continue
            svc = self.services[sid]
            key = self._key(svc)
            res = reservations.get(key)
            res_for_sid = (
                res
                if res is not None and res.service_id == sid and res.kind == "start"
                else None
            )
            verification = verifications[sid]
            p_status, p_record = self.pending_store.inspect(sid)
            p_cmp = p_record if p_status == "ok" else None
            if p_cmp is None and res_for_sid is not None and res_for_sid.pid is not None:
                p_cmp = {
                    "pid": res_for_sid.pid,
                    "create_time": res_for_sid.create_time,
                    "exe": res_for_sid.exe,
                    "phase": res_for_sid.phase,
                }
            active = False
            uncertain = False
            if verification.status in ("verified", "protected"):
                active = True
            if p_status in ("damaged", "unreadable"):
                active = True
            elif p_status == "ok":
                act, unc, _why = self._pending_identity_evidence(svc, p_cmp)
                if act:
                    active = True
                if unc:
                    uncertain = True
            if self._attached_start_handle_alive(sid):
                active = True
            if any(tcp_results.get(ep) for ep in svc_eps[sid]):
                active = True
            if active or uncertain:
                active_mismatch.add(sid)
            else:
                stale_mismatch.add(sid)

        # 5. Raw per-service evaluation.
        raw: dict[str, dict] = {}
        for svc in services:
            sid = svc["id"]
            key = self._key(svc)
            reservation = reservations.get(key)
            if reservation is not None and reservation.service_id != sid:
                res_for_svc = None
            else:
                res_for_svc = reservation
            failure = failures.get(sid)
            cfg_change = (
                "active" if sid in active_mismatch else ("stale" if sid in stale_mismatch else None)
            )
            raw[sid] = self._eval_service(
                svc,
                verification=verifications[sid],
                tcp_results=tcp_results,
                svc_eps=svc_eps[sid],
                http_results=http_results,
                plans=plans,
                identity=identity,
                reservation=res_for_svc,
                failure=failure,
                now=now,
                damaged_pending=damaged_pending.get(sid),
                cleanup_blocked=cleanup_blocked.get(sid),
                configuration_changed=cfg_change,
            )

        # 5b. Persist newly blocked reservation reasons (best effort).  Never
        # rewrite pending evidence for a configuration mismatch.
        for svc in services:
            sid = svc["id"]
            if sid in active_mismatch or sid in stale_mismatch:
                continue
            entry = raw[sid]
            res = reservations.get(self._key(svc))
            if (
                res is not None
                and res.kind == "start"
                and res.service_id == sid
                and res.blocked_reason
                and res.phase != "blocked"
                and entry.get("reservation_launch_id") == res.launch_id
            ):
                self._save_pending_best_effort(svc, res, phase="blocked")

        # 6. Apply guarded transitions (launch_id + current reservation match).
        for svc in services:
            sid = svc["id"]
            entry = raw[sid]
            release = entry.get("release")
            if not release:
                continue
            key = self._key(svc)
            rid = entry.get("reservation_launch_id")
            with self._state_lock:
                current = self._reservations.get(key)
                matches = (
                    current is not None
                    and current.service_id == sid
                    and current.kind == "start"
                    and current.launch_id == rid
                )
            if not matches:
                entry["release"] = None
                continue
            if release == "ready":
                try:
                    self.pending_store.remove(sid)
                except OSError:
                    with self._state_lock:
                        current.blocked_reason = "pending-cleanup-failed"
                        current.phase = "blocked"
                        self._action_epoch += 1
                    entry["release"] = None
                    entry["reason"] = "pending-cleanup-failed"
                    continue
                with self._state_lock:
                    again = self._reservations.get(key)
                    if again is current and again.launch_id == rid:
                        self._reservations.pop(key, None)
                        self._failures.pop(sid, None)
                        self._action_epoch += 1
                self._notify_change()
                entry["release"] = None
            elif release == "failed":
                cleanup_ok = True
                try:
                    with self._ownership_lock:
                        self.store.remove(sid)
                        self.pending_store.remove(sid)
                except OSError:
                    cleanup_ok = False
                if not cleanup_ok:
                    with self._state_lock:
                        current.blocked_reason = "state-cleanup-failed"
                        current.phase = "blocked"
                        self._cleanup_blocked[sid] = "state-cleanup-failed"
                        self._action_epoch += 1
                    entry["release"] = None
                    entry["reason"] = "state-cleanup-failed"
                    entry["group_block"] = "state-cleanup-failed"
                    entry["state"] = "unknown"
                    entry["ownership"] = "unknown"
                    entry["can_stop"] = False
                    continue
                with self._state_lock:
                    again = self._reservations.get(key)
                    if again is current and again.launch_id == rid:
                        self._reservations.pop(key, None)
                        self._failures[sid] = {"reason": entry.get("reason", "failed"), "at": now}
                        self._action_epoch += 1
                self._notify_change()
                entry["release"] = None

        # 7. Second pass: can_start / can_stop with current reservations.
        with self._state_lock:
            reservations = dict(self._reservations)
            damaged_pending = dict(self._damaged_pending)
            cleanup_blocked = dict(self._cleanup_blocked)

        final: list[dict] = []
        for svc in services:
            sid = svc["id"]
            entry = raw[sid]
            key = self._key(svc)
            current_res = reservations.get(key)
            if current_res is not None and current_res.service_id != sid:
                res_for_svc = None
            else:
                res_for_svc = current_res
            entry = self._apply_capabilities(
                svc,
                entry,
                raw=raw,
                identity=identity,
                tcp_results=tcp_results,
                svc_eps=svc_eps[sid],
                verification=verifications[sid],
                reservations=reservations,
                current_res=res_for_svc,
                damaged_pending=damaged_pending.get(sid),
                cleanup_blocked=cleanup_blocked.get(sid),
                now=now,
            )
            final.append(
                {
                    "id": sid,
                    "name": svc["name"],
                    "web_url": svc.get("web_url") or "",
                    "group": svc.get("group") or "",
                    "running": bool(entry["running"]),
                    "state": entry["state"],
                    "ownership": entry["ownership"],
                    "can_start": bool(entry["can_start"]),
                    "can_stop": bool(entry["can_stop"]),
                    "reason": entry["reason"],
                }
            )
        return final

    def _eval_service(
        self,
        svc: dict,
        *,
        verification: Verification,
        tcp_results: dict,
        svc_eps: list,
        http_results: dict,
        plans: dict,
        identity: dict,
        reservation: Reservation | None,
        failure: dict | None,
        now: float,
        damaged_pending: str | None,
        cleanup_blocked: str | None,
        configuration_changed: str | None = None,
    ) -> dict:
        sid = svc["id"]
        plan = plans[sid]
        tcp_any = any(tcp_results.get(ep) for ep in svc_eps)

        open_check_urls = [u for u in plan.urls if tcp_results.get(url_endpoint(u))]
        check_ok = False
        check_reason = "check-failed"
        if open_check_urls:
            reasons = []
            for url in open_check_urls:
                result = http_results.get(self._http_key(url, plan.opts.get("method", "GET")))
                ok, why = self._check_http_result(result, plan.opts)
                if ok:
                    check_ok = True
                    break
                reasons.append(why)
            if not check_ok:
                check_reason = reasons[0] if reasons else "check-failed"
        elif plan.urls:
            check_reason = "check-unreachable"

        shared_ep = None
        for ep in svc_eps:
            if ep in self.shared_endpoints:
                shared_ep = ep
                break
        shared = shared_ep is not None
        if shared:
            ident_state, matched_sid = identity.get(shared_ep, ("inactive", None))
        else:
            ident_state, matched_sid = "not-shared", None
        identity_only = bool(svc.get("readiness") and svc["readiness"].get("type") == "identity")

        verified = list(verification.verified)
        has_procs = bool(verified)
        protected = verification.status == "protected"
        damaged = bool(getattr(verification, "damaged", False))
        uncertain = bool(verification.uncertain)
        unrecorded = list(getattr(verification, "unrecorded", []) or [])

        if damaged_pending:
            return {
                "state": "unknown",
                "ownership": "unknown",
                "running": False,
                "reason": "pending-record-damaged",
                "release": None,
                "reservation_launch_id": None,
                "uncertain": True,
                "startup_unverified": False,
                "check_ok": check_ok,
                "identity_ok": False,
                "group_block": "pending-record-damaged",
            }

        def entry(state, ownership, running, reason, **extra):
            d = {
                "state": state,
                "ownership": ownership,
                "running": running,
                "reason": reason,
                "release": None,
                "reservation_launch_id": None,
                "uncertain": bool(protected or uncertain),
                "startup_unverified": False,
                "check_ok": check_ok,
                "identity_ok": bool(shared and ident_state == "matched" and matched_sid == sid),
                "group_block": None,
            }
            d.update(extra)
            return d

        if configuration_changed:
            return entry(
                "unknown",
                "unknown",
                configuration_changed == "active",
                "configuration-changed",
                uncertain=True,
                group_block="configuration-changed",
            )

        # Reservation handling for this service.
        if reservation is not None and reservation.service_id == sid and reservation.kind == "stop":
            return entry("stopping", "managed" if has_procs or verification.status == "verified" else "unknown", True, "stopping")

        if reservation is not None and reservation.service_id == sid and reservation.kind == "start":
            rid = reservation.launch_id
            matched_shared = (not shared) or (ident_state == "matched" and matched_sid == sid)
            ready = bool(check_ok) if (not shared or matched_shared) else False
            if shared and matched_shared and not plan.urls:
                ready = True
            matched_shared_ok = bool(shared and ident_state == "matched" and matched_sid == sid)

            blocked = reservation.blocked_reason or reservation.launch_error
            ownership_ok = bool(reservation.ownership_saved and verification.status == "verified")

            if blocked:
                if blocked == "launcher-exited-unverified":
                    if ready and (tcp_any or matched_shared_ok):
                        return entry(
                            "ready",
                            "unknown",
                            True,
                            blocked,
                            reservation_launch_id=rid,
                            uncertain=True,
                        )
                    state = "loading" if (tcp_any or open_check_urls) else "starting"
                    return entry(
                        state,
                        "unknown",
                        True,
                        blocked,
                        reservation_launch_id=rid,
                        uncertain=True,
                    )
                if blocked == "pending-launch-unverified":
                    return entry(
                        "unknown",
                        "unknown",
                        False,
                        blocked,
                        reservation_launch_id=rid,
                        uncertain=True,
                        group_block=blocked,
                    )
                if blocked == "state-record-damaged":
                    return entry(
                        "unknown",
                        "unknown",
                        False,
                        blocked,
                        reservation_launch_id=rid,
                        uncertain=True,
                    )
                if blocked in ("state-cleanup-failed", "configuration-changed", "pending-record-damaged"):
                    return entry(
                        "unknown",
                        "unknown",
                        True,
                        blocked,
                        reservation_launch_id=rid,
                        uncertain=True,
                        group_block=blocked,
                    )
                ownership = "managed" if ownership_ok else "unknown"
                active = has_procs or tcp_any or reservation.handle is not None or reservation.pid is not None
                state = "loading" if (tcp_any or open_check_urls) else ("starting" if active else "unknown")
                return entry(
                    state,
                    ownership,
                    bool(active),
                    blocked,
                    reservation_launch_id=rid,
                    uncertain=not ownership_ok,
                )

            if ownership_ok and ready and (has_procs or matched_shared_ok):
                return entry(
                    "ready",
                    "managed",
                    True,
                    "ready",
                    reservation_launch_id=rid,
                    release="ready",
                )

            if has_procs:
                if verification.status == "verified":
                    timed_out = now > reservation.deadline
                    state = "loading" if (tcp_any or open_check_urls) else "starting"
                    reason = "startup-timeout" if timed_out else state
                    return entry(
                        state,
                        "managed",
                        True,
                        reason,
                        reservation_launch_id=rid,
                    )
                if verification.status == "protected":
                    reason = (
                        "launcher-exited-unverified"
                        if (unrecorded or launch_is_launcher(svc["start"]))
                        else "process-unverified"
                    )
                    state = "loading" if tcp_any else "starting"
                    return entry(
                        state,
                        "unknown",
                        True,
                        reason,
                        reservation_launch_id=rid,
                        uncertain=True,
                    )

            # No verified live processes.
            if verification.damaged:
                return entry(
                    "unknown",
                    "unknown",
                    False,
                    "state-record-damaged",
                    reservation_launch_id=rid,
                    uncertain=True,
                )
            if protected:
                reason = "launcher-exited-unverified" if unrecorded else "process-unverified"
                if reason == "launcher-exited-unverified" and ready and (tcp_any or matched_shared_ok):
                    return entry(
                        "ready",
                        "unknown",
                        True,
                        reason,
                        reservation_launch_id=rid,
                        uncertain=True,
                    )
                state = "loading" if tcp_any else "starting"
                return entry(
                    state,
                    "unknown",
                    True,
                    reason,
                    reservation_launch_id=rid,
                    uncertain=True,
                )

            handle = reservation.handle
            code = None
            exited = False
            if handle is not None:
                try:
                    code = handle.poll()
                except Exception:
                    code = None
                exited = code is not None

            if handle is None and not reservation.restored:
                # Coordinator in the middle of dispatching; keep reserved.
                timed_out = now > reservation.deadline
                return entry(
                    "starting",
                    "managed" if ownership_ok else "unknown",
                    bool(ownership_ok),
                    "startup-timeout" if timed_out else "starting",
                    reservation_launch_id=rid,
                )

            if reservation.restored and reservation.pid is not None and not exited:
                # Verify restored process identity directly (ownership save pending).
                status, info = self.backend.lookup(reservation.pid)
                if status == "ok" and info is not None and self._identity_matches_res(reservation, info):
                    timed_out = now > reservation.deadline
                    return entry(
                        "starting",
                        "unknown",
                        True,
                        "startup-timeout" if timed_out else "starting",
                        reservation_launch_id=rid,
                        uncertain=True,
                    )
                if status == "denied":
                    return entry(
                        "starting",
                        "unknown",
                        True,
                        "process-unverified",
                        reservation_launch_id=rid,
                        uncertain=True,
                    )

            if handle is not None and not exited and not reservation.restored:
                return entry(
                    "starting",
                    "unknown",
                    True,
                    reservation.launch_error or "process-unverified",
                    reservation_launch_id=rid,
                    uncertain=True,
                )

            # Root/wrapper has exited (or restored without a verified process).
            live_children = list(unrecorded) + [
                child for child in self._scan_res_children(reservation)
            ]
            if live_children:
                ready_unknown = ready and (tcp_any or matched_shared_ok)
                if ready_unknown:
                    return entry(
                        "ready",
                        "unknown",
                        True,
                        "launcher-exited-unverified",
                        reservation_launch_id=rid,
                        uncertain=True,
                    )
                state = "loading" if tcp_any else "starting"
                return entry(
                    state,
                    "unknown",
                    True,
                    "launcher-exited-unverified",
                    reservation_launch_id=rid,
                    uncertain=True,
                )

            if launch_is_launcher(svc["start"]):
                if ready and (tcp_any or matched_shared_ok):
                    return entry(
                        "ready",
                        "unknown",
                        True,
                        "launcher-exited-unverified",
                        reservation_launch_id=rid,
                        uncertain=True,
                    )
                state = "loading" if tcp_any else "starting"
                return entry(
                    state,
                    "unknown",
                    True,
                    "launcher-exited-unverified",
                    reservation_launch_id=rid,
                    uncertain=True,
                )

            # Confirmed direct-launch exit with no surviving children.
            if code is not None and code not in (0, None):
                reason = f"exit-code-{code}"
            else:
                reason = "exited"
            if reservation.restored or exited:
                return entry(
                    "failed",
                    "unknown",
                    False,
                    reason,
                    reservation_launch_id=rid,
                    release="failed",
                )
            return entry(
                "starting",
                "unknown",
                False,
                "exited",
                reservation_launch_id=rid,
                uncertain=True,
            )

        # No reservation for this service.
        if damaged:
            return entry("unknown", "unknown", False, "state-record-damaged", uncertain=True)

        if shared:
            if ident_state == "matched" and matched_sid == sid:
                ownership = (
                    "managed"
                    if verification.status == "verified"
                    else ("unknown" if protected else "external")
                )
                ready = check_ok if plan.urls else True
                if ready or (identity_only and plan.urls == []):
                    reason = "ready" if ownership != "external" else "external"
                    return entry("ready", ownership, True, reason)
                return entry("unhealthy", ownership, True, check_reason)

            if ident_state == "matched":
                # Another sibling owns the shared listener.
                if tcp_any:
                    if verification.status == "verified":
                        return entry("unknown", "managed", True, "identity-mismatch", startup_unverified=False)
                    if protected:
                        return entry("unknown", "unknown", False, "process-unverified", uncertain=True)
                    if failure:
                        return entry("failed", "unknown", False, failure.get("reason", "failed"))
                    return entry("stopped", "unknown", False, "stopped")

            elif ident_state in ("none", "ambiguous", "malformed", "unavailable"):
                if verification.status == "verified":
                    return entry("unknown", "managed", True, f"identity-{ident_state}", startup_unverified=True)
                if protected:
                    return entry("unknown", "unknown", False, "process-unverified", uncertain=True)
                return entry("unknown", "unknown", False, f"identity-{ident_state}")

        # Generic non-shared or shared-inactive path.
        if tcp_any:
            ownership = (
                "managed"
                if verification.status == "verified"
                else ("unknown" if protected else "external")
            )
            if check_ok:
                reason = "ready" if ownership != "external" else "external"
                return entry("ready", ownership, True, reason, startup_unverified=False)
            result = entry("unhealthy", ownership, True, check_reason)
            result["startup_unverified"] = ownership == "managed"
            return result

        if has_procs:
            result = entry("unhealthy", "managed", True, "not-listening", startup_unverified=True)
            return result

        if protected:
            return entry("unknown", "unknown", False, "process-unverified", uncertain=True)

        if cleanup_blocked:
            return entry(
                "stopped",
                "unknown",
                False,
                "stopped",
                group_block=cleanup_blocked,
            )

        if failure:
            return entry("failed", "unknown", False, failure.get("reason", "failed"))

        return entry("stopped", "unknown", False, "stopped")

    def _apply_capabilities(
        self,
        svc: dict,
        entry: dict,
        *,
        raw: dict,
        identity: dict,
        tcp_results: dict,
        svc_eps: list,
        verification: Verification,
        reservations: dict,
        current_res: Reservation | None,
        damaged_pending: str | None,
        cleanup_blocked: str | None,
        now: float,
    ) -> dict:
        sid = svc["id"]
        entry.pop("release", None)
        entry.pop("reservation_launch_id", None)
        state = entry["state"]
        ownership = entry["ownership"]
        specific_reasons = {
            "state-record-damaged",
            "launcher-exited-unverified",
            "ownership-save-failed",
            "pending-save-failed",
            "pending-launch-unverified",
            "pending-cleanup-failed",
            "state-cleanup-failed",
            "process-unverified",
            "launch-record-mismatch",
            "pending-record-damaged",
            "pending-record-unreadable",
            "configuration-changed",
        }

        if state in ACTIVE_STATES:
            entry["running"] = True

        res_blocked = current_res.blocked_reason if current_res is not None else None

        # ---- can_stop -------------------------------------------------------
        can_stop = (
            not self.example_mode
            and ownership == "managed"
            and state in ("starting", "loading", "ready", "unhealthy", "unknown")
            and state != "stopping"
            and bool(verification.verified)
            and not entry.get("uncertain")
            and not cleanup_blocked
            and not (current_res is not None and res_blocked in (
                "pending-launch-unverified",
                "state-record-damaged",
                "launch-record-mismatch",
                "pending-record-damaged",
                "state-cleanup-failed",
                "pending-cleanup-failed",
            ))
        )
        if not can_stop:
            if self.example_mode:
                entry["reason"] = "read-only"
            elif state == "stopping":
                entry["reason"] = "stopping"
            elif cleanup_blocked:
                entry["reason"] = "state-cleanup-failed"
            elif damaged_pending:
                entry["reason"] = "pending-record-damaged"
            elif res_blocked:
                entry["reason"] = res_blocked
            elif entry.get("uncertain"):
                if entry["reason"] not in specific_reasons:
                    if ownership == "unknown" and state in ("ready", "unhealthy"):
                        entry["reason"] = "ownership-unknown"
                    else:
                        entry["reason"] = "process-unverified"
            elif ownership == "external":
                entry["reason"] = "external"
            elif ownership == "unknown" and state in ACTIVE_STATES:
                if entry["reason"] not in specific_reasons:
                    entry["reason"] = "ownership-unknown"
        entry["can_stop"] = bool(can_stop)

        # ---- can_start ------------------------------------------------------
        can_start = False
        reason = entry["reason"]
        if self.example_mode:
            reason = "read-only"
        elif cleanup_blocked:
            reason = "state-cleanup-failed"
        elif damaged_pending:
            reason = "pending-record-damaged"
        elif state in ("stopped", "failed"):
            block_reason = None
            gkey = self._key(svc)
            res = reservations.get(gkey)
            if res is not None:
                owner_side = raw.get(res.service_id, {}) if res.kind == "start" else {}
                if (
                    raw.get(sid, {}).get("group_block") == "configuration-changed"
                    or owner_side.get("group_block") == "configuration-changed"
                ):
                    block_reason = "configuration-changed"
                else:
                    block_reason = "group-busy"
            if block_reason is None:
                launch_reason = self.backend.validate_launch(svc, self.root)
                if launch_reason:
                    block_reason = launch_reason

            shared_ep = None
            for ep in svc_eps:
                if ep in self.shared_endpoints:
                    shared_ep = ep
                    break
            shared_switch_ok = False
            if block_reason is None and shared_ep is not None:
                ident_state, matched_sid = identity.get(shared_ep, ("inactive", None))
                if ident_state == "matched" and matched_sid and matched_sid != sid:
                    owner = raw.get(matched_sid, {})
                    if owner.get("group_block"):
                        block_reason = owner["group_block"]
                    elif owner.get("ownership") == "managed" and not owner.get("startup_unverified") and not owner.get("uncertain"):
                        shared_switch_ok = True
                    else:
                        block_reason = (
                            "sibling-external"
                            if owner.get("ownership") == "external"
                            else ("sibling-unverified-launch" if owner.get("startup_unverified") else "sibling-unknown")
                        )
                elif ident_state in ("none", "ambiguous", "malformed", "unavailable"):
                    block_reason = f"identity-{ident_state}"
                elif ident_state == "matched" and matched_sid == sid:
                    block_reason = "already-running"

            if block_reason is None and svc.get("group"):
                for sib in self._siblings(svc):
                    so = raw.get(sib["id"], {})
                    s_state = so.get("state")
                    s_owner = so.get("ownership")
                    if so.get("group_block"):
                        block_reason = so["group_block"]
                        break
                    if s_state in ACTIVE_STATES:
                        if s_owner == "managed" and not so.get("uncertain") and not so.get("startup_unverified"):
                            continue
                        block_reason = (
                            "sibling-external"
                            if s_owner == "external"
                            else ("sibling-unverified-launch" if so.get("startup_unverified") else "sibling-unknown")
                        )
                        break
                    if s_state == "unknown":
                        block_reason = "sibling-unknown"
                        break

            if block_reason is None and not shared_switch_ok:
                if any(tcp_results.get(ep) for ep in svc_eps):
                    block_reason = "endpoint-busy"

            if block_reason is None:
                can_start = True
                if shared_switch_ok:
                    reason = "switch"
                elif state == "failed":
                    reason = entry["reason"] if entry["reason"] not in ("stopped",) else "failed"
                else:
                    reason = "stopped"
            else:
                reason = block_reason
        elif state == "unknown":
            reason = entry["reason"]
        entry["can_start"] = bool(can_start)
        entry["reason"] = reason
        return entry

    # -- lifecycle actions ----------------------------------------------------

    def _abort_reservation(self, key: str, reservation: Reservation) -> None:
        with self._state_lock:
            if self._reservations.get(key) is reservation:
                self._reservations.pop(key, None)
            self._action_epoch += 1
        self._notify_change()

    def _set_failure(self, sid: str, reason: str, now: float) -> None:
        with self._state_lock:
            self._failures[sid] = {"reason": reason, "at": now}

    def _clients_using_native_stop(self, svc: dict) -> int:
        target = svc.get("stop_native")
        if not target:
            return 0
        count = 0
        for other in self.services.values():
            if other.get("stop_native") == target and (other.get("cwd") or "") == (
                svc.get("cwd") or ""
            ):
                count += 1
        return count

    def _endpoints_released(self, svc: dict) -> bool:
        for ep in self._service_endpoints(svc):
            if self.prober.tcp(ep[0], ep[1], timeout=0.15):
                return False
        return True

    def _wait_for_shutdown(self, svc: dict, timeout: float) -> bool:
        deadline = self.clock.now() + timeout
        while True:
            with self._ownership_lock:
                verification = self.store.verify(svc["id"])
            procs_alive = any(self._still_alive(svc, p) for p in verification.verified)
            if not procs_alive and not verification.uncertain and self._endpoints_released(svc):
                return True
            if self.clock.now() >= deadline:
                return False
            self.clock.sleep(0.05)

    def _still_alive(self, svc: dict, info: ProcessInfo) -> bool:
        status, current = self.backend.lookup(info.pid)
        if status == "denied":
            return True
        if status != "ok" or current is None:
            return False
        if abs(float(current.create_time) - float(info.create_time)) > 0.05:
            return False
        return True

    def _stop_verified(self, svc: dict, observed: dict, now: float) -> dict:
        """Stop a service whose ownership is verified managed.  Never fences anything else."""
        sid = svc["id"]
        key = self._key(svc)
        with self._ownership_lock:
            verification = self.store.verify(sid)
        with self._state_lock:
            current_res = self._reservations.get(key)
        res_for = (
            current_res
            if current_res is not None
            and current_res.service_id == sid
            and current_res.kind == "start"
            else None
        )
        p_status, p_record = self.pending_store.inspect(sid)
        mismatch = self._configuration_mismatch(
            svc, verification, p_record if p_status == "ok" else None, res_for
        )
        if mismatch["mismatch"]:
            return {
                "stopped": False,
                "reason": "configuration-changed",
                "msg": "launch configuration changed",
            }

        if verification.damaged:
            return {"stopped": False, "reason": "state-record-damaged", "msg": "ownership record is damaged"}
        if verification.status == "verified" and verification.uncertain:
            return {"stopped": False, "reason": "process-unverified", "msg": "unverifiable child"}
        if verification.status == "protected":
            return {"stopped": False, "reason": "process-unverified", "msg": "unverifiable process"}

        if verification.status != "verified":
            if self._endpoints_released(svc):
                try:
                    with self._ownership_lock:
                        if verification.status in ("none", "stale"):
                            self.store.remove(sid)
                        self.pending_store.remove(sid)
                except OSError:
                    with self._state_lock:
                        self._cleanup_blocked[sid] = "state-cleanup-failed"
                    return {"stopped": False, "reason": "state-cleanup-failed", "msg": "state cleanup failed"}
                return {"stopped": True, "reason": "stopped", "msg": "nothing to stop"}
            return {"stopped": False, "reason": "ownership-unknown", "msg": "listener is not managed"}

        stop_timeout = float(self.dashboard.get("stop_timeout_seconds", 10))
        notes = []

        # Native stop only when its scope is verifiable and not shared.
        if svc.get("stop_native"):
            if self._clients_using_native_stop(svc) > 1:
                notes.append("native stop skipped (shared scope)")
            else:
                with self._ownership_lock:
                    recheck = self.store.verify(sid)
                if recheck.status != "verified" or recheck.uncertain:
                    return {"stopped": False, "reason": "ownership-unknown", "msg": "ownership changed"}
                p_status2, p_record2 = self.pending_store.inspect(sid)
                if self._configuration_mismatch(
                    svc, recheck, p_record2 if p_status2 == "ok" else None, res_for
                )["mismatch"]:
                    return {"stopped": False, "reason": "configuration-changed", "msg": "launch configuration changed"}
                native = self.backend.run_native_stop(
                    svc["stop_native"], svc.get("cwd"), stop_timeout
                )
                if not native.get("ran") or native.get("timed_out") or native.get("returncode") not in (0, None):
                    notes.append("native stop timed out" if native.get("timed_out") else "native stop failed")
                if self._wait_for_shutdown(svc, stop_timeout):
                    try:
                        with self._ownership_lock:
                            self.store.remove(sid)
                            self.pending_store.remove(sid)
                    except OSError:
                        with self._state_lock:
                            self._cleanup_blocked[sid] = "state-cleanup-failed"
                        return {"stopped": False, "reason": "state-cleanup-failed", "msg": "state cleanup failed"}
                    with self._state_lock:
                        self._cleanup_blocked.pop(sid, None)
                    return {"stopped": True, "reason": "stopped", "msg": "; ".join(["stopped"] + notes)}

        # Revalidate immediately before force termination.
        with self._ownership_lock:
            recheck = self.store.verify(sid)
        if recheck.status == "protected":
            return {"stopped": False, "reason": "process-unverified", "msg": "unverifiable process"}
        if recheck.status == "verified":
            if recheck.uncertain:
                return {"stopped": False, "reason": "process-unverified", "msg": "unverifiable child"}
            p_status3, p_record3 = self.pending_store.inspect(sid)
            if self._configuration_mismatch(
                svc, recheck, p_record3 if p_status3 == "ok" else None, res_for
            )["mismatch"]:
                return {"stopped": False, "reason": "configuration-changed", "msg": "launch configuration changed"}
            root_pid = (recheck.record or {}).get("pid")
            ordered = sorted(recheck.verified, key=lambda p: 0 if p.pid == root_pid else 1)
            for proc in reversed(ordered):
                self.backend.kill(proc.pid)
            if not self._wait_for_shutdown(svc, stop_timeout):
                return {
                    "stopped": False,
                    "reason": "terminate-failed",
                    "msg": "; ".join(["verified process still alive after terminate"] + notes),
                }
            try:
                with self._ownership_lock:
                    self.store.remove(sid)
                    self.pending_store.remove(sid)
            except OSError:
                with self._state_lock:
                    self._cleanup_blocked[sid] = "state-cleanup-failed"
                return {"stopped": False, "reason": "state-cleanup-failed", "msg": "state cleanup failed"}
            with self._state_lock:
                self._cleanup_blocked.pop(sid, None)
            return {"stopped": True, "reason": "stopped", "msg": "; ".join(["stopped"] + notes)}

        if self._endpoints_released(svc):
            try:
                with self._ownership_lock:
                    self.store.remove(sid)
                    self.pending_store.remove(sid)
            except OSError:
                with self._state_lock:
                    self._cleanup_blocked[sid] = "state-cleanup-failed"
                return {"stopped": False, "reason": "state-cleanup-failed", "msg": "state cleanup failed"}
            with self._state_lock:
                self._cleanup_blocked.pop(sid, None)
            return {"stopped": True, "reason": "stopped", "msg": "; ".join(["stopped"] + notes)}
        return {"stopped": False, "reason": "port-still-open", "msg": "endpoint still answers"}

    def pending_launches(self) -> list[dict]:
        items = []
        for sid in self.pending_store.existing_ids():
            record, damaged = self.pending_store.load_status(sid)
            if damaged:
                items.append({"service_id": sid, "phase": "damaged", "reason": "pending-record-damaged"})
            elif record:
                items.append(
                    {
                        "service_id": sid,
                        "phase": str(record.get("phase") or ""),
                        "reason": str(record.get("reason") or ""),
                    }
                )
        return items

    def resolve_unresolved_launch(self, sid: str, *, confirm_shutdown: bool = False) -> tuple[bool, str]:
        """Operator-confirmed resolution after independent shutdown verification.

        Reads pending identity from disk before trusting the absence of an
        ownership record.  Never force-stops anything; refuses while a verified
        process, matching pending process, surviving child, denied/incomplete
        identity, changed launch record or open endpoint remains.
        """
        svc = self.services.get(sid)
        if svc is None:
            return False, "unknown-service"
        if not confirm_shutdown:
            return False, "confirmation-required"

        key = self._key(svc)
        pending_path = self.pending_store.path(sid)
        owner_path = self.store.path(sid)
        snap_pending = self._state_snapshot(pending_path)
        snap_owner = self._state_snapshot(owner_path)
        if snap_pending[0] == "unreadable":
            return False, "pending-record-unreadable"
        if snap_owner[0] == "unreadable":
            return False, "state-record-unreadable"

        p_status, p_record = self.pending_store.inspect(sid)
        if p_status == "unreadable":
            return False, "pending-record-unreadable"
        initial_launch_id = (
            str(p_record.get("launch_id") or "") if p_status == "ok" and p_record else None
        )

        with self._state_lock:
            reservation = self._reservations.get(key)
        res_for = (
            reservation
            if reservation is not None
            and reservation.service_id == sid
            and reservation.kind == "start"
            else None
        )
        if res_for is not None:
            if (
                p_status != "ok"
                or initial_launch_id is None
                or res_for.launch_id != initial_launch_id
            ):
                return False, "pending-record-changed"

        with self._ownership_lock:
            verification = self.store.verify(sid)
        if verification.status == "verified":
            return False, "verified-process-still-running"
        if verification.status == "protected" and verification.uncertain and not verification.damaged:
            return False, "unverified-process-may-be-running"

        if self._attached_start_handle_alive(sid):
            return False, "pending-process-still-running"

        if p_status == "ok":
            act, unc, why = self._pending_identity_evidence(svc, p_record)
            if act or unc:
                return False, why or "unverified-process-may-be-running"

        if not self._endpoints_released(svc):
            return False, "endpoint-still-open"

        try:
            with self._ownership_lock:
                if (
                    self._state_snapshot(pending_path) != snap_pending
                    or self._state_snapshot(owner_path) != snap_owner
                ):
                    return False, "pending-record-changed"
                if p_status == "ok":
                    st2, rec2 = self.pending_store.inspect(sid)
                    if (
                        st2 != "ok"
                        or not rec2
                        or str(rec2.get("launch_id") or "") != (initial_launch_id or "")
                    ):
                        return False, "pending-record-changed"
                self.store.remove(sid)
                self.pending_store.remove(sid)
        except OSError:
            with self._state_lock:
                self._cleanup_blocked[sid] = "state-cleanup-failed"
                self._action_epoch += 1
            return False, "state-cleanup-failed"

        with self._state_lock:
            res = self._reservations.get(key)
            if (
                res is not None
                and res.service_id == sid
                and res.kind == "start"
                and initial_launch_id is not None
                and res.launch_id == initial_launch_id
            ):
                self._reservations.pop(key, None)
            self._damaged_pending.pop(sid, None)
            self._cleanup_blocked.pop(sid, None)
            self._action_epoch += 1
        self._notify_change()
        return True, "resolved"

    def _discard_pending(self, svc: dict, key: str, res: Reservation) -> None:
        """Clean up a launch that never produced an attached handle."""
        try:
            self.pending_store.remove(svc["id"])
        except OSError:
            with self._state_lock:
                res.blocked_reason = "pending-cleanup-failed"
                res.phase = "blocked"
                self._action_epoch += 1
            self._notify_change()
            return
        self._abort_reservation(key, res)

    def request_start(self, sid: str) -> tuple[int, dict]:
        svc = self.services.get(sid)
        if not svc:
            return 404, {"ok": False, "msg": f"unknown service {sid}"}
        if self.example_mode:
            return 403, {"ok": False, "msg": "example configuration is read-only", "reason": "read-only"}

        key = self._key(svc)
        lock = self._locks[key]
        if not lock.acquire(blocking=False):
            return 409, {"ok": False, "msg": f"{sid}: group busy", "reason": "busy"}
        reservation: Reservation | None = None
        try:
            observed = {s["id"]: s for s in self.observe_cycle()}
            cleaned_any = False
            for candidate in [svc] + self._siblings(svc):
                stale, _why = self._mismatch_is_stale(candidate)
                if not stale:
                    continue
                cleaned, clean_reason = self._clear_stale_mismatch(candidate)
                if not cleaned:
                    code = 500 if clean_reason == "state-cleanup-failed" else 409
                    return code, {
                        "ok": False,
                        "msg": f"{candidate['id']}: cannot clear stale configuration record ({clean_reason})",
                        "reason": clean_reason,
                    }
                cleaned_any = True
            if cleaned_any:
                observed = {s["id"]: s for s in self.observe_cycle()}
            current = observed[sid]
            if current["state"] == "unknown" and current["reason"] == "configuration-changed":
                return 409, {
                    "ok": False,
                    "msg": f"{sid}: launch configuration changed; restore old command/cwd or use guarded cleanup",
                    "reason": "configuration-changed",
                }
            with self._state_lock:
                existing = self._reservations.get(key)

            if existing is not None:
                if existing.service_id == sid and existing.kind == "start":
                    return 200, {"ok": True, "msg": "already starting", "state": "starting"}
                if existing.service_id == sid and existing.kind == "stop":
                    return 409, {"ok": False, "msg": f"{sid}: stop in progress", "reason": "busy"}
                return 409, {"ok": False, "msg": f"{sid}: group is busy", "reason": "group-busy"}

            if current["state"] in ACTIVE_STATES:
                if current["ownership"] == "managed":
                    return 200, {"ok": True, "msg": "already running", "state": current["state"]}
                return 409, {
                    "ok": False,
                    "msg": f"{sid} is already running outside the dashboard",
                    "reason": "external" if current["ownership"] == "external" else "unknown",
                }

            if current["state"] == "unknown":
                return 409, {
                    "ok": False,
                    "msg": f"{sid}: cannot start ({current['reason']})",
                    "reason": current["reason"],
                }

            if current["state"] in ("stopped", "failed"):
                launch_reason = self.backend.validate_launch(svc, self.root)
                if launch_reason:
                    return 400, {
                        "ok": False,
                        "msg": f"{sid}: {launch_reason}",
                        "reason": launch_reason,
                    }
                if not current["can_start"]:
                    return 409, {
                        "ok": False,
                        "msg": f"{sid}: cannot start ({current['reason']})",
                        "reason": current["reason"],
                    }

            if current["state"] not in ("stopped", "failed"):
                return 409, {"ok": False, "msg": f"{sid}: cannot start in state {current['state']}", "reason": current["state"]}

            launch_reason = self.backend.validate_launch(svc, self.root)
            if launch_reason:
                return 400, {"ok": False, "msg": f"{sid}: {launch_reason}", "reason": launch_reason}

            now = self.clock.now()
            timeout = self._timeout_for(svc)
            fingerprint = argv_fingerprint(svc["start"], svc.get("cwd"))
            launch_id = uuid.uuid4().hex
            reservation = Reservation(
                service_id=sid,
                group_key=key,
                kind="start",
                started_at=now,
                deadline=now + timeout,
                launch_id=launch_id,
                fingerprint=fingerprint,
                phase="intent",
            )

            # Durable intent BEFORE stopping any sibling or spawning.
            try:
                self.pending_store.save_atomic(self._pending_record(svc, reservation))
            except OSError:
                return 500, {
                    "ok": False,
                    "msg": f"{sid}: could not persist launch intent",
                    "reason": "launch-intent-save-failed",
                }

            with self._state_lock:
                self._reservations[key] = reservation
                self._failures.pop(sid, None)
                self._action_epoch += 1
            self._notify_change()

            stopped_ids: list[str] = []
            for sib in self._siblings(svc):
                sib_obs = observed[sib["id"]]
                if not (
                    sib_obs["running"]
                    or sib_obs["state"] in ("unknown", "stopping")
                    or sib_obs["state"] in ACTIVE_STATES
                ):
                    continue
                if sib_obs["state"] == "unknown" or sib_obs["ownership"] != "managed":
                    self._discard_pending(svc, key, reservation)
                    reason = "sibling-external" if sib_obs["ownership"] == "external" else "sibling-unknown"
                    return 409, {
                        "ok": False,
                        "msg": f"cannot stop {sib['id']} safely (ownership {sib_obs['ownership']}); not starting {sid}",
                        "reason": reason,
                    }
                stop_result = self._stop_verified(sib, sib_obs, now)
                if not stop_result["stopped"]:
                    self._discard_pending(svc, key, reservation)
                    return 409, {
                        "ok": False,
                        "msg": f"VRAM guard: {sib['id']} still running after stop ({stop_result['reason']}) — not starting {sid}",
                        "reason": stop_result["reason"],
                    }
                stopped_ids.append(sib["id"])
                reservation.stopped_ids = list(stopped_ids)

            # Persist the dispatch deadline AFTER sibling stops, before spawn.
            dispatch_now = self.clock.now()
            reservation.started_at = dispatch_now
            reservation.deadline = dispatch_now + timeout
            try:
                self.pending_store.save_atomic(self._pending_record(svc, reservation))
            except OSError:
                self._discard_pending(svc, key, reservation)
                payload = {
                    "ok": False,
                    "msg": f"failed to start {sid}: could not persist launch deadline",
                    "reason": "launch-deadline-save-failed",
                }
                if stopped_ids:
                    payload["stopped_by_guard"] = stopped_ids
                return 500, payload

            for ep in self._service_endpoints(svc):
                if self.prober.tcp(ep[0], ep[1], timeout=0.15):
                    self._discard_pending(svc, key, reservation)
                    return 409, {
                        "ok": False,
                        "msg": f"{sid}: endpoint is still in use; not starting",
                        "reason": "endpoint-busy",
                    }

            log_path = self.root / svc["log"]
            try:
                handle = self.backend.spawn(
                    svc["start"], cwd=svc.get("cwd"), log_path=str(log_path)
                )
            except SpawnError:
                self._discard_pending(svc, key, reservation)
                self._set_failure(sid, "spawn-failed", now)
                msg = f"failed to start {sid} (spawn failed)"
                if stopped_ids:
                    msg += f" after stopping {', '.join(stopped_ids)}"
                payload = {"ok": False, "msg": msg, "reason": "spawn-failed"}
                if stopped_ids:
                    payload["stopped_by_guard"] = stopped_ids
                return 500, payload
            except Exception:
                # Exception after a process may have started: keep blocked.
                reservation.blocked_reason = "spawn-uncertain"
                reservation.phase = "blocked"
                self._save_pending_best_effort(svc, reservation, phase="blocked")
                with self._state_lock:
                    self._action_epoch += 1
                self._notify_change()
                payload = {
                    "ok": False,
                    "msg": f"failed to start {sid}: launch outcome uncertain",
                    "reason": "spawn-uncertain",
                }
                if stopped_ids:
                    payload["stopped_by_guard"] = stopped_ids
                return 500, payload

            # Attach the handle to the current reservation BEFORE any further
            # child enumeration or file I/O.
            attach_ok = False
            info = getattr(handle, "info", None)
            with self._state_lock:
                current_res = self._reservations.get(key)
                if current_res is reservation and reservation.launch_id == launch_id:
                    reservation.handle = handle
                    if info is not None:
                        reservation.pid = info.pid
                        reservation.create_time = info.create_time
                        reservation.exe = info.exe or ""
                    reservation.phase = "launched"
                    attach_ok = True
            if not attach_ok:
                if info is not None:
                    try:
                        self.backend.kill(info.pid)
                    except Exception:
                        pass
                return 409, {
                    "ok": False,
                    "msg": f"{sid}: launch superseded by a newer reservation",
                    "reason": "reservation-superseded",
                }

            # Persist launched identity (phase launched) before ownership save.
            try:
                self.pending_store.save_atomic(self._pending_record(svc, reservation))
            except OSError:
                reservation.launch_error = "pending-save-failed"
                reservation.blocked_reason = "pending-save-failed"
                reservation.phase = "ownership-pending"

            if info is not None:
                self._attempt_save_ownership(svc, reservation, info, {})
            else:
                reservation.ownership_pending = True
                reservation.launch_error = reservation.launch_error or "process-identity-unavailable"
                reservation.blocked_reason = reservation.blocked_reason or reservation.launch_error
                reservation.phase = "ownership-pending"

            if not reservation.ownership_saved or reservation.launch_error:
                err = reservation.launch_error or "ownership-save-failed"
                with self._state_lock:
                    self._action_epoch += 1
                self._notify_change()
                payload = {
                    "ok": False,
                    "msg": f"{sid}: process launched but state could not be persisted ({err}); group held",
                    "reason": err,
                    "state": "starting",
                }
                if stopped_ids:
                    payload["stopped_by_guard"] = stopped_ids
                return 500, payload

            with self._state_lock:
                self._action_epoch += 1
            self._notify_change()

            payload = {"ok": True, "msg": f"starting {sid}", "state": "starting"}
            if stopped_ids:
                payload["stopped_by_guard"] = stopped_ids
                group = svc.get("group") or ""
                payload["msg"] = (
                    f"starting {sid} · guard stopped {', '.join(stopped_ids)} ({group}: one at a time)"
                )
            return 200, payload
        except Exception:
            # Never clear a reservation that already has an attached handle or
            # durable pending record; only pre-spawn failures may be discarded.
            if reservation is not None:
                with self._state_lock:
                    current = self._reservations.get(key)
                    if current is reservation and reservation.handle is None and reservation.phase == "intent":
                        try:
                            self.pending_store.remove(sid)
                            self._reservations.pop(key, None)
                        except OSError:
                            reservation.blocked_reason = "pending-cleanup-failed"
                            reservation.phase = "blocked"
                    self._action_epoch += 1
            raise
        finally:
            lock.release()

    def request_stop(self, sid: str) -> tuple[int, dict]:
        svc = self.services.get(sid)
        if not svc:
            return 404, {"ok": False, "msg": f"unknown service {sid}"}
        if self.example_mode:
            return 403, {"ok": False, "msg": "example configuration is read-only", "reason": "read-only"}

        key = self._key(svc)
        lock = self._locks[key]
        if not lock.acquire(blocking=False):
            return 409, {"ok": False, "msg": f"{sid}: group busy", "reason": "busy"}
        try:
            observed = {s["id"]: s for s in self.observe_cycle()}
            current = observed[sid]
            with self._state_lock:
                existing = self._reservations.get(key)

            if existing is not None and existing.kind == "stop":
                return 409, {"ok": False, "stopped": False, "msg": f"{sid}: stop in progress", "reason": "stopping"}
            if existing is not None and existing.kind == "start" and existing.service_id != sid:
                return 409, {"ok": False, "stopped": False, "msg": f"{sid}: group is busy", "reason": "group-busy"}

            if current["state"] in ("stopped", "failed"):
                return 200, {"ok": True, "stopped": True, "msg": "nothing to stop"}

            if current["state"] == "unknown" and current["ownership"] != "managed":
                return 409, {
                    "ok": False,
                    "stopped": False,
                    "msg": f"cannot stop {sid}: {current['reason']}",
                    "reason": current["reason"],
                }

            if current["ownership"] != "managed":
                reason = current["reason"] if current["reason"] in (
                    "state-record-damaged",
                    "process-unverified",
                    "launcher-exited-unverified",
                    "ownership-save-failed",
                    "pending-launch-unverified",
                    "pending-record-damaged",
                ) else ("external" if current["ownership"] == "external" else "ownership-unknown")
                return 409, {
                    "ok": False,
                    "stopped": False,
                    "msg": f"cannot stop {sid}: {reason}",
                    "reason": reason,
                }

            prev_res = existing
            now = self.clock.now()
            stop_timeout = float(self.dashboard.get("stop_timeout_seconds", 10))
            stop_res = Reservation(sid, key, "stop", now, now + stop_timeout)
            with self._state_lock:
                self._reservations[key] = stop_res
                self._action_epoch += 1
            self._notify_change()

            result = {"stopped": False, "reason": "error"}
            try:
                result = self._stop_verified(svc, current, now)
            finally:
                with self._state_lock:
                    if result.get("stopped"):
                        self._reservations.pop(key, None)
                        self._failures.pop(sid, None)
                    elif prev_res is not None and prev_res.kind == "start":
                        self._reservations[key] = prev_res
                    elif self._reservations.get(key) is stop_res:
                        self._reservations.pop(key, None)
                    self._action_epoch += 1
                self._notify_change()

            if result.get("stopped"):
                return 200, {"ok": True, "stopped": True, "msg": result.get("msg", "stopped")}
            return 409, {
                "ok": False,
                "stopped": False,
                "msg": f"stop failed: {sid} ({result.get('reason', 'error')})",
                "reason": result.get("reason", "error"),
            }
        finally:
            reap = getattr(self.backend, "reap", None)
            if callable(reap):
                try:
                    reap()
                except Exception:
                    pass
            lock.release()

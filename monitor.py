"""One status monitor per dashboard process.

The monitor owns the only periodic probe loop.  HTTP handlers read its latest
snapshot; SSE subscribers wait on the same snapshot sequence, so any number of
tabs share one set of probes per interval.  The data sequence only advances
when the service payload changes; unchanged refreshes update ``check_time`` so
SSE streams can emit an observable heartbeat instead of a duplicate frame.
"""
from __future__ import annotations

import json
import threading

from manager import RealClock


class Monitor:
    def __init__(self, controller, poll_seconds: float, clock=None):
        self.controller = controller
        self.poll_seconds = max(0.05, float(poll_seconds))
        self.clock = clock or getattr(controller, "clock", None) or RealClock()
        self._cond = threading.Condition()
        self._snapshot = None
        self._seq = 0  # advances only when the services payload changes
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self.refresh_count = 0
        self._last_services_key = None

    def refresh_once(self) -> dict:
        epoch = self.controller.action_epoch
        services = self.controller.observe_cycle()
        if self.controller.action_epoch != epoch:
            # Probe results predate an action — discard and re-observe.
            services = self.controller.observe_cycle()
        payload = {
            "services": services,
            "check_time": round(float(self.clock.now()), 3),
        }
        key = json.dumps(services, sort_keys=True, separators=(",", ":"))
        with self._cond:
            self._snapshot = payload
            if key != self._last_services_key:
                self._last_services_key = key
                self._seq += 1
            self.refresh_count += 1
            self._cond.notify_all()
        return payload

    def snapshot(self) -> dict:
        with self._cond:
            snap = self._snapshot
        if snap is None:
            return self.refresh_once()
        return snap

    def current(self):
        with self._cond:
            return self._seq, self._snapshot

    def wait_change(self, last_seq: int, timeout: float):
        """Wait for a new data snapshot or until the timeout elapses."""
        with self._cond:
            if self._seq == last_seq:
                self._cond.wait(timeout)
            return self._seq, self._snapshot

    def start(self) -> None:
        if self._thread is not None:
            return
        # Synchronous initial snapshot, then the single background loop.
        self.refresh_once()
        self._thread = threading.Thread(target=self._run, name="dashboard-monitor", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self.poll_seconds)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.refresh_once()
            except Exception:
                # Keep the monitor alive; the next tick retries.
                continue

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

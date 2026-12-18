"""Monitor + SSE tests: one probe loop shared by tabs, heartbeats, reconnect."""
from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import validate_config  # noqa: E402
from fakes import (  # noqa: E402
    SHARED_PORT,
    SOLO_PORT,
    get_services,
    make_app,
    raw_config,
    refresh,
)


def sse_config():
    raw = raw_config()
    raw["dashboard"]["poll_seconds"] = 0.2
    cfg = validate_config(raw, example_mode=False, source="synthetic")
    cfg["_meta"] = {"example_mode": False, "source": "synthetic"}
    return cfg


def read_sse_event(resp):
    event = None
    data = []
    while True:
        line = resp.readline()
        if not line:
            return None
        text = line.decode("utf-8").rstrip("\r\n")
        if text == "":
            if event or data:
                return event or "message", "\n".join(data)
            continue
        if text.startswith(":"):
            continue
        if text.startswith("retry:"):
            continue
        if text.startswith("event:"):
            event = text.split(":", 1)[1].strip()
        elif text.startswith("data:"):
            data.append(text.split(":", 1)[1].strip())


class SseTests(unittest.TestCase):
    def setUp(self):
        self.app, self.backend, self.prober, self.clock, self.tmp = make_app(config=sse_config())
        self.addCleanup(self.tmp.cleanup)
        self.monitor = self.app.extensions["dashboard"].monitor
        self.prober.set_tcp(SHARED_PORT, True)
        self.prober.set_models(SHARED_PORT, ["alpha-model"])
        self.monitor.refresh_once()

    def _open_stream(self, port):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/events", headers={"Accept": "text/event-stream"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))
        return conn, resp

    def _read_until(self, resp, predicate, max_events=30):
        seen = []
        for _ in range(max_events):
            item = read_sse_event(resp)
            self.assertIsNotNone(item, "SSE stream closed unexpectedly")
            event, data = item
            seen.append((event, data))
            if predicate(event, data):
                return event, data, seen
        self.fail(f"predicate not met; saw {seen[-5:]}")

    def test_two_tabs_one_probe_loop_heartbeat_and_reconnect(self):
        from werkzeug.serving import make_server

        server = make_server("127.0.0.1", 0, self.app, threaded=True)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        conn1, resp1 = self._open_stream(port)
        conn2, resp2 = self._open_stream(port)
        self.addCleanup(conn1.close)
        self.addCleanup(conn2.close)

        # Both tabs get the initial full data frame.
        for resp in (resp1, resp2):
            event, data, _ = self._read_until(resp, lambda e, d: e == "message")
            payload = json.loads(data)
            by_id = {s["id"]: s for s in payload["services"]}
            self.assertEqual(by_id["model-a"]["state"], "ready")
            self.assertIn("check_time", payload)

        # /api/status must not probe on its own.
        self.prober.reset_counts()
        client = self.app.test_client()
        for _ in range(3):
            self.assertEqual(client.get("/api/status").status_code, 200)
        self.assertEqual(self.prober.tcp_calls, [])
        self.assertEqual(self.prober.http_calls, [])

        # Unchanged status: one probe set per interval, heartbeats carry new check_time.
        for step in (1, 2):
            self.prober.reset_counts()
            self.clock.advance(5)
            expected_check = round(self.clock.now(), 3)
            self.monitor.refresh_once()
            self.assertEqual(len(self.prober.tcp_calls), 4)
            self.assertEqual(
                self.prober.http_call_count(f"http://127.0.0.1:{SHARED_PORT}/v1/models"), 1
            )
            for resp in (resp1, resp2):
                event, data, _ = self._read_until(
                    resp,
                    lambda e, d, exp=expected_check: e == "heartbeat"
                    and json.loads(d).get("check_time") == exp,
                )
                self.assertEqual(event, "heartbeat")
                self.assertEqual(json.loads(data)["check_time"], expected_check)

        # A status change pushes one data frame to every connected tab.
        self.prober.set_tcp(SOLO_PORT, True)
        self.prober.set_http(f"http://127.0.0.1:{SOLO_PORT}/health", 200, "ok")
        self.clock.advance(5)
        self.prober.reset_counts()
        self.monitor.refresh_once()
        self.assertEqual(len(self.prober.tcp_calls), 4)
        for resp in (resp1, resp2):
            event, data, _ = self._read_until(
                resp,
                lambda e, d: e == "message"
                and {s["id"]: s for s in json.loads(d)["services"]}["solo"]["state"] == "ready",
            )
            self.assertEqual(event, "message")

        # Disconnect one tab; the other keeps working; reconnect works.
        conn1.close()
        self.prober.reset_counts()
        self.clock.advance(5)
        expected_check = round(self.clock.now(), 3)
        self.monitor.refresh_once()
        self.assertEqual(len(self.prober.tcp_calls), 4)
        event, data, _ = self._read_until(
            resp2,
            lambda e, d, exp=expected_check: e == "heartbeat"
            and json.loads(d).get("check_time") == exp,
        )
        self.assertEqual(event, "heartbeat")

        conn3, resp3 = self._open_stream(port)
        self.addCleanup(conn3.close)
        event, data, _ = self._read_until(resp3, lambda e, d: e == "message")
        payload = json.loads(data)
        self.assertEqual(
            {s["id"]: s for s in payload["services"]}["solo"]["state"], "ready"
        )
        self.prober.reset_counts()
        self.monitor.refresh_once()
        self.assertEqual(len(self.prober.tcp_calls), 4)  # still one set, not per tab


if __name__ == "__main__":
    unittest.main(verbosity=2)

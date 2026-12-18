"""Configuration selection, validation and identity sidecar tests."""
from __future__ import annotations

import copy
import os
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import ConfigError, load_config, normalize_alias, validate_config  # noqa: E402
from fakes import ROOT, raw_config  # noqa: E402


def base_raw():
    return {
        "dashboard": {"host": "127.0.0.1", "port": 8888, "poll_seconds": 5},
        "services": [
            {
                "id": "svc-a",
                "name": "Service A",
                "cwd": "C:/tools/example-a",
                "start": ["py", "-3", "C:/tools/example-a/serve.py"],
                "health_urls": ["http://127.0.0.1:9001/health"],
                "web_url": "http://127.0.0.1:9001/",
                "log": "logs/svc-a.log",
            },
            {
                "id": "svc-b",
                "name": "Service B",
                "cwd": "C:/tools/example-b",
                "start": ["py", "-3", "C:/tools/example-b/serve.py"],
                "health_urls": ["http://127.0.0.1:9002/health"],
                "web_url": "http://127.0.0.1:9002/",
                "log": "logs/svc-b.log",
            },
        ],
    }


def write_yaml(path: Path, data):
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


class ConfigSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dash-config-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_legacy_services_yaml_selected(self):
        write_yaml(self.root / "services.yaml", base_raw())
        cfg = load_config(self.root)
        self.assertEqual(cfg["_meta"]["source"], "services.yaml")
        self.assertFalse(cfg["_meta"]["example_mode"])
        self.assertEqual([s["id"] for s in cfg["services"]], ["svc-a", "svc-b"])

    def test_local_override_selected(self):
        write_yaml(self.root / "services.local.yaml", base_raw())
        cfg = load_config(self.root)
        self.assertEqual(cfg["_meta"]["source"], "services.local.yaml")

    def test_both_files_is_ambiguous_error(self):
        write_yaml(self.root / "services.yaml", base_raw())
        write_yaml(self.root / "services.local.yaml", base_raw())
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.root)
        self.assertIn("ambiguous", str(ctx.exception))

    def test_missing_config_never_falls_back_to_example(self):
        write_yaml(self.root / "services.example.yaml", base_raw())
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.root)
        self.assertIn("no configuration found", str(ctx.exception))

    def test_example_only_via_explicit_flag(self):
        write_yaml(self.root / "services.example.yaml", base_raw())
        cfg = load_config(self.root, example=True)
        self.assertTrue(cfg["_meta"]["example_mode"])
        self.assertEqual(cfg["_meta"]["source"], "services.example.yaml")

    def test_example_flag_missing_file_errors(self):
        with self.assertRaises(ConfigError):
            load_config(self.root, example=True)

    def test_invalid_yaml_errors(self):
        (self.root / "services.yaml").write_text("services: [unclosed", encoding="utf-8")
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.root)
        self.assertIn("valid YAML", str(ctx.exception))

    def test_missing_services_errors(self):
        write_yaml(self.root / "services.yaml", {"dashboard": {"host": "127.0.0.1", "port": 8888}})
        with self.assertRaises(ConfigError):
            load_config(self.root)

    def test_duplicate_and_unsafe_ids_rejected(self):
        raw = base_raw()
        raw["services"][1]["id"] = "svc-a"
        write_yaml(self.root / "services.yaml", raw)
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.root)
        self.assertIn("duplicate", str(ctx.exception))

        raw = base_raw()
        raw["services"][0]["id"] = "../evil"
        write_yaml(self.root / "services.yaml", raw)
        with self.assertRaises(ConfigError):
            load_config(self.root)

    def test_invalid_url_and_argv_rejected(self):
        raw = base_raw()
        raw["services"][0]["health_urls"] = ["ftp://127.0.0.1:9001/health"]
        write_yaml(self.root / "services.yaml", raw)
        with self.assertRaises(ConfigError):
            load_config(self.root)

        raw = base_raw()
        raw["services"][0]["start"] = "py -3 serve.py"
        write_yaml(self.root / "services.yaml", raw)
        with self.assertRaises(ConfigError):
            load_config(self.root)

    def test_non_loopback_host_rejected(self):
        raw = base_raw()
        raw["dashboard"]["host"] = "0.0.0.0"
        write_yaml(self.root / "services.yaml", raw)
        with self.assertRaises(ConfigError):
            load_config(self.root)

    def test_overlapping_endpoint_requires_aliases(self):
        raw = base_raw()
        raw["services"][1]["health_urls"] = ["http://127.0.0.1:9001/health"]
        raw["services"][1]["web_url"] = "http://127.0.0.1:9001/"
        write_yaml(self.root / "services.yaml", raw)
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.root)
        self.assertIn("alias", str(ctx.exception))

        raw["services"][0]["aliases"] = ["model-a"]
        raw["services"][1]["aliases"] = ["model-b"]
        write_yaml(self.root / "services.yaml", raw)
        cfg = load_config(self.root)
        self.assertEqual(cfg["services"][0]["aliases"], ["model-a"])

    def test_ambiguous_alias_rejected(self):
        raw = base_raw()
        raw["services"][1]["health_urls"] = ["http://127.0.0.1:9001/health"]
        raw["services"][1]["web_url"] = "http://127.0.0.1:9001/"
        raw["services"][0]["aliases"] = ["same-model"]
        raw["services"][1]["aliases"] = ["SAME_MODEL.gguf"]
        write_yaml(self.root / "services.yaml", raw)
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.root)
        self.assertIn("ambiguous alias", str(ctx.exception))

    def test_sidecar_adds_aliases_readiness_icon_and_rejects_bad_entries(self):
        raw = base_raw()
        raw["services"][1]["health_urls"] = ["http://127.0.0.1:9001/health"]
        raw["services"][1]["web_url"] = "http://127.0.0.1:9001/"
        write_yaml(self.root / "services.yaml", raw)
        sidecar = {
            "services": {
                "svc-a": {
                    "aliases": ["model-a"],
                    "readiness": {"url": "http://127.0.0.1:9001/health", "expect_status": 200},
                    "icon": "star",
                },
                "svc-b": {"aliases": ["model-b"]},
            }
        }
        write_yaml(self.root / "services.identity.local.yaml", sidecar)
        cfg = load_config(self.root)
        by_id = {s["id"]: s for s in cfg["services"]}
        self.assertEqual(by_id["svc-a"]["aliases"], ["model-a"])
        self.assertEqual(by_id["svc-a"]["readiness"]["expect_status"], [200])
        self.assertEqual(by_id["svc-a"]["icon"], "star")
        self.assertEqual(by_id["svc-b"]["aliases"], ["model-b"])

        # Unknown id rejected.
        bad = copy.deepcopy(sidecar)
        bad["services"]["ghost"] = {"aliases": ["x"]}
        write_yaml(self.root / "services.identity.local.yaml", bad)
        with self.assertRaises(ConfigError):
            load_config(self.root)

        # Attempting to replace base fields is rejected.
        bad = {"services": {"svc-a": {"start": ["calc.exe"]}}}
        write_yaml(self.root / "services.identity.local.yaml", bad)
        with self.assertRaises(ConfigError):
            load_config(self.root)

    def test_readiness_validation(self):
        raw = base_raw()
        raw["services"][0]["readiness"] = {
            "url": "http://127.0.0.1:9001/health",
            "expect_status": 500,
        }
        write_yaml(self.root / "services.yaml", raw)
        with self.assertRaises(ConfigError):
            load_config(self.root)

        raw = base_raw()
        raw["services"][0]["readiness"] = {"type": "identity"}
        raw["services"][0].pop("health_urls")
        raw["services"][0].pop("web_url")
        write_yaml(self.root / "services.yaml", raw)
        with self.assertRaises(ConfigError):
            load_config(self.root)

    def test_alias_normalisation_documented_variants(self):
        self.assertEqual(normalize_alias("Alpha-Model"), "alpha-model")
        self.assertEqual(normalize_alias("models/Alpha_Model.gguf"), "alpha-model")
        self.assertEqual(normalize_alias("C:\\models\\alpha-model.bin"), "alpha-model")


class ExampleModeTests(unittest.TestCase):
    def test_example_mode_is_read_only(self):
        from app import create_app
        from fakes import FakeBackend, FakeClock, FakeProber

        tmp = tempfile.TemporaryDirectory(prefix="dash-example-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        write_yaml(root / "services.example.yaml", raw_config())
        cfg = load_config(root, example=True)
        clock = FakeClock()
        backend = FakeBackend(clock)
        prober = FakeProber()
        app = create_app(
            config=cfg,
            root=ROOT,
            runtime_dir=root / "state",
            backend=backend,
            prober=prober,
            clock=clock,
            start_monitor=False,
        )
        client = app.test_client()
        status = client.get("/api/status")
        self.assertEqual(status.status_code, 200)
        services = status.get_json()["services"]
        self.assertTrue(all(not s["can_start"] and not s["can_stop"] for s in services))
        self.assertTrue(all(s["reason"] == "read-only" for s in services))

        resp = client.post("/api/gpu-a/start")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["reason"], "read-only")
        resp = client.post("/api/gpu-a/stop")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(backend.spawn_calls, [])
        self.assertEqual(backend.kill_calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)


class StartupTimeoutConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dash timeout-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _raw_no_dashboard_timeout(self):
        raw = base_raw()
        raw["dashboard"].pop("startup_timeout_seconds", None)
        return raw

    def test_default_is_90_and_dashboard_explicit_value_is_respected(self):
        cfg = validate_config(self._raw_no_dashboard_timeout(), source="test")
        self.assertEqual(cfg["dashboard"]["startup_timeout_seconds"], 90)
        self.assertTrue(all(s["startup_timeout_seconds"] == 90 for s in cfg["services"]))

        raw = self._raw_no_dashboard_timeout()
        raw["dashboard"]["startup_timeout_seconds"] = 25
        cfg = validate_config(raw, source="test")
        self.assertEqual(cfg["dashboard"]["startup_timeout_seconds"], 25)
        self.assertTrue(all(s["startup_timeout_seconds"] == 25 for s in cfg["services"]))

    def test_service_value_overrides_dashboard_and_sidecar_overrides_service(self):
        raw = self._raw_no_dashboard_timeout()
        raw["dashboard"]["startup_timeout_seconds"] = 25
        raw["services"][0]["startup_timeout_seconds"] = 12
        cfg = validate_config(raw, source="test")
        sizes = {s["id"]: s["startup_timeout_seconds"] for s in cfg["services"]}
        self.assertEqual(sizes, {"svc-a": 12, "svc-b": 25})

        write_yaml(self.root / "services.yaml", raw)
        write_yaml(
            self.root / "services.identity.local.yaml",
            {"services": {"svc-a": {"startup_timeout_seconds": 40}}},
        )
        cfg = load_config(self.root)
        sizes = {s["id"]: s["startup_timeout_seconds"] for s in cfg["services"]}
        self.assertEqual(sizes, {"svc-a": 40, "svc-b": 25})

    def test_invalid_timeout_values_are_rejected(self):
        for bad in (True, False, 0, -1, "10", None):
            with self.subTest(bad=bad):
                raw = self._raw_no_dashboard_timeout()
                raw["services"][0]["startup_timeout_seconds"] = bad
                with self.assertRaises(ConfigError):
                    validate_config(raw, source="test")
        for bad in (True, 0, -5, float("inf")):
            with self.subTest(dashboard_bad=bad):
                raw = self._raw_no_dashboard_timeout()
                raw["dashboard"]["startup_timeout_seconds"] = bad
                with self.assertRaises(ConfigError):
                    validate_config(raw, source="test")

"""Configuration loading and validation for Local AI Dashboard.

Importing this module has no side effects: nothing is read, written or executed
until ``load_config`` (or ``load_config_file``) is called.

Configuration selection (private-first, never silently falling back to the
public example)::

    services.local.yaml   preferred private configuration
    services.yaml         legacy private configuration (also supported)
    services.example.yaml only via an explicit ``--example`` flag (read-only)

An optional LOCAL-only ``services.identity.local.yaml`` sidecar may add
``aliases``, ``readiness`` and ``icon`` settings keyed by service id.  It can
never replace the base services list and unknown ids are rejected.
"""
from __future__ import annotations

import copy
import math
import re
from pathlib import Path
from urllib.parse import urlparse

import yaml

SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SAFE_GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

DEFAULT_STARTUP_TIMEOUT = 90.0
SIDECAR_FIELDS = {"aliases", "readiness", "icon", "startup_timeout_seconds"}
READINESS_KEYS = {
    "type",
    "url",
    "urls",
    "method",
    "expect_status",
    "contains",
    "json_equals",
    "timeout",
}
READINESS_TYPES = {"http", "identity"}
ALLOWED_METHODS = {"GET", "HEAD"}


class ConfigError(ValueError):
    """A configuration problem with a short, safe message (no secret values)."""


def _positive_timeout(value, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{label} must be a positive finite number")
    return float(value)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def normalize_alias(value: str) -> str:
    """Documented alias normalisation for /v1/models comparison.

    Only these variants are folded: letter case, a leading directory path,
    a trailing ``.gguf``/``.bin`` extension and underscores vs hyphens.
    Nothing is guessed from card names, list order or port numbers.
    """
    text = str(value or "").strip().lower().replace("\\", "/")
    text = text.rsplit("/", 1)[-1]
    for suffix in (".gguf", ".bin"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    return text.replace("_", "-")


def _parse_url(url, *, field: str, sid: str):
    if not isinstance(url, str) or not url.strip():
        raise ConfigError(f"service {sid!r}: {field} must be a non-empty URL string")
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise ConfigError(f"service {sid!r}: {field} is not a valid URL") from exc
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ConfigError(f"service {sid!r}: {field} must be an http(s) URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"service {sid!r}: {field} has an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ConfigError(f"service {sid!r}: {field} has an invalid port")
    return parsed


def url_endpoint(url: str):
    """Return canonical (host, port) for an already validated http(s) URL."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ("localhost", "::1"):
        host = "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return host, port


def _validate_argv(value, *, field: str, sid: str, required: bool = False):
    if value is None:
        if required:
            raise ConfigError(f"service {sid!r}: {field} is required")
        return None
    if not isinstance(value, list) or not value:
        raise ConfigError(f"service {sid!r}: {field} must be a non-empty argv array")
    for token in value:
        if not isinstance(token, str) or not token:
            raise ConfigError(f"service {sid!r}: {field} tokens must be non-empty strings")
    return list(value)


def _validate_readiness(readiness, *, sid: str):
    if readiness is None:
        return None
    if not isinstance(readiness, dict):
        raise ConfigError(f"service {sid!r}: readiness must be a mapping")
    unknown = set(readiness) - READINESS_KEYS
    if unknown:
        raise ConfigError(f"service {sid!r}: unknown readiness key(s): {', '.join(sorted(unknown))}")
    kind = readiness.get("type", "http")
    if kind not in READINESS_TYPES:
        raise ConfigError(f"service {sid!r}: readiness.type must be one of http, identity")

    out: dict = {"type": kind}
    if kind == "identity":
        extra = set(readiness) - {"type"}
        if extra:
            raise ConfigError(
                f"service {sid!r}: readiness type identity accepts no extra keys"
            )
        return out

    urls = readiness.get("urls")
    url = readiness.get("url")
    if url is not None and urls is not None:
        raise ConfigError(f"service {sid!r}: readiness takes url or urls, not both")
    if url is not None:
        urls = [url]
    if not isinstance(urls, list) or not urls:
        raise ConfigError(f"service {sid!r}: readiness needs url or urls")
    out["urls"] = []
    for item in urls:
        _parse_url(item, field="readiness url", sid=sid)
        out["urls"].append(item)

    method = str(readiness.get("method", "GET")).upper()
    if method not in ALLOWED_METHODS:
        raise ConfigError(f"service {sid!r}: readiness.method must be GET or HEAD")
    out["method"] = method

    expect = readiness.get("expect_status", None)
    if expect is None:
        out["expect_status"] = None  # default: any 2xx/3xx
    else:
        values = expect if isinstance(expect, list) else [expect]
        if not values or not all(isinstance(v, int) and not isinstance(v, bool) for v in values):
            raise ConfigError(f"service {sid!r}: readiness.expect_status must be an int or list of ints")
        if any(v < 200 or v >= 400 for v in values):
            raise ConfigError(
                f"service {sid!r}: readiness.expect_status must be a successful status (200-399)"
            )
        out["expect_status"] = list(values)

    contains = readiness.get("contains")
    if contains is not None and not isinstance(contains, str):
        raise ConfigError(f"service {sid!r}: readiness.contains must be a string")
    out["contains"] = contains

    json_equals = readiness.get("json_equals")
    if json_equals is not None:
        if (
            not isinstance(json_equals, dict)
            or set(json_equals) != {"path", "value"}
            or not isinstance(json_equals.get("path"), str)
        ):
            raise ConfigError(
                f"service {sid!r}: readiness.json_equals needs path and value"
            )
        out["json_equals"] = dict(json_equals)

    timeout = readiness.get("timeout", 2.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ConfigError(f"service {sid!r}: readiness.timeout must be a number")
    if not (0 < float(timeout) <= 30):
        raise ConfigError(f"service {sid!r}: readiness.timeout must be between 0 and 30")
    out["timeout"] = float(timeout)
    return out


def _validate_aliases(value, *, sid: str):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(f"service {sid!r}: aliases must be a list of non-empty strings")
    return [v.strip() for v in value]


def _validate_log(value, *, sid: str):
    text = value if value is not None else f"logs/{sid}.log"
    if not isinstance(text, str) or not text.strip():
        raise ConfigError(f"service {sid!r}: log must be a path string")
    path = Path(text)
    if path.is_absolute() or ".." in path.parts:
        raise ConfigError(f"service {sid!r}: log must be a relative path inside the dashboard folder")
    return text


def validate_config(raw: dict, *, example_mode: bool = False, source: str = "config") -> dict:
    """Validate a parsed services document and return a normalised copy."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{source}: top level must be a mapping")
    dash_raw = raw.get("dashboard")
    if not isinstance(dash_raw, dict):
        raise ConfigError(f"{source}: missing dashboard mapping")

    host = str(dash_raw.get("host", "127.0.0.1"))
    if host not in LOOPBACK_HOSTS:
        raise ConfigError(f"{source}: dashboard.host must be a loopback address")
    try:
        port = int(dash_raw.get("port", 8888))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{source}: dashboard.port must be an integer") from exc
    if not (1 <= port <= 65535):
        raise ConfigError(f"{source}: dashboard.port out of range")
    poll = dash_raw.get("poll_seconds", 5)
    if isinstance(poll, bool) or not isinstance(poll, (int, float)) or poll <= 0:
        raise ConfigError(f"{source}: dashboard.poll_seconds must be positive")
    startup = _positive_timeout(
        dash_raw.get("startup_timeout_seconds", 90),
        label=f"{source}: dashboard.startup_timeout_seconds",
    )
    stop_timeout = _positive_timeout(
        dash_raw.get("stop_timeout_seconds", 10),
        label=f"{source}: dashboard.stop_timeout_seconds",
    )

    services_raw = raw.get("services")
    if not isinstance(services_raw, list) or not services_raw:
        raise ConfigError(f"{source}: services must be a non-empty list")

    services = []
    seen_ids = set()
    for idx, item in enumerate(services_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"{source}: services[{idx}] must be a mapping")
        sid = item.get("id")
        if not isinstance(sid, str) or not SAFE_ID_RE.match(sid):
            raise ConfigError(f"{source}: services[{idx}] has an invalid id")
        if sid in seen_ids:
            raise ConfigError(f"{source}: duplicate service id {sid!r}")
        seen_ids.add(sid)

        name = item.get("name", sid)
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"service {sid!r}: name must be a non-empty string")

        group = item.get("group", "")
        if group is not None and group != "":
            if not isinstance(group, str) or not SAFE_GROUP_RE.match(group):
                raise ConfigError(f"service {sid!r}: invalid group name")
        else:
            group = ""

        cwd = item.get("cwd")
        if cwd is not None and (not isinstance(cwd, str) or not cwd.strip()):
            raise ConfigError(f"service {sid!r}: cwd must be a non-empty string")

        start = _validate_argv(item.get("start"), field="start", sid=sid, required=True)
        stop_native = _validate_argv(item.get("stop_native"), field="stop_native", sid=sid)

        health_urls_raw = item.get("health_urls", [])
        if health_urls_raw is None:
            health_urls_raw = []
        if not isinstance(health_urls_raw, list):
            raise ConfigError(f"service {sid!r}: health_urls must be a list")
        health_urls = []
        for url in health_urls_raw:
            _parse_url(url, field="health_urls entry", sid=sid)
            health_urls.append(url)

        web_url = item.get("web_url")
        if web_url is not None:
            _parse_url(web_url, field="web_url", sid=sid)

        readiness = _validate_readiness(item.get("readiness"), sid=sid)
        aliases = _validate_aliases(item.get("aliases"), sid=sid)

        if readiness and readiness.get("type") == "identity" and not health_urls and not web_url:
            raise ConfigError(
                f"service {sid!r}: readiness type identity needs health_urls or web_url to locate the endpoint"
            )

        if not health_urls and not web_url and not readiness:
            raise ConfigError(
                f"service {sid!r}: needs health_urls, web_url or an explicit readiness block"
            )

        icon = item.get("icon")
        if icon is not None and not isinstance(icon, str):
            raise ConfigError(f"service {sid!r}: icon must be a string")

        if "startup_timeout_seconds" in item:
            svc_startup = _positive_timeout(
                item.get("startup_timeout_seconds"),
                label=f"service {sid!r}: startup_timeout_seconds",
            )
        else:
            svc_startup = float(startup)

        services.append(
            {
                "id": sid,
                "name": name,
                "group": group,
                "cwd": cwd,
                "start": start,
                "stop_native": stop_native,
                "health_urls": health_urls,
                "web_url": web_url or "",
                "log": _validate_log(item.get("log"), sid=sid),
                "aliases": aliases,
                "readiness": readiness,
                "icon": icon,
                "startup_timeout_seconds": svc_startup,
            }
        )

    # Alias uniqueness (global) — ambiguous aliases are rejected outright.
    alias_owner: dict[str, str] = {}
    for svc in services:
        for alias in svc["aliases"]:
            norm = normalize_alias(alias)
            if not norm:
                raise ConfigError(f"service {svc['id']!r}: empty alias after normalisation")
            if norm in alias_owner and alias_owner[norm] != svc["id"]:
                raise ConfigError(
                    f"ambiguous alias {alias!r}: used by {alias_owner[norm]!r} and {svc['id']!r}"
                )
            alias_owner[norm] = svc["id"]

    # Shared endpoints need explicit, unique identity aliases.
    endpoint_services: dict[tuple, list[str]] = {}
    by_id = {s["id"]: s for s in services}
    for svc in services:
        endpoints = set()
        for url in svc["health_urls"]:
            endpoints.add(url_endpoint(url))
        if svc["web_url"]:
            endpoints.add(url_endpoint(svc["web_url"]))
        if svc["readiness"] and svc["readiness"].get("type") == "http":
            for url in svc["readiness"].get("urls", []):
                endpoints.add(url_endpoint(url))
        for ep in endpoints:
            endpoint_services.setdefault(ep, []).append(svc["id"])

    for ep, ids in endpoint_services.items():
        unique_ids = sorted(set(ids))
        if len(unique_ids) > 1:
            for sid in unique_ids:
                if not by_id[sid]["aliases"]:
                    raise ConfigError(
                        f"service {sid!r}: shares an endpoint with another service and needs explicit aliases"
                    )

    return {
        "dashboard": {
            "host": host,
            "port": port,
            "poll_seconds": float(poll),
            "startup_timeout_seconds": float(startup),
            "stop_timeout_seconds": float(stop_timeout),
        },
        "services": services,
        "_meta": {"example_mode": bool(example_mode), "source": source},
    }


def _load_yaml(path: Path):
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read {path.name}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path.name} is not valid YAML") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name}: top level must be a mapping")
    return data


def _merge_sidecar(base: dict, sidecar: dict, *, source: str = "services.identity.local.yaml"):
    if not isinstance(sidecar, dict) or not isinstance(sidecar.get("services"), dict):
        raise ConfigError(f"{source}: expected a services mapping keyed by service id")
    base_services = base.get("services")
    if not isinstance(base_services, list):
        raise ConfigError("base configuration has no services list")
    by_id = {s.get("id"): s for s in base_services if isinstance(s, dict)}
    merged = copy.deepcopy(base)
    merged_by_id = {s.get("id"): s for s in merged["services"] if isinstance(s, dict)}
    for sid, override in sidecar["services"].items():
        if sid not in by_id:
            raise ConfigError(f"{source}: unknown service id {sid!r}")
        if not isinstance(override, dict):
            raise ConfigError(f"{source}: entry for {sid!r} must be a mapping")
        unknown = set(override) - SIDECAR_FIELDS
        if unknown:
            raise ConfigError(
                f"{source}: service {sid!r} may only set aliases, readiness, icon and "
                f"startup_timeout_seconds; got {', '.join(sorted(unknown))}"
            )
        target = merged_by_id[sid]
        if "aliases" in override:
            target["aliases"] = override["aliases"]
        if "readiness" in override:
            target["readiness"] = override["readiness"]
        if "icon" in override:
            target["icon"] = override["icon"]
        if "startup_timeout_seconds" in override:
            target["startup_timeout_seconds"] = override["startup_timeout_seconds"]
    return merged


def load_config_file(path, *, root=None, example_mode: bool = False, sidecar: bool = True) -> dict:
    """Load and validate one explicit configuration file."""
    path = Path(path)
    raw = _load_yaml(path)
    if sidecar and not example_mode:
        sidecar_path = path.parent / "services.identity.local.yaml"
        if sidecar_path.exists():
            raw = _merge_sidecar(raw, _load_yaml(sidecar_path))
    return validate_config(raw, example_mode=example_mode, source=path.name)


def load_config(root, *, example: bool = False) -> dict:
    """Select exactly one configuration file for the dashboard folder."""
    root = Path(root)
    local_path = root / "services.local.yaml"
    legacy_path = root / "services.yaml"
    example_path = root / "services.example.yaml"

    if example:
        if not example_path.exists():
            raise ConfigError("services.example.yaml not found")
        return load_config_file(example_path, root=root, example_mode=True, sidecar=False)

    if local_path.exists() and legacy_path.exists():
        raise ConfigError(
            "ambiguous configuration: both services.local.yaml and services.yaml exist; keep only one"
        )
    if local_path.exists():
        chosen = local_path
    elif legacy_path.exists():
        chosen = legacy_path
    else:
        raise ConfigError(
            "no configuration found: create services.local.yaml (or services.yaml), "
            "or start with --example to browse the read-only example"
        )
    return load_config_file(chosen, root=root, example_mode=False, sidecar=True)

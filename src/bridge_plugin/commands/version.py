"""`brg version`: the plugin's version next to the server's, with a minimum-version check (audit CLI-23)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from .. import __version__
from ..client import BridgeClient, client_version_headers
from ..config import BridgeConfig
from ..runtime import EXIT_ERROR, EXIT_OK, emit_output

SUPPORTED_CONTRACT_VERSIONS = ("v1",)
PLUGIN_UPDATE_MANIFEST_URL = "https://raw.githubusercontent.com/XRAY-INC/bridge-plugin/main/.claude-plugin/plugin.json"
UPDATE_CHECK_TTL_SECONDS = 6 * 3600
UPDATE_CHECK_FAIL_BACKOFF_SECONDS = 15 * 60
UPDATE_COMMAND_HINT = "brg self-update"


def _version_tuple(raw: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", str(raw or ""))[:3]
    return tuple(int(p) for p in parts) if parts else (0,)


def compare_versions(left: str, right: str) -> int:
    """Return -1, 0 or 1 comparing two dotted versions by their numeric parts."""
    a, b = _version_tuple(left), _version_tuple(right)
    width = max(len(a), len(b))
    a += (0,) * (width - len(a))
    b += (0,) * (width - len(b))
    return (a > b) - (a < b)


def _highest_version(*candidates: str | None) -> str | None:
    best: str | None = None
    for raw in candidates:
        cleaned = str(raw or "").strip().lstrip("v")
        if not cleaned or not re.search(r"\d", cleaned):
            continue
        if best is None or compare_versions(cleaned, best) > 0:
            best = cleaned
    return best


def get_version_cache_path(config: BridgeConfig) -> Path:
    """Return path to the local plugin version-check cache file."""
    return config.cache_dir / "version-check.json"


def _write_version_cache_atomic(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def read_version_cache(config: BridgeConfig) -> dict[str, Any] | None:
    """Read cached version-check metadata from disk without performing any network calls."""
    path = get_version_cache_path(config)
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else None
    except Exception:
        return None


def _parse_update_ttl(config: BridgeConfig) -> float:
    raw = str(config.env.get("BRIDGE_UPDATE_CHECK_TTL") or "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return float(UPDATE_CHECK_TTL_SECONDS)


def get_cached_update_status(
    config: BridgeConfig,
    *,
    plugin_version: str = __version__,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute update availability strictly from local cache (zero network I/O)."""
    now_ts = time.time() if now is None else float(now)
    cache = read_version_cache(config) or {}
    latest_raw = cache.get("latestVersion")
    min_raw = cache.get("minVersion")
    latest_version = str(latest_raw).strip().lstrip("v") if isinstance(latest_raw, str) and latest_raw.strip() else None
    min_version = str(min_raw).strip().lstrip("v") if isinstance(min_raw, str) and min_raw.strip() else None

    checked_at_raw = cache.get("checkedAt")
    checked_at = float(checked_at_raw) if isinstance(checked_at_raw, (int, float)) else None
    last_attempt_raw = cache.get("lastAttemptAt")
    last_attempt_at = float(last_attempt_raw) if isinstance(last_attempt_raw, (int, float)) else None
    source = str(cache.get("source")) if isinstance(cache.get("source"), str) and cache.get("source") else None

    update_required = bool(min_version and compare_versions(plugin_version, min_version) < 0)
    update_available = bool(
        (latest_version and compare_versions(plugin_version, latest_version) < 0) or update_required
    )
    target_version = _highest_version(latest_version, min_version) if update_available else latest_version

    ttl = _parse_update_ttl(config)
    if last_attempt_at is not None and (now_ts - last_attempt_at) < UPDATE_CHECK_FAIL_BACKOFF_SECONDS:
        stale = False
    elif checked_at is None or (now_ts - checked_at) >= ttl:
        stale = True
    else:
        stale = False

    return {
        "pluginVersion": plugin_version,
        "latestVersion": latest_version,
        "minVersion": min_version,
        "targetVersion": target_version,
        "updateAvailable": update_available,
        "updateRequired": update_required,
        "stale": stale,
        "checkedAt": checked_at,
        "source": source,
        "updateCommand": UPDATE_COMMAND_HINT if update_available else None,
    }


def _anonymous_http_get_json(
    url: str,
    *,
    timeout: float,
    transport: Any = None,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": f"bridge-plugin/{__version__}",
            **(extra_headers or {}),
        },
        method="GET",
    )
    try:
        if transport is not None:
            status_code, body_bytes = transport(req, timeout)
            if int(status_code) < 200 or int(status_code) >= 300:
                return None
            parsed = json.loads(body_bytes.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) < 200 or getattr(resp, "status", 200) >= 300:
                return None
            parsed = json.loads(resp.read().decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def refresh_version_cache(
    config: BridgeConfig,
    *,
    timeout: float = 2.5,
    transport: Any = None,
    manifest_url: str | None = None,
) -> dict[str, Any]:
    """Fetch latest plugin version anonymously and persist to version-check.json."""
    now_ts = time.time()
    cache_path = get_version_cache_path(config)
    prev = read_version_cache(config) or {}

    attempt_payload = dict(prev)
    attempt_payload["lastAttemptAt"] = now_ts
    _write_version_cache_atomic(cache_path, attempt_payload)

    target_manifest = (
        manifest_url
        or str(config.env.get("BRIDGE_UPDATE_MANIFEST_URL") or "").strip()
        or PLUGIN_UPDATE_MANIFEST_URL
    )
    sources: list[str] = []
    github_version: str | None = None
    manifest_data = _anonymous_http_get_json(target_manifest, timeout=timeout, transport=transport)
    if isinstance(manifest_data, dict) and isinstance(manifest_data.get("version"), str):
        cand = manifest_data["version"].strip().lstrip("v")
        if cand:
            github_version = cand
            sources.append("github")

    server_latest: str | None = None
    server_min: str | None = None
    api_base = str(config.api_url or "").strip().rstrip("/")
    if api_base:
        srv_raw = _anonymous_http_get_json(
            f"{api_base}/api/v1/version",
            timeout=timeout,
            transport=transport,
            extra_headers=client_version_headers(),
        )
        if isinstance(srv_raw, dict):
            srv_data = srv_raw.get("data") if isinstance(srv_raw.get("data"), dict) else srv_raw
            if isinstance(srv_data, dict):
                raw_latest = srv_data.get("latestPluginVersion")
                if isinstance(raw_latest, str) and raw_latest.strip():
                    server_latest = raw_latest.strip().lstrip("v")
                raw_min = srv_data.get("minPluginVersion") or srv_data.get("minimumPluginVersion")
                if isinstance(raw_min, str) and raw_min.strip():
                    server_min = raw_min.strip().lstrip("v")
                sources.append("server")

    if sources:
        best_latest = _highest_version(github_version, server_latest, server_min)
        new_cache = {
            "checkedAt": now_ts,
            "lastAttemptAt": now_ts,
            "latestVersion": best_latest,
            "minVersion": server_min,
            "source": "+".join(sources),
        }
        _write_version_cache_atomic(cache_path, new_cache)

    return get_cached_update_status(config, now=now_ts)


def maybe_trigger_background_version_check(
    config: BridgeConfig,
    *,
    status: dict[str, Any] | None = None,
) -> bool:
    """Spawn a detached background process to refresh version-check.json when stale."""
    if config.disabled:
        return False
    no_check = str(config.env.get("BRIDGE_NO_UPDATE_CHECK") or "").strip().lower()
    if no_check in ("1", "true", "yes", "on"):
        return False
    offline = str(config.env.get("BRIDGE_OFFLINE") or "").strip().lower()
    if offline in ("1", "true", "yes", "on"):
        return False
    if config.env.get("PYTEST_CURRENT_TEST") and not config.env.get("BRIDGE_TEST_UPDATE_CHECK"):
        return False

    eff_status = status if status is not None else get_cached_update_status(config)
    if not eff_status.get("stale", False):
        return False

    cache_path = get_version_cache_path(config)
    prev = read_version_cache(config) or {}
    prev["lastAttemptAt"] = time.time()
    _write_version_cache_atomic(cache_path, prev)

    try:
        subprocess.Popen(
            [sys.executable, "-m", "bridge_plugin.cli", "version", "--refresh-cache"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=dict(config.env),
        )
        return True
    except Exception:
        return False


def check_server_version(server: dict[str, Any], plugin_version: str = __version__) -> tuple[bool, list[str]]:
    """Compare the server's /api/v1/version body with this plugin. Returns (compatible, warnings)."""
    warnings: list[str] = []
    compatible = True
    minimum = server.get("minPluginVersion") or server.get("minimumPluginVersion")
    if minimum and compare_versions(plugin_version, str(minimum)) < 0:
        compatible = False
        warnings.append(
            f"This plugin is {plugin_version}; the server needs at least {minimum}. "
            "Update with `brg self-update --yes` (reinstalls the CLI and refreshes the Claude Code plugin)."
        )
    contract = server.get("contractVersion")
    if contract and contract not in SUPPORTED_CONTRACT_VERSIONS:
        compatible = False
        warnings.append(
            f"The server speaks API contract {contract}; this plugin supports {', '.join(SUPPORTED_CONTRACT_VERSIONS)}."
        )
    return compatible, warnings


def handle_version(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Print the plugin version and the server's, and warn when they don't fit together."""
    if getattr(args, "refresh_cache", False):
        status = refresh_version_cache(config, transport=getattr(client, "_transport", None))
        if force_json:
            emit_output({"ok": True, **status}, "", force_json=True, stdout_stream=stdout_stream)
        return EXIT_OK

    plugin = {"name": "bridge-plugin", "version": __version__}
    # Public endpoint: no key, org id or folder data is sent, so it is safe from LOCAL folders too.
    resp = client.request("GET", "/api/v1/version", require_auth=False, allow_unbound=True, anonymous=True)
    if not resp.ok:
        cached = get_cached_update_status(config)
        payload = {
            "ok": False,
            "plugin": plugin,
            "apiUrl": config.api_url,
            "latestPluginVersion": cached["latestVersion"],
            "updateAvailable": cached["updateAvailable"],
            "error": resp.error or "SERVER_VERSION_UNAVAILABLE",
            "message": str((resp.data or {}).get("message") or "Could not read /api/v1/version."),
        }
        emit_output(
            payload,
            [f"bridge-plugin {__version__}", f"Server ({config.api_url}): unavailable ({payload['error']})"],
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    body = resp.data if isinstance(resp.data, dict) else {}
    server = body.get("data") if isinstance(body.get("data"), dict) else body
    server = {k: v for k, v in server.items() if k != "ok"}

    srv_latest = server.get("latestPluginVersion")
    srv_min = server.get("minPluginVersion") or server.get("minimumPluginVersion")
    if srv_latest or srv_min:
        prev = read_version_cache(config) or {}
        now_ts = time.time()
        updated_cache = {
            "checkedAt": now_ts,
            "lastAttemptAt": now_ts,
            "latestVersion": _highest_version(
                str(srv_latest) if srv_latest else None,
                str(srv_min) if srv_min else None,
                str(prev.get("latestVersion")) if prev.get("latestVersion") else None,
            ),
            "minVersion": str(srv_min).strip().lstrip("v") if srv_min else prev.get("minVersion"),
            "source": "server",
        }
        _write_version_cache_atomic(get_version_cache_path(config), updated_cache)

    compatible, warnings = check_server_version(server)
    cached = get_cached_update_status(config)
    payload = {
        "ok": True,
        "plugin": plugin,
        "apiUrl": config.api_url,
        "server": server,
        "compatible": compatible,
        "warnings": warnings,
        "latestPluginVersion": cached["latestVersion"],
        "updateAvailable": cached["updateAvailable"],
    }
    lines = [
        f"bridge-plugin {__version__}",
        f"Server ({config.api_url}): {server.get('service', 'bridge')} {server.get('version', '?')}"
        f" · build {str(server.get('buildSha') or '?')[:12]} · contract {server.get('contractVersion', '?')}",
        *[f"Warning: {w}" for w in warnings],
    ]
    if cached["updateAvailable"] and cached["targetVersion"] and compatible:
        lines.append(
            f"Update available: v{cached['targetVersion']} (installed: v{__version__}). "
            f"Upgrade with: {UPDATE_COMMAND_HINT}"
        )
    emit_output(payload, lines, force_json=force_json, stdout_stream=stdout_stream)
    return EXIT_OK if compatible else EXIT_ERROR

"""`brg version`: the plugin's version next to the server's, with a minimum-version check (audit CLI-23)."""

from __future__ import annotations

import re
from typing import Any

from .. import __version__
from ..client import BridgeClient
from ..config import BridgeConfig
from ..runtime import EXIT_ERROR, EXIT_OK, emit_output

SUPPORTED_CONTRACT_VERSIONS = ("v1",)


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


def check_server_version(server: dict[str, Any], plugin_version: str = __version__) -> tuple[bool, list[str]]:
    """Compare the server's /api/v1/version body with this plugin. Returns (compatible, warnings)."""
    warnings: list[str] = []
    compatible = True
    minimum = server.get("minPluginVersion") or server.get("minimumPluginVersion")
    if minimum and compare_versions(plugin_version, str(minimum)) < 0:
        compatible = False
        warnings.append(
            f"This plugin is {plugin_version}; the server needs at least {minimum}. "
            "Update with `uv tool install --force git+https://github.com/XRAY-INC/bridge-plugin.git` "
            "and `/plugin update bridge@bridge-plugin`."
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
    del args
    plugin = {"name": "bridge-plugin", "version": __version__}
    # Public endpoint: no key, org id or folder data is sent, so it is safe from LOCAL folders too.
    resp = client.request("GET", "/api/v1/version", require_auth=False, allow_unbound=True, anonymous=True)
    if not resp.ok:
        payload = {
            "ok": False,
            "plugin": plugin,
            "apiUrl": config.api_url,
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
    compatible, warnings = check_server_version(server)
    payload = {
        "ok": True,
        "plugin": plugin,
        "apiUrl": config.api_url,
        "server": server,
        "compatible": compatible,
        "warnings": warnings,
    }
    lines = [
        f"bridge-plugin {__version__}",
        f"Server ({config.api_url}): {server.get('service', 'bridge')} {server.get('version', '?')}"
        f" · build {str(server.get('buildSha') or '?')[:12]} · contract {server.get('contractVersion', '?')}",
        *[f"Warning: {w}" for w in warnings],
    ]
    emit_output(payload, lines, force_json=force_json, stdout_stream=stdout_stream)
    return EXIT_OK if compatible else EXIT_ERROR

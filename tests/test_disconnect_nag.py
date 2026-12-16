"""Tests for persistent disconnect detection & NAG banner across BridgeClient, auth login, and status-bar."""

from __future__ import annotations

import json
import sys
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bridge_plugin.client import BridgeClient
from bridge_plugin.commands.auth import handle_auth_login
from bridge_plugin.commands.statusbar import DEFAULT_AUTH_HEALTH_TTL_SECONDS, render_status_bar
from bridge_plugin.config import (
    compute_api_key_fingerprint,
    load_auth_health,
    resolve_config,
)


class _DummyArgs:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


def _setup_work_repo(tmp_path: Path, key: str) -> tuple[Path, dict[str, str]]:
    repo = tmp_path / "repo"
    (repo / ".bridge").mkdir(parents=True)
    (repo / ".bridge" / "bridge.json").write_text(
        json.dumps({"organizationId": "org_acme", "repository": "acme/test"}) + "\n",
        encoding="utf-8",
    )
    cred_path = tmp_path / "credentials.json"
    env = {
        "BRIDGE_API_KEY": key,
        "BRIDGE_CREDENTIALS_PATH": str(cred_path),
        "BRIDGE_API_URL": "https://bridge.example",
    }
    return repo, env


def test_401_persists_disconnected_and_surfaces_nag_in_status_bar_until_relogin(tmp_path: Path, capsys) -> None:
    old_key = "xrkey_v1.old_revoked_payload.sig1"
    new_key = "xrkey_v1.new_valid_payload.sig2"
    repo, env = _setup_work_repo(tmp_path, old_key)
    cfg = resolve_config(cwd=repo, env=env)

    # 1. A 401 rejection on any API call persists disconnected state and prints immediate stderr NAG.
    client = BridgeClient(
        cfg,
        transport=lambda _req, _t: (
            401,
            json.dumps({"ok": False, "error": "REVOKED_WORKSPACE_API_KEY", "message": "Key revoked"}).encode(),
        ),
        env=env,
    )
    resp = client.request("GET", "/api/v1/tasks")
    assert not resp.ok
    assert resp.status_code == 401
    captured = capsys.readouterr()
    assert "[BRIDGE DISCONNECTED]" in captured.err
    assert "brg auth login" in captured.err

    health = load_auth_health(env=env)
    assert health["status"] == "disconnected"
    assert health["keyFingerprint"] == compute_api_key_fingerprint(old_key)

    # 2. Subsequent brg status-bar renders include the unmistakable NAG banner without re-probing.
    probe_calls = 0

    def fail_if_probed(_req, _t):
        nonlocal probe_calls
        probe_calls += 1
        return (200, b'{"ok": true}')

    sb = render_status_bar(cfg, probe_auth=True, probe_transport=fail_if_probed)
    assert probe_calls == 0
    assert sb["disconnected"] is True
    assert "[BRIDGE DISCONNECTED]" in sb["statusBar"]
    assert "https://bridge.example/settings#api-keys" in sb["statusBar"]

    # 3. Re-authenticating with a new key clears disconnected state cleanly.
    login_exit = handle_auth_login(
        _DummyArgs(api_key=new_key, org="org_acme"),
        cfg,
        BridgeClient(cfg, transport=lambda _r, _t: (200, b'{"ok": true, "keys": []}'), env=env),
        force_json=True,
    )
    assert login_exit == 0
    _ = capsys.readouterr()

    cfg_new = resolve_config(cwd=repo, env={**env, "BRIDGE_API_KEY": new_key})
    sb_clean = render_status_bar(cfg_new, probe_auth=False)
    assert sb_clean["disconnected"] is False
    assert "[BRIDGE DISCONNECTED]" not in sb_clean["statusBar"]


def test_cross_tenant_403_and_network_errors_do_not_trigger_disconnect_nag(tmp_path: Path) -> None:
    key = "xrkey_v1.valid_other_org.sig"
    repo, env = _setup_work_repo(tmp_path, key)
    cfg = resolve_config(cwd=repo, env=env)

    # Cross-tenant 403 must NOT mark the key as revoked/disconnected.
    c_403 = BridgeClient(
        cfg,
        transport=lambda _r, _t: (403, b'{"ok": false, "error": "FORBIDDEN_CROSS_TENANT_ACCESS"}'),
        env=env,
    )
    res_403 = c_403.request("GET", "/api/v1/tasks")
    assert not res_403.ok
    assert load_auth_health(env=env) == {}

    # Network failure / offline probe must NOT false-alarm as disconnected.
    def net_fail(_req, _timeout):
        raise urllib.error.URLError("offline")

    sb = render_status_bar(cfg, probe_auth=True, probe_transport=net_fail)
    assert sb["disconnected"] is False
    assert "[BRIDGE DISCONNECTED]" not in sb["statusBar"]


def test_stale_auth_health_triggers_cached_probe_and_catches_silent_revocation(tmp_path: Path) -> None:
    key = "xrkey_v1.silently_revoked.sig"
    repo, env = _setup_work_repo(tmp_path, key)
    cfg = resolve_config(cwd=repo, env=env)

    probe_calls = 0

    def revoked_probe(_req, _t):
        nonlocal probe_calls
        probe_calls += 1
        return (401, b'{"ok": false, "error": "REVOKED_WORKSPACE_API_KEY"}')

    sb1 = render_status_bar(cfg, probe_auth=True, probe_transport=revoked_probe)
    assert probe_calls == 1
    assert sb1["disconnected"] is True
    assert "[BRIDGE DISCONNECTED]" in sb1["statusBar"]

    # Within 30m TTL, subsequent renders use cache with 0 network calls.
    sb2 = render_status_bar(cfg, probe_auth=True, probe_transport=revoked_probe)
    assert probe_calls == 1
    assert sb2["disconnected"] is True


def test_auth_health_ttl_is_30_minutes_and_bound_repos_send_x_bridge_repo(tmp_path: Path) -> None:
    assert DEFAULT_AUTH_HEALTH_TTL_SECONDS == 1800

    key = "xrkey_v1.bound_repo.sig"
    repo, env = _setup_work_repo(tmp_path, key)
    cfg = resolve_config(cwd=repo, env=env)

    # Bound WORK repo sends x-bridge-repo on authenticated requests, never on anonymous ones.
    headers = BridgeClient(cfg, env=env).build_headers()
    assert headers["x-bridge-repo"] == "acme/test"
    anon_headers = BridgeClient(cfg, env=env).build_headers(anonymous=True)
    assert "x-bridge-repo" not in anon_headers

    # Unbound LOCAL directory never leaks repository info in x-bridge-repo.
    local_dir = tmp_path / "personal-scratch"
    local_dir.mkdir()
    local_cfg = resolve_config(cwd=local_dir, env=env)
    assert local_cfg.is_work_context is False
    local_headers = BridgeClient(local_cfg, env=env).build_headers()
    assert "x-bridge-repo" not in local_headers

    # Status-bar probe includes x-bridge-repo so Bridge updates Repos / Context.
    captured_headers: list[dict[str, str]] = []

    def ok_probe(req, _t):
        captured_headers.append({k.lower(): v for k, v in req.header_items()})
        return (200, b'{"ok": true, "keys": []}')

    sb = render_status_bar(cfg, probe_auth=True, probe_transport=ok_probe)
    assert sb["disconnected"] is False
    assert len(captured_headers) == 1
    assert captured_headers[0].get("x-bridge-repo") == "acme/test"


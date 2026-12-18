"""Client version headers, the server's HTTP 426, and the below-minimum write gate (all I/O mocked)."""

from __future__ import annotations

import io
import json
import time
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from bridge_plugin import __version__
from bridge_plugin import client as client_mod
from bridge_plugin.cli import run_cli
from bridge_plugin.client import (
    CLIENT_NAME_HEADER,
    CLIENT_VERSION_HEADER,
    EXIT_UPGRADE_REQUIRED,
    UPGRADE_REQUIRED_ERROR,
)
from bridge_plugin.commands import selfupdate as su
from bridge_plugin.commands.version import get_version_cache_path, refresh_version_cache
from bridge_plugin.config import resolve_config
from bridge_plugin.runtime import EXIT_CONFIG_MISSING, EXIT_OK

MIN_ABOVE = "99.0.0"


class NonTTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return False


def _bound(tmp_path: Path, **extra: str) -> dict[str, str]:
    (tmp_path / ".bridge.json").write_text(
        json.dumps(
            {
                "plugin": "bridge",
                "organizationId": "org_northstar",
                "apiUrl": "https://bridge.xray.tech",
                "repository": "northstar/web-app",
            }
        ),
        encoding="utf-8",
    )
    return {
        "HOME": str(tmp_path / "home"),
        "BRIDGE_API_KEY": "xrkey_v1.northstar_test_token",
        "BRIDGE_CREDENTIALS_PATH": str(tmp_path / "creds.json"),
        "BRIDGE_CACHE_DIR": str(tmp_path / "cache"),
        "BRIDGE_BRANCH": "main",
        **extra,
    }


def _cache_min(env: dict[str, str], tmp_path: Path, minimum: str) -> None:
    cfg = resolve_config(cwd=tmp_path, env=env)
    path = get_version_cache_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    path.write_text(
        json.dumps({"checkedAt": now, "lastAttemptAt": now, "latestVersion": minimum, "minVersion": minimum}),
        encoding="utf-8",
    )


class Recorder:
    def __init__(self, status: int = 200, body: dict[str, Any] | None = None) -> None:
        self.requests: list[Any] = []
        self.status = status
        self.body = body if body is not None else {"ok": True, "seam": {"id": "seam_1"}, "seams": []}

    def __call__(self, req: Any, _timeout: float) -> tuple[int, bytes]:
        self.requests.append(req)
        return self.status, json.dumps(self.body).encode("utf-8")


def _header(req: Any, name: str) -> str | None:
    return {k.lower(): v for k, v in req.header_items()}.get(name.lower())


SERVER_426 = {
    "ok": False,
    "error": {
        "code": "CLIENT_UPGRADE_REQUIRED",
        "message": "This Bridge plugin is too old.",
        "details": {
            "minPluginVersion": MIN_ABOVE,
            "installedVersion": __version__,
            "latestPluginVersion": "99.1.0",
            "updateCommand": "brg self-update",
        },
    },
}


@pytest.fixture(autouse=True)
def _reset_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "_warned_below_min", False)


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


def test_cli_requests_send_client_version_headers(tmp_path: Path) -> None:
    env = _bound(tmp_path)
    rec = Recorder()
    assert run_cli(["seam", "win", "shipped"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=rec) == EXIT_OK
    assert run_cli(["version"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=Recorder(body={"ok": True})) in (0, 1)
    req = rec.requests[0]
    assert _header(req, CLIENT_VERSION_HEADER) == __version__
    assert _header(req, CLIENT_NAME_HEADER) == "bridge-cli"


def test_anonymous_version_call_also_sends_headers(tmp_path: Path) -> None:
    env = _bound(tmp_path)
    rec = Recorder(body={"ok": True, "version": "1"})
    run_cli(["version"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=rec)
    req = rec.requests[0]
    assert _header(req, CLIENT_VERSION_HEADER) == __version__
    assert _header(req, "authorization") is None


def test_background_version_check_sends_headers_to_the_server(tmp_path: Path) -> None:
    env = _bound(tmp_path)
    cfg = resolve_config(cwd=tmp_path, env=env)
    rec = Recorder(body={"version": "1.0.0", "latestPluginVersion": "0.1.0"})
    refresh_version_cache(cfg, transport=rec)
    server_reqs = [r for r in rec.requests if "/api/v1/version" in r.full_url]
    assert server_reqs and _header(server_reqs[0], CLIENT_NAME_HEADER) == "bridge-cli"
    assert _header(server_reqs[0], CLIENT_VERSION_HEADER) == __version__


def test_mcp_requests_identify_as_bridge_mcp(tmp_path: Path) -> None:
    env = _bound(tmp_path)
    rec = Recorder()
    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "bridge_seam", "arguments": {"action": "log", "tag": "win", "summary": "via mcp"}},
    }
    out = NonTTYBuffer()
    run_cli(["mcp"], cwd=tmp_path, env=env, stdin_stream=io.StringIO(json.dumps(msg) + "\n"), stdout_stream=out, transport=rec)
    assert rec.requests, out.getvalue()
    assert all(_header(r, CLIENT_NAME_HEADER) == "bridge-mcp" for r in rec.requests)
    assert all(_header(r, CLIENT_VERSION_HEADER) == __version__ for r in rec.requests)


# ---------------------------------------------------------------------------
# Server answers 426
# ---------------------------------------------------------------------------


def test_server_426_on_write_with_auto_update_off_exits_3(tmp_path: Path) -> None:
    env = _bound(tmp_path, BRIDGE_NO_AUTO_UPDATE="1", BRIDGE_TEST_SELF_UPDATE="1")
    out = NonTTYBuffer()
    code = run_cli(["seam", "win", "x"], cwd=tmp_path, env=env, stdout_stream=out, transport=Recorder(426, SERVER_426))
    assert code == EXIT_UPGRADE_REQUIRED == EXIT_CONFIG_MISSING == 3
    payload = json.loads(out.getvalue())
    assert payload["error"] == UPGRADE_REQUIRED_ERROR
    assert payload["minPluginVersion"] == MIN_ABOVE
    assert payload["latestPluginVersion"] == "99.1.0"
    assert "BRIDGE_NO_AUTO_UPDATE" in payload["message"]


def test_server_426_raised_as_http_error_is_handled(tmp_path: Path) -> None:
    env = _bound(tmp_path, BRIDGE_NO_AUTO_UPDATE="1")

    def raising(req: Any, _t: float) -> Any:
        raise urllib.error.HTTPError(req.full_url, 426, "Upgrade Required", {}, io.BytesIO(json.dumps(SERVER_426).encode()))

    out = NonTTYBuffer()
    assert run_cli(["seam", "win", "x"], cwd=tmp_path, env=env, stdout_stream=out, transport=raising) == 3
    assert json.loads(out.getvalue())["minPluginVersion"] == MIN_ABOVE


def test_server_426_on_write_updates_then_reexecs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _bound(tmp_path, BRIDGE_TEST_SELF_UPDATE="1")
    updates: list[Any] = []
    execs: list[Any] = []
    monkeypatch.setattr(
        su, "run_self_update",
        lambda config, **k: updates.append(1) or {"ok": True, "updated": True, "updatedTo": MIN_ABOVE},
    )
    monkeypatch.setattr(su.os, "execve", lambda path, argv, environ: execs.append((path, argv, environ)))
    run_cli(["seam", "win", "x", "--json"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=Recorder(426, SERVER_426))
    assert updates == [1]
    assert len(execs) == 1
    _path, argv, environ = execs[0]
    assert argv[-4:] == ["seam", "win", "x", "--json"]
    assert environ[su.REEXEC_ENV] == "1"
    assert not su.get_lock_path(resolve_config(cwd=tmp_path, env=env)).exists()


def test_second_426_after_reexec_does_not_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _bound(tmp_path, BRIDGE_TEST_SELF_UPDATE="1", **{su.REEXEC_ENV: "1"})
    monkeypatch.setattr(su, "run_self_update", lambda *a, **k: pytest.fail("updated twice"))
    out = NonTTYBuffer()
    assert run_cli(["seam", "win", "x"], cwd=tmp_path, env=env, stdout_stream=out, transport=Recorder(426, SERVER_426)) == 3
    assert "still below" in json.loads(out.getvalue())["message"]


def test_failed_update_exits_3_with_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _bound(tmp_path, BRIDGE_TEST_SELF_UPDATE="1")
    monkeypatch.setattr(
        su, "run_self_update",
        lambda *a, **k: {"ok": False, "updated": False, "error": "INSTALL_FAILED", "message": "uv exited 2"},
    )
    monkeypatch.setattr(su.os, "execve", lambda *a: pytest.fail("re-exec after failure"))
    out = NonTTYBuffer()
    assert run_cli(["seam", "win", "x"], cwd=tmp_path, env=env, stdout_stream=out, transport=Recorder(426, SERVER_426)) == 3
    payload = json.loads(out.getvalue())
    assert "uv exited 2" in payload["message"]
    assert payload["selfUpdate"]["error"] == "INSTALL_FAILED"


def test_server_426_on_read_does_not_update(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _bound(tmp_path, BRIDGE_TEST_SELF_UPDATE="1")
    monkeypatch.setattr(su, "run_self_update", lambda *a, **k: pytest.fail("reads must not update"))
    out = NonTTYBuffer()
    assert run_cli(["seam", "list"], cwd=tmp_path, env=env, stdout_stream=out, transport=Recorder(426, SERVER_426)) == 3


def test_hook_commands_never_update_synchronously(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _bound(tmp_path, BRIDGE_TEST_SELF_UPDATE="1")
    monkeypatch.setattr(su, "make_upgrade_handler", lambda *a, **k: pytest.fail("handler installed"))
    import bridge_plugin.cli as cli_mod

    monkeypatch.setattr(cli_mod, "make_upgrade_handler", lambda *a, **k: pytest.fail("handler installed"))
    for argv in (["status-bar", "--json"], ["self-update", "--check", "--json"], ["version"]):
        run_cli(argv, cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=Recorder())


# ---------------------------------------------------------------------------
# Below the cached minPluginVersion
# ---------------------------------------------------------------------------


def test_below_min_blocks_writes_before_any_request(tmp_path: Path) -> None:
    env = _bound(tmp_path, BRIDGE_NO_AUTO_UPDATE="1")
    _cache_min(env, tmp_path, MIN_ABOVE)
    rec = Recorder()
    out = NonTTYBuffer()
    assert run_cli(["seam", "win", "x"], cwd=tmp_path, env=env, stdout_stream=out, transport=rec) == 3
    assert rec.requests == []
    payload = json.loads(out.getvalue())
    assert payload["reason"] == "below-min" and payload["minPluginVersion"] == MIN_ABOVE


def test_below_min_write_updates_then_reexecs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _bound(tmp_path, BRIDGE_TEST_SELF_UPDATE="1")
    _cache_min(env, tmp_path, MIN_ABOVE)
    execs: list[Any] = []
    monkeypatch.setattr(su, "run_self_update", lambda *a, **k: {"ok": True, "updated": True, "updatedTo": MIN_ABOVE})
    monkeypatch.setattr(su.os, "execve", lambda *a: execs.append(a))
    rec = Recorder()
    run_cli(["seam", "win", "x"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=rec)
    assert len(execs) == 1 and rec.requests == []


def test_below_min_reads_still_work_with_a_warning(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env = _bound(tmp_path, BRIDGE_TEST_SELF_UPDATE="1")
    _cache_min(env, tmp_path, MIN_ABOVE)
    rec = Recorder(body={"ok": True, "seams": []})
    assert run_cli(["seam", "list"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=rec) == EXIT_OK
    assert len(rec.requests) == 1
    assert "below the server minimum" in capsys.readouterr().err


def test_at_or_above_min_is_not_gated(tmp_path: Path) -> None:
    env = _bound(tmp_path)
    _cache_min(env, tmp_path, __version__)
    rec = Recorder()
    assert run_cli(["seam", "win", "x"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=rec) == EXIT_OK
    assert len(rec.requests) == 1


def test_gate_never_updates_under_pytest_without_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _bound(tmp_path)  # no BRIDGE_TEST_SELF_UPDATE
    _cache_min(env, tmp_path, MIN_ABOVE)
    monkeypatch.setattr(su, "run_self_update", lambda *a, **k: pytest.fail("updated under pytest"))
    out = NonTTYBuffer()
    assert run_cli(["seam", "win", "x"], cwd=tmp_path, env=env, stdout_stream=out, transport=Recorder()) == 3
    assert "pytest" in json.loads(out.getvalue())["message"]

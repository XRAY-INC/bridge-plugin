"""`brg self-update` and the automatic background update: decision logic with every subprocess mocked."""

from __future__ import annotations

import io
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from bridge_plugin import __version__
from bridge_plugin.cli import run_cli
from bridge_plugin.commands import selfupdate as su
from bridge_plugin.commands.version import get_version_cache_path
from bridge_plugin.config import resolve_config
from bridge_plugin.runtime import EXIT_ERROR, EXIT_OK

CLEAN: dict[str, str] = {}  # stands in for os.environ without PYTEST_CURRENT_TEST
UV_GIT = {"method": "uv-git"}


class NonTTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return False


def _bump(version: str, *, minor: int = 0, patch: int = 0) -> str:
    major, mi, pa = (int(x) for x in version.split("."))
    return f"{major}.{mi + minor}.{pa + patch}"


NEWER = _bump(__version__, patch=1)
NEWEST = _bump(__version__, minor=1)
OLDER = "0.0.1"


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {
        "HOME": str(tmp_path / "home"),
        "BRIDGE_CREDENTIALS_PATH": str(tmp_path / "home" / ".config" / "bridge" / "credentials.json"),
        "BRIDGE_CACHE_DIR": str(tmp_path / "cache"),
        **extra,
    }


def _cfg(tmp_path: Path, **extra: str):
    return resolve_config(cwd=tmp_path, env=_env(tmp_path, **extra))


def _cache_latest(cfg, latest: str | None, *, min_version: str | None = None) -> None:
    path = get_version_cache_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    path.write_text(
        json.dumps({"checkedAt": now, "lastAttemptAt": now, "latestVersion": latest, "minVersion": min_version}),
        encoding="utf-8",
    )


class FakeRunner:
    """Records commands; returns scripted results keyed by a substring of the command."""

    def __init__(self, results: dict[str, tuple[int, str]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.results = results or {}

    def __call__(self, cmd):
        cmd = list(cmd)
        self.calls.append(cmd)
        joined = " ".join(cmd)
        for key, (code, out) in self.results.items():
            if key in joined:
                return subprocess.CompletedProcess(cmd, code, out, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


# ---------------------------------------------------------------------------
# Install-method detection
# ---------------------------------------------------------------------------


def _uv_prefix(tmp_path: Path) -> Path:
    prefix = tmp_path / "uv" / "tools" / "bridge-plugin"
    prefix.mkdir(parents=True)
    (prefix / "uv-receipt.toml").write_text("[tool]\n", encoding="utf-8")
    return prefix


def _site_pkg(prefix: Path) -> Path:
    return prefix / "lib" / "python3.12" / "site-packages" / "bridge_plugin" / "__init__.py"


def test_detects_uv_tool_installed_from_git(tmp_path: Path) -> None:
    prefix = _uv_prefix(tmp_path)
    info = su.detect_install_method(
        dist_info={
            "installer": "uv",
            "directUrl": {"url": "https://github.com/XRAY-INC/bridge-plugin.git", "vcs_info": {"vcs": "git", "requested_revision": "v0.9.1"}},
        },
        prefix=prefix,
        package_file=_site_pkg(prefix),
    )
    assert info["method"] == "uv-git"
    assert info["requestedRevision"] == "v0.9.1"


def test_detects_uv_tool_installed_from_index(tmp_path: Path) -> None:
    prefix = _uv_prefix(tmp_path)
    info = su.detect_install_method(
        dist_info={"installer": "uv", "directUrl": None}, prefix=prefix, package_file=_site_pkg(prefix)
    )
    assert info["method"] == "uv-index"


def test_detects_pipx_git_and_index(tmp_path: Path) -> None:
    prefix = tmp_path / ".local" / "pipx" / "venvs" / "bridge-plugin"
    prefix.mkdir(parents=True)
    git = {"url": "https://github.com/XRAY-INC/bridge-plugin.git", "vcs_info": {"vcs": "git"}}
    assert su.detect_install_method(
        dist_info={"installer": "pip", "directUrl": git}, prefix=prefix, package_file=_site_pkg(prefix)
    )["method"] == "pipx-git"
    assert su.detect_install_method(
        dist_info={"installer": "pip", "directUrl": None}, prefix=prefix, package_file=_site_pkg(prefix)
    )["method"] == "pipx-index"


def test_detects_editable_and_local_checkouts(tmp_path: Path) -> None:
    prefix = _uv_prefix(tmp_path)
    editable = {"url": "file:///src/bridge-plugin", "dir_info": {"editable": True}}
    assert su.detect_install_method(
        dist_info={"installer": "uv", "directUrl": editable}, prefix=prefix, package_file=_site_pkg(prefix)
    )["method"] == "editable"
    local = {"url": "file:///src/bridge-plugin", "dir_info": {}}
    assert su.detect_install_method(
        dist_info={"installer": "uv", "directUrl": local}, prefix=prefix, package_file=_site_pkg(prefix)
    )["method"] == "editable"
    # Running straight from a git checkout (pytest here): never treated as an installed tool.
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text("", encoding="utf-8")
    venv = tmp_path / "venv"
    venv.mkdir()
    assert su.detect_install_method(
        dist_info={"installer": "pip", "directUrl": None},
        prefix=venv,
        package_file=checkout / "src" / "bridge_plugin" / "__init__.py",
    )["method"] == "editable"


def test_unrecognised_install_is_unknown(tmp_path: Path) -> None:
    venv = tmp_path / "somevenv"
    venv.mkdir()
    info = su.detect_install_method(
        dist_info={"installer": "pip", "directUrl": None}, prefix=venv, package_file=_site_pkg(venv)
    )
    assert info["method"] == "unknown"


def test_this_test_run_is_detected_as_a_dev_checkout() -> None:
    assert su.detect_install_method()["method"] == "editable"


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def test_parse_version_tags_keeps_only_release_tags_newest_first() -> None:
    refs = ["refs/tags/v0.9.0", "refs/tags/v0.10.0", "refs/tags/v0.9.1^{}", "refs/tags/latest", "refs/tags/v1.0.0-rc1"]
    assert su.parse_version_tags(refs) == ["0.10.0", "0.9.1", "0.9.0"]


def test_list_remote_versions_uses_git_ls_remote_then_github_api() -> None:
    runner = FakeRunner({"ls-remote": (0, "abc\trefs/tags/v0.9.1\ndef\trefs/tags/v0.10.2\n")})
    assert su.list_remote_versions(runner=runner, git_bin="git") == ["0.10.2", "0.9.1"]
    assert runner.calls[0][:3] == ["git", "ls-remote", "--tags"]

    failing = FakeRunner({"ls-remote": (128, "")})
    api = su.list_remote_versions(runner=failing, git_bin="git", http_get=lambda _u: [{"name": "v0.9.3"}])
    assert api == ["0.9.3"]

    def boom(_url: str) -> Any:
        raise OSError("offline")

    assert su.list_remote_versions(runner=failing, git_bin="git", http_get=boom) is None


def test_uv_git_pins_to_newest_tag() -> None:
    plan = su.plan_update(UV_GIT, installed_version=__version__, remote_versions=[NEWEST, NEWER, OLDER], update_known=True, uv_bin="uv")
    assert plan["action"] == "install"
    assert plan["targetVersion"] == NEWEST
    assert plan["commands"] == [
        ["uv", "tool", "install", "--force", f"bridge-plugin @ git+https://github.com/XRAY-INC/bridge-plugin.git@v{NEWEST}"]
    ]


def test_uv_git_falls_back_to_main_without_newer_tags() -> None:
    plan = su.plan_update(UV_GIT, installed_version=__version__, remote_versions=[__version__, OLDER], update_known=True, uv_bin="uv")
    assert plan["ref"] == "main"
    assert plan["commands"][0][-1].endswith("bridge-plugin.git@main")
    # Tags unreachable: main as well.
    assert su.plan_update(UV_GIT, installed_version=__version__, remote_versions=None, update_known=False, uv_bin="uv")["ref"] == "main"


def test_uv_git_up_to_date_is_a_noop() -> None:
    plan = su.plan_update(UV_GIT, installed_version=__version__, remote_versions=[__version__], update_known=False, uv_bin="uv")
    assert plan["action"] == "noop" and plan["commands"] == []


def test_index_and_pipx_plans() -> None:
    assert su.plan_update({"method": "uv-index"}, installed_version="0.1.0", remote_versions=None, update_known=True, uv_bin="uv")["commands"] == [
        ["uv", "tool", "upgrade", "bridge-plugin"]
    ]
    assert su.plan_update({"method": "pipx-index"}, installed_version="0.1.0", remote_versions=None, update_known=True, pipx_bin="pipx")["commands"] == [
        ["pipx", "upgrade", "bridge-plugin"]
    ]
    pipx_git = su.plan_update({"method": "pipx-git"}, installed_version="0.1.0", remote_versions=["0.2.0"], update_known=True, pipx_bin="pipx")
    assert pipx_git["commands"][0][:3] == ["pipx", "install", "--force"]
    assert pipx_git["commands"][0][-1].endswith("@v0.2.0")


def test_editable_and_unknown_are_never_touched() -> None:
    for method in ("editable", "unknown"):
        plan = su.plan_update({"method": method}, installed_version="0.1.0", remote_versions=["9.9.9"], update_known=True, uv_bin="uv")
        assert plan["action"] == "manual"
        assert plan["commands"] == []
    assert "git pull" in su.plan_update({"method": "editable"}, installed_version="0.1.0", remote_versions=None, update_known=True)["message"]


def test_missing_installer_binary_is_manual() -> None:
    plan = su.plan_update(UV_GIT, installed_version="0.1.0", remote_versions=["0.2.0"], update_known=True, uv_bin=None)
    assert plan["action"] == "manual" and "uv" in plan["message"]


# ---------------------------------------------------------------------------
# Execution (subprocesses mocked)
# ---------------------------------------------------------------------------


def test_run_self_update_installs_then_refreshes_claude_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(su, "_find_binary", lambda name, env: name)
    runner = FakeRunner({"importlib.metadata": (0, f"{NEWER}\n")})
    result = su.run_self_update(cfg, runner=runner, install=UV_GIT, remote_versions=[NEWER], claude_bin="claude")
    assert result["ok"] and result["updated"] and result["updatedTo"] == NEWER
    joined = [" ".join(c) for c in runner.calls]
    assert joined[0].startswith("uv tool install --force bridge-plugin @ git+")
    assert joined[-2:] == [
        "claude plugin marketplace update bridge-plugin",
        "claude plugin update bridge@bridge-plugin",
    ]


def test_run_self_update_without_claude_cli_skips_plugin_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(su, "_find_binary", lambda name, env: name if name == "uv" else None)
    runner = FakeRunner()
    result = su.run_self_update(cfg, runner=runner, install=UV_GIT, remote_versions=[NEWER], claude_bin=None)
    assert result["updated"] and result["pluginRefresh"] == []
    assert not any(c[0] == "claude" for c in runner.calls)


def test_plugin_refresh_failure_does_not_fail_the_update(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(su, "_find_binary", lambda name, env: name)
    runner = FakeRunner({"plugin update": (1, "nope")})
    result = su.run_self_update(cfg, runner=runner, install=UV_GIT, remote_versions=[NEWER], claude_bin="claude")
    assert result["ok"] is True
    assert result["pluginRefresh"][-1]["exitCode"] == 1


def test_install_failure_is_reported_and_skips_plugin_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(su, "_find_binary", lambda name, env: name)
    runner = FakeRunner({"tool install": (2, "boom")})
    result = su.run_self_update(cfg, runner=runner, install=UV_GIT, remote_versions=[NEWER], claude_bin="claude")
    assert result["ok"] is False and result["error"] == "INSTALL_FAILED"
    assert len(runner.calls) == 1


def test_check_only_runs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(su, "_find_binary", lambda name, env: name)
    runner = FakeRunner()
    result = su.run_self_update(cfg, check_only=True, runner=runner, install=UV_GIT, remote_versions=[NEWER], claude_bin="claude")
    assert result["plan"]["action"] == "install" and result["updated"] is False
    assert runner.calls == []


def test_cli_self_update_in_dev_checkout_prints_guidance_and_touches_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(su, "_default_runner", lambda _t: pytest.fail("must not run anything"))
    monkeypatch.setattr(su, "list_remote_versions", lambda **_k: [NEWER])
    out = NonTTYBuffer()
    code = run_cli(["self-update", "--yes", "--json"], cwd=tmp_path, env=_env(tmp_path), stdout_stream=out)
    payload = json.loads(out.getvalue())
    assert code == EXIT_ERROR
    assert payload["install"]["method"] == "editable"
    assert payload["plan"]["action"] == "manual"

    out = NonTTYBuffer()
    assert run_cli(["self-update", "--check", "--json"], cwd=tmp_path, env=_env(tmp_path), stdout_stream=out) == EXIT_OK
    assert json.loads(out.getvalue())["checkOnly"] is True


def test_cli_without_yes_in_non_tty_asks_for_confirmation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(su, "detect_install_method", lambda **_k: dict(UV_GIT))
    monkeypatch.setattr(su, "list_remote_versions", lambda **_k: [NEWER])
    monkeypatch.setattr(su, "_find_binary", lambda name, env: name)
    monkeypatch.setattr(su, "_default_runner", lambda _t: pytest.fail("must not run anything"))
    out = NonTTYBuffer()
    assert run_cli(["self-update"], cwd=tmp_path, env=_env(tmp_path), stdout_stream=out) == EXIT_ERROR
    assert json.loads(out.getvalue())["error"] == "CONFIRMATION_REQUIRED"


def test_cli_refuses_when_another_update_holds_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    assert su.acquire_lock(cfg)
    monkeypatch.setattr(su, "run_self_update", lambda *a, **k: pytest.fail("must not run"))
    out = NonTTYBuffer()
    assert run_cli(["self-update", "--yes"], cwd=tmp_path, env=_env(tmp_path), stdout_stream=out) == EXIT_ERROR
    assert json.loads(out.getvalue())["error"] == "SELF_UPDATE_LOCKED"


def test_cli_background_run_records_success_and_releases_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(
        su, "run_self_update",
        lambda *a, **k: {"ok": True, "updated": True, "updatedTo": NEWER, "plan": {}, "install": {}},
    )
    out = NonTTYBuffer()
    assert run_cli(["self-update", "--yes", "--background"], cwd=tmp_path, env=_env(tmp_path), stdout_stream=out) == EXIT_OK
    state = su.read_state(cfg)
    assert state["updatedTo"] == NEWER and state["lastResult"] == "ok" and state["updatedFrom"] == __version__
    assert not su.get_lock_path(cfg).exists()


# ---------------------------------------------------------------------------
# Automatic mode: when to run, opt-outs, lock and backoff
# ---------------------------------------------------------------------------

AVAILABLE = {"updateAvailable": True}


def test_auto_update_runs_when_update_available(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert su.should_auto_update(cfg, environ=CLEAN, status=AVAILABLE, install=UV_GIT) == (True, "update-available")


def test_auto_update_skips_when_up_to_date(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert su.should_auto_update(cfg, environ=CLEAN, status={"updateAvailable": False}, install=UV_GIT) == (False, "up-to-date")


def test_auto_update_reads_the_cached_check(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    _cache_latest(cfg, NEWER)
    assert su.should_auto_update(cfg, environ=CLEAN, install=UV_GIT)[0] is True
    _cache_latest(cfg, __version__)
    assert su.should_auto_update(cfg, environ=CLEAN, install=UV_GIT) == (False, "up-to-date")


@pytest.mark.parametrize(
    "env_key, reason",
    [
        ("BRIDGE_NO_AUTO_UPDATE", "BRIDGE_NO_AUTO_UPDATE"),
        ("BRIDGE_NO_UPDATE_CHECK", "BRIDGE_NO_UPDATE_CHECK"),
        ("BRIDGE_OFFLINE", "BRIDGE_OFFLINE"),
    ],
)
def test_auto_update_env_opt_outs(tmp_path: Path, env_key: str, reason: str) -> None:
    cfg = _cfg(tmp_path, **{env_key: "1"})
    assert su.should_auto_update(cfg, environ=CLEAN, status=AVAILABLE, install=UV_GIT) == (False, f"opted-out:{reason}")


def test_auto_update_never_runs_under_pytest(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    # Default environ is os.environ, which pytest populates with PYTEST_CURRENT_TEST.
    assert su.should_auto_update(cfg, status=AVAILABLE, install=UV_GIT) == (False, "opted-out:pytest")
    assert su.maybe_spawn_auto_update(cfg, status=AVAILABLE, install=UV_GIT, popen=lambda *a, **k: pytest.fail("spawned"))[
        "spawned"
    ] is False


def test_setup_no_auto_update_persists_the_opt_out(tmp_path: Path) -> None:
    env = _env(tmp_path)
    out = NonTTYBuffer()
    assert run_cli(["setup", "--no-auto-update"], cwd=tmp_path, env=env, stdout_stream=out) == EXIT_OK
    assert json.loads(out.getvalue())["autoUpdate"] is False
    cfg = resolve_config(cwd=tmp_path, env=env)
    assert su.should_auto_update(cfg, environ=CLEAN, status=AVAILABLE, install=UV_GIT) == (False, "opted-out:autoUpdate=false")
    # Setup touched only the setting, not the harness files.
    assert not (tmp_path / "home" / ".claude").exists()

    assert run_cli(["setup", "--auto-update"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer()) == EXIT_OK
    assert su.should_auto_update(cfg, environ=CLEAN, status=AVAILABLE, install=UV_GIT)[0] is True


def test_auto_update_skips_dev_and_unknown_installs(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert su.should_auto_update(cfg, environ=CLEAN, status=AVAILABLE, install={"method": "editable"}) == (False, "install-method:editable")
    assert su.should_auto_update(cfg, environ=CLEAN, status=AVAILABLE, install={"method": "unknown"}) == (False, "install-method:unknown")


def test_auto_update_runs_at_most_once_per_six_hours(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    spawned: list[Any] = []
    now = 1_000_000.0
    first = su.maybe_spawn_auto_update(cfg, now=now, environ=CLEAN, status=AVAILABLE, install=UV_GIT, popen=lambda *a, **k: spawned.append(a))
    assert first == {"spawned": True, "reason": "update-available"}
    assert spawned[0][0][-3:] == ["self-update", "--yes", "--background"]

    second = su.maybe_spawn_auto_update(cfg, now=now + 3600, environ=CLEAN, status=AVAILABLE, install=UV_GIT, popen=lambda *a, **k: spawned.append(a))
    assert second == {"spawned": False, "reason": "backoff"}
    later = su.maybe_spawn_auto_update(
        cfg, now=now + su.AUTO_UPDATE_INTERVAL_SECONDS + 1, environ=CLEAN, status=AVAILABLE, install=UV_GIT,
        popen=lambda *a, **k: spawned.append(a),
    )
    assert later["spawned"] is True
    assert len(spawned) == 2


def test_spawned_process_is_detached_and_logs_to_cache(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    seen: dict[str, Any] = {}

    def fake_popen(cmd, **kwargs):
        seen.update(kwargs)
        seen["stdout_name"] = getattr(kwargs["stdout"], "name", None)

    su.maybe_spawn_auto_update(cfg, environ=CLEAN, status=AVAILABLE, install=UV_GIT, popen=fake_popen)
    assert seen["start_new_session"] is True
    assert seen["stdin"] == subprocess.DEVNULL
    assert seen["stdout_name"] == str(su.get_log_path(cfg))


def test_auto_update_skips_while_locked_and_recovers_from_stale_lock(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    now = time.time()
    assert su.acquire_lock(cfg, now=now)
    assert su.acquire_lock(cfg, now=now) is False
    assert su.should_auto_update(cfg, now=now, environ=CLEAN, status=AVAILABLE, install=UV_GIT) == (False, "locked")

    # Older than LOCK_STALE_SECONDS: stale, can be taken over.
    later = now + su.LOCK_STALE_SECONDS + 5
    assert su.lock_is_held(cfg, now=later) is False
    assert su.acquire_lock(cfg, now=later) is True
    su.release_lock(cfg)

    # Dead pid: stale too.
    su.get_lock_path(cfg).write_text(json.dumps({"pid": 999_999_99, "startedAt": now}), encoding="utf-8")
    assert su.lock_is_held(cfg, now=now) is False


def test_cli_auto_flag_is_silent_and_never_spawns_under_pytest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_popen = subprocess.Popen

    def guard(cmd, *a, **k):
        if "self-update" in list(cmd):
            pytest.fail("spawned")
        return real_popen(cmd, *a, **k)

    monkeypatch.setattr(su.subprocess, "Popen", guard)
    cfg = _cfg(tmp_path)
    _cache_latest(cfg, NEWER)
    out = NonTTYBuffer()
    assert run_cli(["self-update", "--auto"], cwd=tmp_path, env=_env(tmp_path), stdout_stream=out) == EXIT_OK
    assert out.getvalue() == ""


# ---------------------------------------------------------------------------
# Status bar notice
# ---------------------------------------------------------------------------


def test_updated_notice_shows_once_after_success(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert su.updated_notice(cfg) is None
    su.record_result(cfg, {"ok": True, "updated": True, "updatedTo": NEWER})
    # Still running the old code (same session): nothing yet.
    assert su.updated_notice(cfg, installed=__version__) is None
    now = time.time()
    assert su.updated_notice(cfg, now=now, installed=NEWER) == f"updated → v{NEWER}"
    assert su.updated_notice(cfg, now=now + 60, installed=NEWER) == f"updated → v{NEWER}"
    assert su.updated_notice(cfg, now=now + su.UPDATED_NOTICE_SECONDS + 1, installed=NEWER) is None


def test_status_bar_renders_updated_notice(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    su.write_state(cfg, {"updatedTo": __version__, "updatedFrom": OLDER})
    out = NonTTYBuffer()
    assert run_cli(["status-bar", "--json"], cwd=tmp_path, env=_env(tmp_path), stdout_stream=out) == EXIT_OK
    payload = json.loads(out.getvalue())
    assert payload["updatedNotice"] == f"updated → v{__version__}"
    assert f"updated → v{__version__}" in payload["statusBar"]


# ---------------------------------------------------------------------------
# Hook wiring
# ---------------------------------------------------------------------------


def test_session_start_hooks_start_auto_update_quietly() -> None:
    root = Path(__file__).resolve().parents[1]
    for rel in ("hooks/hooks.json", "src/bridge_plugin/assets/hooks.json"):
        hooks = json.loads((root / rel).read_text(encoding="utf-8"))["hooks"]["SessionStart"][0]["hooks"]
        cmds = [h["command"] for h in hooks]
        auto = [c for c in cmds if "self-update --auto" in c]
        assert len(auto) == 1, rel
        assert ">/dev/null 2>&1 || true" in auto[0]

"""`brg self-update`: apply plugin updates, by hand or automatically in the background.

How it works:

* ``detect_install_method`` reads this package's own install metadata (PEP 610
  ``direct_url.json``, the ``INSTALLER`` file, uv's ``uv-receipt.toml`` / pipx's
  ``pipx_metadata.json`` next to the interpreter) and returns one of
  ``uv-git``, ``uv-index``, ``pipx-git``, ``pipx-index``, ``editable`` or ``unknown``.
* ``plan_update`` turns that into the commands to run. A uv tool installed from git is
  reinstalled pinned to the newest ``vX.Y.Z`` tag, or to ``main`` when no tag is newer than
  the installed version but an update is known to exist. Editable / dev checkouts and
  installs we do not recognise are never touched: the plan says what to do instead.
* ``run_self_update`` executes a plan (``brg self-update --yes``), then refreshes the Claude
  Code plugin when the ``claude`` CLI is installed (best-effort).
* ``maybe_spawn_auto_update`` is the automatic path. The SessionStart hook runs
  ``brg self-update --auto``; when the cached 6h version check says an update is available it
  spawns ``brg self-update --yes --background`` detached (lock file, at most once per 6h,
  output appended to ``~/.cache/bridge/self-update.log``) and returns at once. The new
  version applies from the next session.

Opt out with ``BRIDGE_NO_AUTO_UPDATE=1`` or ``brg setup --no-auto-update`` (credentials.json
``"autoUpdate": false``). ``BRIDGE_NO_UPDATE_CHECK=1`` and ``BRIDGE_OFFLINE=1`` also disable
it, and it never runs under pytest.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .. import __version__
from ..config import BridgeConfig, get_credentials_path, load_user_credentials
from ..runtime import EXIT_ERROR, EXIT_OK, emit_output, is_json_mode
from .version import compare_versions, get_cached_update_status

DIST_NAME = "bridge-plugin"
REPO_GIT_URL = "https://github.com/XRAY-INC/bridge-plugin.git"
REPO_TAGS_API_URL = "https://api.github.com/repos/XRAY-INC/bridge-plugin/tags?per_page=100"
CLAUDE_MARKETPLACE = "bridge-plugin"
CLAUDE_PLUGIN_ID = "bridge@bridge-plugin"

AUTO_UPDATE_INTERVAL_SECONDS = 6 * 3600
LOCK_STALE_SECONDS = 30 * 60
UPDATED_NOTICE_SECONDS = 10 * 60
LOG_MAX_BYTES = 256 * 1024
INSTALL_TIMEOUT_SECONDS = 300
PLUGIN_TIMEOUT_SECONDS = 120

_TRUTHY = ("1", "true", "yes", "on")

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


# ---------------------------------------------------------------------------
# Paths and state
# ---------------------------------------------------------------------------


def get_state_path(config: BridgeConfig) -> Path:
    return config.cache_dir / "self-update.json"


def get_lock_path(config: BridgeConfig) -> Path:
    return config.cache_dir / "self-update.lock"


def get_log_path(config: BridgeConfig) -> Path:
    return config.cache_dir / "self-update.log"


def read_state(config: BridgeConfig) -> dict[str, Any]:
    path = get_state_path(config)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def write_state(config: BridgeConfig, state: Mapping[str, Any]) -> None:
    path = get_state_path(config)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(dict(state), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _update_state(config: BridgeConfig, **changes: Any) -> dict[str, Any]:
    state = read_state(config)
    state.update(changes)
    write_state(config, state)
    return state


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False
    return True


def lock_is_held(config: BridgeConfig, *, now: float | None = None) -> bool:
    """True while another self-update holds the lock (a dead or 30-minute-old lock is stale)."""
    path = get_lock_path(config)
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except Exception:
        info = {}
    now_ts = time.time() if now is None else now
    started = info.get("startedAt") if isinstance(info, dict) else None
    pid = info.get("pid") if isinstance(info, dict) else None
    if isinstance(started, (int, float)) and now_ts - float(started) > LOCK_STALE_SECONDS:
        return False
    if isinstance(pid, int) and not _pid_alive(pid):
        return False
    return True


def acquire_lock(config: BridgeConfig, *, now: float | None = None) -> bool:
    """Take the self-update lock (O_EXCL). A stale lock is replaced. Returns False if held."""
    path = get_lock_path(config)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    if path.exists() and not lock_is_held(config, now=now):
        try:
            path.unlink()
        except OSError:
            pass
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"pid": os.getpid(), "startedAt": time.time() if now is None else now}))
    return True


def release_lock(config: BridgeConfig) -> None:
    try:
        get_lock_path(config).unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Opt-outs
# ---------------------------------------------------------------------------


def _env_true(env: Mapping[str, str], key: str) -> bool:
    return str(env.get(key) or "").strip().lower() in _TRUTHY


def auto_update_config_enabled(config: BridgeConfig) -> bool:
    """credentials.json ``autoUpdate`` (default on); ``brg setup --no-auto-update`` sets it false."""
    creds = load_user_credentials(env=config.env)
    value = creds.get("autoUpdate")
    return value is not False


def save_auto_update_setting(config: BridgeConfig, enabled: bool) -> Path:
    path = get_credentials_path(env=config.env)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_user_credentials(env=config.env)
    existing["autoUpdate"] = bool(enabled)
    path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def auto_update_blocker(config: BridgeConfig, *, environ: Mapping[str, str] | None = None) -> str | None:
    """Why automatic updates must not run here, or None when they may.

    ``environ`` is the real process environment (default ``os.environ``); it is consulted for the
    pytest guard so a test that forgets to pass a clean env can never spawn a real update.
    """
    proc_env = os.environ if environ is None else environ
    if proc_env.get("PYTEST_CURRENT_TEST") or config.env.get("PYTEST_CURRENT_TEST"):
        return "pytest"
    if _env_true(config.env, "BRIDGE_NO_AUTO_UPDATE"):
        return "BRIDGE_NO_AUTO_UPDATE"
    if _env_true(config.env, "BRIDGE_NO_UPDATE_CHECK"):
        return "BRIDGE_NO_UPDATE_CHECK"
    if _env_true(config.env, "BRIDGE_OFFLINE"):
        return "BRIDGE_OFFLINE"
    if config.disabled:
        return "bridge-disabled"
    if not auto_update_config_enabled(config):
        return "autoUpdate=false"
    return None


# ---------------------------------------------------------------------------
# Install-method detection
# ---------------------------------------------------------------------------


def _read_dist_files() -> dict[str, Any]:
    """Read this package's install metadata (direct_url.json, INSTALLER) from importlib.metadata."""
    out: dict[str, Any] = {"directUrl": None, "installer": None, "version": None}
    try:
        from importlib import metadata

        dist = metadata.distribution(DIST_NAME)
        out["version"] = dist.version
        raw = dist.read_text("direct_url.json")
        if raw:
            try:
                out["directUrl"] = json.loads(raw)
            except Exception:
                out["directUrl"] = None
        installer = dist.read_text("INSTALLER")
        out["installer"] = installer.strip().lower() if installer else None
    except Exception:
        pass
    return out


def detect_install_method(
    *,
    dist_info: Mapping[str, Any] | None = None,
    prefix: str | Path | None = None,
    package_file: str | Path | None = None,
) -> dict[str, Any]:
    """Classify how this copy of bridge-plugin was installed.

    Returns ``{"method", "source", "installer", "tool", "requestedRevision", "url", "prefix"}``
    where method is one of uv-git, uv-index, pipx-git, pipx-index, editable, unknown.
    """
    info = dict(dist_info) if dist_info is not None else _read_dist_files()
    prefix_path = Path(prefix if prefix is not None else sys.prefix)
    pkg_path = Path(package_file if package_file is not None else __file__).resolve()
    direct = info.get("directUrl") if isinstance(info.get("directUrl"), dict) else None
    installer = str(info.get("installer") or "").strip().lower() or None

    url = str(direct.get("url") or "") if direct else ""
    vcs = direct.get("vcs_info") if direct and isinstance(direct.get("vcs_info"), dict) else None
    dir_info = direct.get("dir_info") if direct and isinstance(direct.get("dir_info"), dict) else None
    editable = bool(dir_info and dir_info.get("editable"))

    if vcs:
        source = "git"
    elif url.startswith("file:"):
        source = "local"
    elif direct is None:
        source = "index"
    else:
        source = "url"

    tool: str | None = None
    prefix_parts = {p.lower() for p in prefix_path.parts}
    if (prefix_path / "uv-receipt.toml").is_file():
        tool = "uv"
    elif (prefix_path / "pipx_metadata.json").is_file() or "pipx" in prefix_parts:
        tool = "pipx"

    # A checkout running from its own tree (no install, or `pip install -e .`) is a dev copy.
    in_source_tree = any(
        (parent / "pyproject.toml").is_file() and (parent / ".git").exists() for parent in pkg_path.parents[:4]
    ) and "site-packages" not in pkg_path.parts
    if editable or source == "local" or (in_source_tree and tool is None):
        method = "editable"
    elif tool == "uv" and source == "git":
        method = "uv-git"
    elif tool == "uv" and source == "index":
        method = "uv-index"
    elif tool == "pipx" and source == "git":
        method = "pipx-git"
    elif tool == "pipx" and source == "index":
        method = "pipx-index"
    else:
        method = "unknown"

    return {
        "method": method,
        "source": source,
        "installer": installer,
        "tool": tool,
        "editable": editable,
        "url": url or None,
        "requestedRevision": (vcs or {}).get("requested_revision") if vcs else None,
        "commitId": (vcs or {}).get("commit_id") if vcs else None,
        "prefix": str(prefix_path),
        "packagePath": str(pkg_path),
    }


# ---------------------------------------------------------------------------
# Remote tags
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def parse_version_tags(names: Sequence[str]) -> list[str]:
    """Keep the ``vX.Y.Z`` tags and return their versions, newest first."""
    found: set[str] = set()
    for raw in names:
        name = str(raw).strip()
        if name.startswith("refs/tags/"):
            name = name[len("refs/tags/"):]
        name = name.removesuffix("^{}")
        m = _TAG_RE.match(name)
        if m:
            found.add(".".join(m.groups()))
    return sorted(found, key=lambda v: tuple(int(x) for x in v.split(".")), reverse=True)


def list_remote_versions(
    *,
    runner: Runner | None = None,
    http_get: Callable[[str], Any] | None = None,
    git_bin: str | None = None,
) -> list[str] | None:
    """Return released versions (newest first) from the repo's ``vX.Y.Z`` tags, or None if unknown."""
    git = git_bin or shutil.which("git")
    if git:
        cmd = [git, "ls-remote", "--tags", "--refs", REPO_GIT_URL, "v*"]
        try:
            proc = runner(cmd) if runner else subprocess.run(
                cmd, capture_output=True, text=True, errors="replace", timeout=20, check=False,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
            if proc.returncode == 0:
                refs = [ln.split("\t", 1)[1] for ln in proc.stdout.splitlines() if "\t" in ln]
                return parse_version_tags(refs)
        except Exception:
            pass
    try:
        if http_get is not None:
            data = http_get(REPO_TAGS_API_URL)
        else:
            req = urllib.request.Request(
                REPO_TAGS_API_URL,
                headers={"Accept": "application/vnd.github+json", "User-Agent": f"bridge-plugin/{__version__}"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, list):
            return parse_version_tags([str(t.get("name") or "") for t in data if isinstance(t, dict)])
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def _find_binary(name: str, env: Mapping[str, str]) -> str | None:
    found = shutil.which(name, path=env.get("PATH") or os.environ.get("PATH"))
    if found:
        return found
    home = Path(env.get("HOME") or Path.home())
    extra = {
        "uv": [home / ".local" / "bin" / "uv", home / ".cargo" / "bin" / "uv"],
        "pipx": [home / ".local" / "bin" / "pipx"],
        "claude": [home / ".claude" / "local" / "claude", home / ".local" / "bin" / "claude"],
    }.get(name, [])
    for cand in extra:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def plan_update(
    install: Mapping[str, Any],
    *,
    installed_version: str,
    remote_versions: Sequence[str] | None,
    update_known: bool,
    uv_bin: str | None = "uv",
    pipx_bin: str | None = "pipx",
) -> dict[str, Any]:
    """Decide what to run. Pure: no I/O.

    ``update_known`` is True when the cached check (GitHub manifest / server) already says a newer
    version exists; it lets a git install fall back to ``main`` when no tag is newer yet.
    """
    method = str(install.get("method") or "unknown")
    newer_tags = [v for v in (remote_versions or []) if compare_versions(v, installed_version) > 0]
    plan: dict[str, Any] = {
        "method": method,
        "installedVersion": installed_version,
        "latestTag": (remote_versions or [None])[0] if remote_versions else None,
        "targetVersion": None,
        "ref": None,
        "action": "noop",
        "commands": [],
        "message": "",
    }

    if method == "editable":
        plan["action"] = "manual"
        plan["message"] = (
            "This is an editable / development checkout; self-update leaves it alone. "
            "Update it with `git pull` in the checkout (and `uv sync` or `pip install -e .` if dependencies changed)."
        )
        return plan
    if method == "unknown":
        plan["action"] = "manual"
        plan["message"] = (
            "Could not tell how bridge-plugin was installed (not a uv tool or pipx app). "
            f"Reinstall with: uv tool install --force \"{DIST_NAME} @ git+{REPO_GIT_URL}\""
        )
        return plan

    if method in ("uv-git", "pipx-git"):
        if newer_tags:
            ref = f"v{newer_tags[0]}"
            plan["targetVersion"] = newer_tags[0]
        elif update_known or remote_versions is None:
            ref = "main"
        else:
            plan["message"] = f"bridge-plugin {installed_version} is up to date."
            return plan
        spec = f"{DIST_NAME} @ git+{REPO_GIT_URL}@{ref}"
        plan["ref"] = ref
        if method == "uv-git":
            if not uv_bin:
                return _missing_tool(plan, "uv")
            plan["commands"] = [[uv_bin, "tool", "install", "--force", spec]]
        else:
            if not pipx_bin:
                return _missing_tool(plan, "pipx")
            plan["commands"] = [[pipx_bin, "install", "--force", spec]]
        plan["action"] = "install"
        plan["message"] = f"Reinstall bridge-plugin from {ref}."
        return plan

    # Installed from a package index: let the installer pick the newest release.
    if not update_known and not newer_tags:
        plan["message"] = f"bridge-plugin {installed_version} is up to date."
        return plan
    if newer_tags:
        plan["targetVersion"] = newer_tags[0]
    if method == "uv-index":
        if not uv_bin:
            return _missing_tool(plan, "uv")
        plan["commands"] = [[uv_bin, "tool", "upgrade", DIST_NAME]]
    else:
        if not pipx_bin:
            return _missing_tool(plan, "pipx")
        plan["commands"] = [[pipx_bin, "upgrade", DIST_NAME]]
    plan["action"] = "install"
    plan["message"] = "Upgrade bridge-plugin from the package index."
    return plan


def _missing_tool(plan: dict[str, Any], tool: str) -> dict[str, Any]:
    plan["action"] = "manual"
    plan["message"] = f"bridge-plugin was installed with {tool}, but `{tool}` is not on PATH."
    return plan


def plugin_refresh_commands(claude_bin: str | None) -> list[list[str]]:
    if not claude_bin:
        return []
    return [
        [claude_bin, "plugin", "marketplace", "update", CLAUDE_MARKETPLACE],
        [claude_bin, "plugin", "update", CLAUDE_PLUGIN_ID],
    ]


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _default_runner(timeout: float) -> Runner:
    def run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )

    return run


def _probe_installed_version(runner: Runner) -> str | None:
    """Ask the (possibly replaced) interpreter which version is installed now."""
    try:
        proc = runner([sys.executable, "-c", f"import importlib.metadata as m; print(m.version('{DIST_NAME}'))"])
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().splitlines()[-1].strip()
    except Exception:
        pass
    return None


def run_self_update(
    config: BridgeConfig,
    *,
    check_only: bool = False,
    runner: Runner | None = None,
    install: Mapping[str, Any] | None = None,
    remote_versions: Sequence[str] | None | bool = False,
    claude_bin: str | None | bool = False,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Plan and (unless ``check_only``) apply an update. Returns a JSON-able result.

    ``remote_versions=False`` / ``claude_bin=False`` mean "look them up"; tests pass values.
    """
    say = log or (lambda _msg: None)
    install_info = dict(install) if install is not None else detect_install_method()
    cached = get_cached_update_status(config)
    versions = (
        list_remote_versions(runner=runner)
        if remote_versions is False
        else (list(remote_versions) if remote_versions is not None else None)
    )
    plan = plan_update(
        install_info,
        installed_version=__version__,
        remote_versions=versions,
        update_known=bool(cached.get("updateAvailable")),
        uv_bin=_find_binary("uv", config.env),
        pipx_bin=_find_binary("pipx", config.env),
    )
    claude = _find_binary("claude", config.env) if claude_bin is False else (claude_bin or None)
    result: dict[str, Any] = {
        "ok": True,
        "checkOnly": check_only,
        "install": install_info,
        "plan": plan,
        "updated": False,
        "updatedTo": None,
        "pluginRefresh": [],
        "claudeCli": claude,
    }
    if check_only or plan["action"] != "install":
        result["ok"] = plan["action"] != "manual" or check_only
        return result

    install_runner = runner or _default_runner(INSTALL_TIMEOUT_SECONDS)
    for cmd in plan["commands"]:
        say(f"$ {' '.join(cmd)}")
        try:
            proc = install_runner(cmd)
        except Exception as exc:  # timeout, missing binary
            result.update(ok=False, error="INSTALL_FAILED", message=str(exc))
            say(f"failed: {exc}")
            return result
        if proc.stdout:
            say(proc.stdout.rstrip())
        if proc.stderr:
            say(proc.stderr.rstrip())
        if proc.returncode != 0:
            result.update(
                ok=False,
                error="INSTALL_FAILED",
                message=f"`{' '.join(cmd)}` exited {proc.returncode}.",
            )
            return result

    new_version = _probe_installed_version(install_runner) or plan.get("targetVersion")
    result["updated"] = True
    result["updatedTo"] = new_version

    plugin_runner = runner or _default_runner(PLUGIN_TIMEOUT_SECONDS)
    for cmd in plugin_refresh_commands(claude):
        say(f"$ {' '.join(cmd)}")
        entry: dict[str, Any] = {"command": cmd}
        try:
            proc = plugin_runner(cmd)
            entry["exitCode"] = proc.returncode
            if proc.returncode != 0:
                say((proc.stderr or proc.stdout or "").rstrip())
        except Exception as exc:
            entry["exitCode"] = None
            entry["error"] = str(exc)
        result["pluginRefresh"].append(entry)
    return result


# ---------------------------------------------------------------------------
# Automatic mode
# ---------------------------------------------------------------------------


def should_auto_update(
    config: BridgeConfig,
    *,
    now: float | None = None,
    environ: Mapping[str, str] | None = None,
    status: Mapping[str, Any] | None = None,
    install: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Decide whether the SessionStart hook should spawn a background update. No I/O beyond cache reads."""
    blocker = auto_update_blocker(config, environ=environ)
    if blocker:
        return False, f"opted-out:{blocker}"
    eff = dict(status) if status is not None else get_cached_update_status(config)
    if not eff.get("updateAvailable"):
        return False, "up-to-date"
    method = str((install or detect_install_method()).get("method"))
    if method in ("editable", "unknown"):
        return False, f"install-method:{method}"
    now_ts = time.time() if now is None else now
    last = read_state(config).get("lastAttemptAt")
    if isinstance(last, (int, float)) and now_ts - float(last) < AUTO_UPDATE_INTERVAL_SECONDS:
        return False, "backoff"
    if lock_is_held(config, now=now_ts):
        return False, "locked"
    return True, "update-available"


def _open_log(config: BridgeConfig) -> Any:
    path = get_log_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.is_file() and path.stat().st_size > LOG_MAX_BYTES:
            tail = path.read_bytes()[-LOG_MAX_BYTES // 2:]
            path.write_bytes(tail)
    except OSError:
        pass
    return open(path, "a", encoding="utf-8")  # noqa: SIM115 - handed to the child process


def maybe_spawn_auto_update(
    config: BridgeConfig,
    *,
    now: float | None = None,
    environ: Mapping[str, str] | None = None,
    status: Mapping[str, Any] | None = None,
    install: Mapping[str, Any] | None = None,
    popen: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """SessionStart entry point: spawn ``brg self-update --yes --background`` detached when due."""
    run, reason = should_auto_update(config, now=now, environ=environ, status=status, install=install)
    if not run:
        return {"spawned": False, "reason": reason}
    now_ts = time.time() if now is None else now
    _update_state(config, lastAttemptAt=now_ts)
    spawn = popen or subprocess.Popen
    try:
        log_fh = _open_log(config)
    except OSError:
        log_fh = subprocess.DEVNULL
    try:
        spawn(
            [sys.executable, "-m", "bridge_plugin.cli", "self-update", "--yes", "--background"],
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
            env=dict(config.env),
        )
        return {"spawned": True, "reason": reason}
    except Exception as exc:
        return {"spawned": False, "reason": f"spawn-failed:{exc}"}
    finally:
        if hasattr(log_fh, "close"):
            log_fh.close()


def record_result(config: BridgeConfig, result: Mapping[str, Any], *, now: float | None = None) -> None:
    now_ts = time.time() if now is None else now
    changes: dict[str, Any] = {"lastRunAt": now_ts, "lastResult": "ok" if result.get("ok") else "failed"}
    if result.get("updated"):
        changes.update(
            updatedTo=result.get("updatedTo"),
            updatedFrom=__version__,
            updatedAt=now_ts,
            announcedAt=None,
        )
    elif not result.get("ok"):
        changes["lastError"] = str(result.get("message") or result.get("error") or "failed")
    _update_state(config, **changes)


def updated_notice(config: BridgeConfig, *, now: float | None = None, installed: str = __version__) -> str | None:
    """``updated → vX.Y.Z`` for the status bar, shown for a few minutes after the first render.

    Only once the running code is the new version (i.e. the next session) and only for the
    update recorded last; after ``UPDATED_NOTICE_SECONDS`` it is gone for good.
    """
    state = read_state(config)
    target = state.get("updatedTo")
    if not isinstance(target, str) or not target.strip():
        return None
    if compare_versions(installed, target) < 0:
        return None
    now_ts = time.time() if now is None else now
    announced = state.get("announcedAt")
    if isinstance(announced, (int, float)):
        if now_ts - float(announced) > UPDATED_NOTICE_SECONDS:
            return None
    else:
        _update_state(config, announcedAt=now_ts)
    return f"updated → v{target.lstrip('v')}"


# ---------------------------------------------------------------------------
# CLI handler
# ---------------------------------------------------------------------------


def _human_lines(result: Mapping[str, Any]) -> list[str]:
    plan = result.get("plan") or {}
    install = result.get("install") or {}
    lines = [
        f"bridge-plugin {plan.get('installedVersion')} (install: {install.get('method')})",
    ]
    if plan.get("latestTag"):
        lines.append(f"Latest release tag: v{plan['latestTag']}")
    if plan.get("message"):
        lines.append(str(plan["message"]))
    for cmd in plan.get("commands") or []:
        lines.append(f"  {'would run' if result.get('checkOnly') else 'ran'}: {' '.join(cmd)}")
    if result.get("checkOnly") and plan.get("action") == "install":
        lines.append("Run `brg self-update --yes` to apply.")
    if result.get("updated"):
        lines.append(f"Updated to v{result.get('updatedTo') or '?'}; the new version applies from the next session.")
        for entry in result.get("pluginRefresh") or []:
            status = "ok" if entry.get("exitCode") == 0 else f"failed ({entry.get('exitCode')})"
            lines.append(f"  claude: {' '.join(entry['command'][1:])} -> {status}")
    if result.get("error"):
        lines.append(f"Error: {result['error']}: {result.get('message') or ''}".rstrip())
    return lines


def handle_self_update(
    args: Any,
    config: BridgeConfig,
    *,
    force_json: bool = False,
    stdin_stream: Any = None,
    stdout_stream: Any = None,
) -> int:
    """`brg self-update [--check] [--yes] [--json]` (plus the hook-only --auto / --background)."""
    if getattr(args, "auto", False):
        # SessionStart hook: decide and maybe spawn; silent and instant either way.
        outcome = maybe_spawn_auto_update(config)
        if force_json:
            emit_output({"ok": True, **outcome}, "", force_json=True, stdout_stream=stdout_stream)
        return EXIT_OK

    background = bool(getattr(args, "background", False))
    check_only = bool(getattr(args, "check", False))
    assume_yes = bool(getattr(args, "yes", False)) or background

    if _env_true(config.env, "BRIDGE_OFFLINE") and not check_only:
        emit_output(
            {"ok": False, "error": "OFFLINE", "message": "BRIDGE_OFFLINE=1 is set; not updating."},
            "Error: OFFLINE: BRIDGE_OFFLINE=1 is set; not updating.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    stream = stdout_stream if stdout_stream is not None else sys.stdout
    json_mode = is_json_mode(force_json=force_json, stdout_stream=stream)

    if not check_only and not assume_yes:
        preview = run_self_update(config, check_only=True)
        if preview["plan"]["action"] != "install":
            emit_output(preview, _human_lines(preview), force_json=force_json, stdout_stream=stdout_stream)
            return EXIT_OK if preview["ok"] else EXIT_ERROR
        in_stream = stdin_stream if stdin_stream is not None else sys.stdin
        interactive = not json_mode and hasattr(in_stream, "isatty") and in_stream.isatty()
        if not interactive:
            preview = {**preview, "ok": False, "error": "CONFIRMATION_REQUIRED",
                       "message": "Re-run with --yes to apply the update."}
            emit_output(preview, _human_lines(preview), force_json=force_json, stdout_stream=stdout_stream)
            return EXIT_ERROR
        for line in _human_lines(preview):
            stream.write(line + "\n")
        stream.write("Apply this update? [y/N] ")
        stream.flush()
        answer = str(in_stream.readline() or "").strip().lower()
        if answer not in ("y", "yes"):
            stream.write("Cancelled.\n")
            return EXIT_ERROR

    if check_only:
        result = run_self_update(config, check_only=True)
        emit_output(result, _human_lines(result), force_json=force_json, stdout_stream=stdout_stream)
        return EXIT_OK

    if not acquire_lock(config):
        msg = "Another bridge self-update is already running."
        emit_output({"ok": False, "error": "SELF_UPDATE_LOCKED", "message": msg}, f"Error: {msg}",
                    force_json=force_json, stdout_stream=stdout_stream)
        return EXIT_ERROR
    try:
        log_lines: list[str] = []

        def log(msg: str) -> None:
            log_lines.append(msg)
            if background:
                stream.write(msg + "\n")
                stream.flush()

        if background:
            stream.write(f"--- {time.strftime('%Y-%m-%dT%H:%M:%S%z')} bridge self-update (auto) from {__version__}\n")
        result = run_self_update(config, log=log)
        record_result(config, result)
        if background:
            stream.write(json.dumps({k: result.get(k) for k in ("ok", "updated", "updatedTo", "error", "message")}) + "\n")
            stream.flush()
            return EXIT_OK if result["ok"] else EXIT_ERROR
        result["log"] = log_lines
        emit_output(result, _human_lines(result), force_json=force_json, stdout_stream=stdout_stream)
        return EXIT_OK if result["ok"] else EXIT_ERROR
    finally:
        release_lock(config)


# ---------------------------------------------------------------------------
# Minimum-version gate (write commands): update synchronously once, then re-exec
# ---------------------------------------------------------------------------

REEXEC_ENV = "BRIDGE_SELF_UPDATE_REEXEC"


def gate_blocker(config: BridgeConfig, *, environ: Mapping[str, str] | None = None) -> str | None:
    """Why the write gate must not update synchronously (opt-outs; pytest unless the test opts in)."""
    proc_env = os.environ if environ is None else environ
    under_pytest = any(e.get("PYTEST_CURRENT_TEST") for e in (os.environ, proc_env, config.env))
    if under_pytest and not _env_true(
        config.env, "BRIDGE_TEST_SELF_UPDATE"
    ):
        return "pytest"
    blocker = auto_update_blocker(config, environ={})
    return None if blocker == "pytest" else blocker


def _reexec_argv(argv: Sequence[str]) -> list[str]:
    launcher = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if launcher and launcher.name in ("brg", "bridge") and launcher.is_file() and os.access(launcher, os.X_OK):
        return [str(launcher), *argv]
    return [sys.executable, "-m", "bridge_plugin.cli", *argv]


def make_upgrade_handler(
    config: BridgeConfig,
    argv: Sequence[str],
    *,
    execve: Callable[..., Any] | None = None,
    update: Callable[..., dict[str, Any]] | None = None,
    stderr: Any = None,
    environ: Mapping[str, str] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Build the BridgeClient upgrade handler the CLI installs for user-facing commands.

    On a refused write it runs ``brg self-update --yes`` once (synchronously, output on stderr)
    and re-execs the same command line. It returns the CLIENT_UPGRADE_REQUIRED payload, with a
    message saying why, when updating is opted out, fails, or already happened in this command.
    """
    err = stderr if stderr is not None else sys.stderr
    do_exec = execve or os.execve
    do_update = update or run_self_update
    base_env = dict(os.environ if environ is None else environ)

    def say(msg: str) -> None:
        err.write(f"[bridge] {msg}\n")
        err.flush()

    def handler(data: dict[str, Any]) -> dict[str, Any]:
        out = dict(data)
        if _env_true(base_env, REEXEC_ENV) or _env_true(config.env, REEXEC_ENV):
            out["message"] = (
                f"Updated already, but bridge-plugin {__version__} is still below the server minimum"
                f" {data.get('minPluginVersion') or ''}. Run `brg self-update --check` and update by hand."
            ).replace("  ", " ")
            return out
        blocker = gate_blocker(config, environ=environ)
        if blocker:
            out["autoUpdate"] = f"off ({blocker})"
            out["message"] = f"{data['message']} Automatic update is off ({blocker})."
            return out
        if not acquire_lock(config):
            out["message"] = f"{data['message']} Another bridge self-update is running; retry when it finishes."
            return out
        say(f"bridge-plugin {__version__} is below the server minimum; updating before this write...")
        try:
            result = do_update(config, log=say)
            record_result(config, result)
        except Exception as exc:  # never let the gate crash the command
            result = {"ok": False, "updated": False, "message": str(exc)}
        finally:
            release_lock(config)
        if not result.get("ok") or not result.get("updated"):
            reason = result.get("message") or (result.get("plan") or {}).get("message") or "update failed"
            out["selfUpdate"] = {k: result.get(k) for k in ("ok", "updated", "error", "message")}
            out["message"] = f"{data['message']} Automatic update did not complete: {reason}"
            return out
        say(f"Updated to v{result.get('updatedTo') or '?'}; re-running the command.")
        new_argv = _reexec_argv(argv)
        do_exec(new_argv[0], new_argv, {**base_env, REEXEC_ENV: "1"})
        return out  # only reached when execve is mocked

    return handler

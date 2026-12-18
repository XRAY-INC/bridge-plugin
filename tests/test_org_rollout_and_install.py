"""Claude Code plugin from the GitHub marketplace: the org-rollout example policy and install.sh."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EXAMPLE = REPO / "docs" / "org-rollout" / "managed-settings.example.json"
MARKETPLACE_REPO = "XRAY-INC/bridge-plugin"


def _marketplace() -> dict:
    return json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))


def test_example_policy_parses_and_names_the_bridge_marketplace_and_plugin() -> None:
    policy = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    mk = _marketplace()
    mk_name = mk["name"]
    plugin_names = {p["name"] for p in mk["plugins"]}

    assert set(policy) == {"extraKnownMarketplaces", "enabledPlugins"}
    entry = policy["extraKnownMarketplaces"][mk_name]
    assert entry["source"] == {"source": "github", "repo": MARKETPLACE_REPO}
    assert entry["autoUpdate"] is True

    assert policy["enabledPlugins"] == {f"bridge@{mk_name}": True}
    assert "bridge" in plugin_names
    assert mk_name == "bridge-plugin"


def test_readme_snippet_matches_the_example_policy() -> None:
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    section = readme.split("#### Org rollout", 1)[1]
    snippet = re.search(r"```json\n(.*?)\n```", section, re.S)
    assert snippet is not None
    assert json.loads(snippet.group(1)) == json.loads(EXAMPLE.read_text(encoding="utf-8"))
    assert "claude plugin marketplace remove bridge-plugin" in readme
    assert f"claude plugin marketplace add {MARKETPLACE_REPO}" in readme


# ---------------------------------------------------------------------------
# install.sh with a stubbed `claude` CLI
# ---------------------------------------------------------------------------


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _run_install(tmp_path: Path, marketplaces: list[dict] | None, *, path_extra: str = "/usr/bin:/bin") -> tuple[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    list_json = tmp_path / "marketplaces.json"
    list_json.write_text(json.dumps(marketplaces or [], indent=2), encoding="utf-8")

    _stub(bin_dir / "uv", f'printf "uv %s\\n" "$*" >> "{log}"\n'
          f'if [ "$1" = "tool" ] && [ "$2" = "dir" ]; then printf "%s\\n" "{bin_dir}"; fi\n')
    _stub(bin_dir / "brg", f'printf "brg %s\\n" "$*" >> "{log}"\n')
    _stub(
        bin_dir / "claude",
        f'printf "claude %s\\n" "$*" >> "{log}"\n'
        f'if [ "$1 $2 $3" = "plugin marketplace list" ]; then cat "{list_json}"; fi\n'
        # `plugin enable` exits 1 when already enabled; the installer must tolerate that.
        'if [ "$1 $2" = "plugin enable" ]; then exit 1; fi\n',
    )

    res = subprocess.run(
        ["/bin/sh"],
        input=(REPO / "install.sh").read_bytes(),
        cwd=str(work),
        env={"HOME": str(tmp_path), "PATH": f"{bin_dir}:{path_extra}"},
        capture_output=True,
    )
    out = res.stdout.decode("utf-8", "replace")
    assert res.returncode == 0, res.stderr.decode("utf-8", "replace")
    assert "=== Bridge Machine Setup Complete ===" in out
    calls = [line for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("claude ")]
    return out, "\n".join(calls)


def _assert_installs_before_setup(tmp_path: Path) -> None:
    lines = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
    install = lines.index("claude plugin install bridge@bridge-plugin --scope user")
    setup = lines.index("brg setup all --global")
    assert install < setup


def test_install_adds_github_marketplace_when_none_is_registered(tmp_path: Path) -> None:
    out, calls = _run_install(tmp_path, [])
    assert f"claude plugin marketplace add {MARKETPLACE_REPO}" in calls
    assert "marketplace remove" not in calls
    assert "claude plugin install bridge@bridge-plugin --scope user" in calls
    assert "auto-update" in out
    _assert_installs_before_setup(tmp_path)


def test_install_migrates_a_directory_marketplace_to_github(tmp_path: Path) -> None:
    local = [{"name": "bridge-plugin", "source": "directory", "path": "/src/bridge-plugin", "installLocation": "/src/bridge-plugin"}]
    out, calls = _run_install(tmp_path, local)
    order = calls.splitlines()
    remove = order.index("claude plugin marketplace remove bridge-plugin")
    add = order.index(f"claude plugin marketplace add {MARKETPLACE_REPO}")
    install = order.index("claude plugin install bridge@bridge-plugin --scope user")
    assert remove < add < install
    assert "registered from a local directory: /src/bridge-plugin" in out


def test_install_migration_works_without_python3(tmp_path: Path) -> None:
    # Only the tools install.sh needs besides python3, so the awk fallback parses the list.
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("awk", "cat", "sh"):
        for d in ("/usr/bin", "/bin"):
            if (Path(d) / name).exists():
                (tools / name).symlink_to(Path(d) / name)
                break
    local = [{"name": "bridge-plugin", "source": "directory", "path": "/src/bridge-plugin", "installLocation": "/src/bridge-plugin"}]
    _out, calls = _run_install(tmp_path, local, path_extra=str(tools))
    assert "claude plugin marketplace remove bridge-plugin" in calls
    assert f"claude plugin marketplace add {MARKETPLACE_REPO}" in calls


def test_install_is_idempotent_when_github_marketplace_exists(tmp_path: Path) -> None:
    gh = [{"name": "bridge-plugin", "source": "github", "repo": MARKETPLACE_REPO, "installLocation": "/x"}]
    out, calls = _run_install(tmp_path, gh)
    assert "marketplace add" not in calls
    assert "marketplace remove" not in calls
    assert "claude plugin install bridge@bridge-plugin --scope user" in calls
    assert "already registered from GitHub" in out


def test_install_skips_plugin_when_opted_out(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    _stub(bin_dir / "uv", f'if [ "$1" = "tool" ] && [ "$2" = "dir" ]; then printf "%s\\n" "{bin_dir}"; fi\n')
    _stub(bin_dir / "brg", "")
    _stub(bin_dir / "claude", f'printf "claude %s\\n" "$*" >> "{log}"\n')
    res = subprocess.run(
        ["/bin/sh"],
        input=(REPO / "install.sh").read_bytes(),
        cwd=str(tmp_path),
        env={"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "BRIDGE_SKIP_CLAUDE_PLUGIN": "1"},
        capture_output=True,
    )
    assert res.returncode == 0, res.stderr.decode("utf-8", "replace")
    assert not log.exists()

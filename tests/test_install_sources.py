"""install.sh picks the package index or the git URL, and falls back to git."""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GIT_SPEC = "git+https://github.com/XRAY-INC/bridge-plugin.git"


def _run_installer(tmp_path: Path, *, env: dict[str, str] | None = None, index_published: bool = False, index_fails: bool = False):
    script = (REPO / "install.sh").read_text(encoding="utf-8")
    if index_published:
        assert "INDEX_PUBLISHED=0" in script
        script = script.replace("INDEX_PUBLISHED=0", "INDEX_PUBLISHED=1", 1)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "invocations.log"
    fail_index = 'if [ "$1" = "tool" ] && [ "$2" = "install" ] && [ "$5" = "bridge-plugin" ]; then exit 1; fi\n' if index_fails else ""
    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        f'#!/bin/sh\nprintf "uv %s\\n" "$*" >> "{log_file}"\n{fail_index}'
        f'if [ "$1" = "tool" ] && [ "$2" = "dir" ]; then printf "%s\\n" "{bin_dir}"; fi\n',
        encoding="utf-8",
    )
    uv_stub.chmod(0o755)
    brg_stub = bin_dir / "brg"
    brg_stub.write_text(f'#!/bin/sh\nprintf "brg %s\\n" "$*" >> "{log_file}"\n', encoding="utf-8")
    brg_stub.chmod(0o755)

    res = subprocess.run(
        ["/bin/sh"],
        input=script.encode("utf-8"),
        cwd=str(tmp_path),
        env={"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", **(env or {})},
        capture_output=True,
    )
    logged = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
    installs = [line for line in logged.splitlines() if line.startswith("uv tool install")]
    return res, installs


def test_default_installs_from_git_until_index_is_published(tmp_path: Path) -> None:
    res, installs = _run_installer(tmp_path)
    assert res.returncode == 0, res.stderr.decode()
    assert installs == [f"uv tool install --force --reinstall {GIT_SPEC}"]


def test_auto_prefers_index_once_published(tmp_path: Path) -> None:
    res, installs = _run_installer(tmp_path, index_published=True)
    assert res.returncode == 0, res.stderr.decode()
    assert installs == ["uv tool install --force --reinstall bridge-plugin"]


def test_auto_falls_back_to_git_when_index_install_fails(tmp_path: Path) -> None:
    res, installs = _run_installer(tmp_path, index_published=True, index_fails=True)
    assert res.returncode == 0, res.stderr.decode()
    assert installs == [
        "uv tool install --force --reinstall bridge-plugin",
        f"uv tool install --force --reinstall {GIT_SPEC}",
    ]


def test_explicit_source_override(tmp_path: Path) -> None:
    res, installs = _run_installer(tmp_path, env={"BRIDGE_INSTALL_SOURCE": "index"})
    assert res.returncode == 0, res.stderr.decode()
    assert installs == ["uv tool install --force --reinstall bridge-plugin"]


def test_index_only_failure_exits_nonzero(tmp_path: Path) -> None:
    res, _installs = _run_installer(tmp_path, env={"BRIDGE_INSTALL_SOURCE": "index"}, index_fails=True)
    assert res.returncode == 1
    assert b"could not install bridge-plugin" in res.stderr


def test_bad_source_is_rejected(tmp_path: Path) -> None:
    res, installs = _run_installer(tmp_path, env={"BRIDGE_INSTALL_SOURCE": "npm"})
    assert res.returncode == 1
    assert installs == []

"""Release versioning: every version field agrees, and scripts/bump_version.py rewrites them all."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "bump_version.py"


def _load_script(repo: Path):
    spec = importlib.util.spec_from_file_location("bump_version_under_test", repo / "scripts" / "bump_version.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_all_version_fields_agree() -> None:
    versions = _load_script(REPO).read_versions()
    distinct = {v for hits in versions.values() for v in hits}
    assert len(distinct) == 1, f"version drift (run scripts/bump_version.py X.Y.Z): {versions}"


def test_check_mode_passes_on_repo() -> None:
    proc = subprocess.run([sys.executable, str(SCRIPT), "--check"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    ("current", "level", "expected"),
    [
        ("0.10.0", "patch", "0.10.1"),
        ("0.10.3", "minor", "0.11.0"),
        ("0.10.3", "major", "1.0.0"),
        ("0.10.3", "2.0.0", "2.0.0"),
    ],
)
def test_next_version(current: str, level: str, expected: str) -> None:
    assert _load_script(REPO).next_version(current, level) == expected


def _copy_repo_subset(dst: Path) -> None:
    mod = _load_script(REPO)
    for rel, _pattern, _n in mod.TARGETS:
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, dst / rel)
    (dst / "scripts").mkdir(exist_ok=True)
    shutil.copy2(SCRIPT, dst / "scripts" / "bump_version.py")


def test_bump_rewrites_every_file_and_check_detects_drift(tmp_path: Path) -> None:
    _copy_repo_subset(tmp_path)
    script = tmp_path / "scripts" / "bump_version.py"

    proc = subprocess.run([sys.executable, str(script), "9.8.7"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "9.8.7"

    versions = _load_script(tmp_path).read_versions()
    assert {v for hits in versions.values() for v in hits} == {"9.8.7"}

    # Drift in one file is caught by --check.
    init = tmp_path / "src" / "bridge_plugin" / "__init__.py"
    init.write_text(init.read_text(encoding="utf-8").replace("9.8.7", "9.8.6"), encoding="utf-8")
    proc = subprocess.run([sys.executable, str(script), "--check"], capture_output=True, text=True)
    assert proc.returncode == 1
    assert "__init__.py: 9.8.6" in proc.stderr

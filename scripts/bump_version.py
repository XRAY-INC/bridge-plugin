#!/usr/bin/env python3
"""Bump or check the Bridge plugin version everywhere it is written down.

`pyproject.toml` ([project].version) is the single source of truth. Every other
file below must carry the same string; this script rewrites them in place and
leaves the rest of each file untouched.

Usage:
    python scripts/bump_version.py patch|minor|major   # bump from pyproject
    python scripts/bump_version.py 1.2.3               # set an explicit version
    python scripts/bump_version.py --check             # exit 1 if any file disagrees
    python scripts/bump_version.py --current           # print the current version

Prints the new version on stdout (so CI can capture it).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_V = r"\d+\.\d+\.\d+"

# (relative path, regex with groups (prefix)(version)(suffix), expected match count)
TARGETS: list[tuple[str, re.Pattern[str], int]] = [
    ("pyproject.toml", re.compile(rf'(?m)^(version = ")({_V})(")'), 1),
    ("src/bridge_plugin/__init__.py", re.compile(rf'(?m)^(__version__ = ")({_V})(")'), 1),
    (".claude-plugin/plugin.json", re.compile(rf'(?m)^(  "version": ")({_V})(")'), 1),
    ("src/bridge_plugin/assets/plugin.json", re.compile(rf'(?m)^(  "version": ")({_V})(")'), 1),
    # metadata.version and the bridge plugin entry's version
    (".claude-plugin/marketplace.json", re.compile(rf'(?m)^(\s+"version": ")({_V})(")'), 2),
    (".agents/plugins/marketplace.json", re.compile(rf'(?m)^(\s+"version": ")({_V})(")'), 2),
    # the editable bridge-plugin package entry in the lockfile
    ("uv.lock", re.compile(rf'(?m)^(name = "bridge-plugin"\nversion = ")({_V})(")'), 1),
]


def read_versions() -> dict[str, list[str]]:
    """Return every version string found, keyed by file."""
    found: dict[str, list[str]] = {}
    for rel, pattern, expected in TARGETS:
        text = (REPO / rel).read_text(encoding="utf-8")
        hits = [m.group(2) for m in pattern.finditer(text)]
        if len(hits) != expected:
            raise SystemExit(f"{rel}: expected {expected} version field(s), found {len(hits)}")
        found[rel] = hits
    return found


def current_version() -> str:
    return read_versions()["pyproject.toml"][0]


def next_version(current: str, level: str) -> str:
    m = SEMVER.match(current)
    if not m:
        raise SystemExit(f"current version {current!r} is not X.Y.Z")
    major, minor, patch = (int(p) for p in m.groups())
    if level == "major":
        return f"{major + 1}.0.0"
    if level == "minor":
        return f"{major}.{minor + 1}.0"
    if level == "patch":
        return f"{major}.{minor}.{patch + 1}"
    if SEMVER.match(level):
        return level
    raise SystemExit(f"unknown bump {level!r}: use major, minor, patch or X.Y.Z")


def write_version(new: str) -> None:
    read_versions()  # fail before writing anything if a file has drifted in shape
    for rel, pattern, _expected in TARGETS:
        path = REPO / rel
        text = path.read_text(encoding="utf-8")
        path.write_text(pattern.sub(lambda m: f"{m.group(1)}{new}{m.group(3)}", text), encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    arg = argv[0]
    if arg == "--current":
        print(current_version())
        return 0
    if arg == "--check":
        versions = read_versions()
        distinct = {v for hits in versions.values() for v in hits}
        if len(distinct) != 1:
            for rel, hits in versions.items():
                print(f"{rel}: {', '.join(hits)}", file=sys.stderr)
            return 1
        print(distinct.pop())
        return 0
    new = next_version(current_version(), arg)
    write_version(new)
    print(new)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

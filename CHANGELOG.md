# Changelog

Per-release notes are generated on each [GitHub Release](https://github.com/XRAY-INC/bridge-plugin/releases); every merge to `main` ships a new patch version (see "Releases" in the README). This file records notable changes only.

## Unreleased

- Publish each release to PyPI as `bridge-plugin` via Trusted Publishing (off until `PUBLISH_TO_PYPI=true`). `install.sh` can install from the index (`BRIDGE_INSTALL_SOURCE`), falling back to the git URL; `uv tool upgrade bridge-plugin` is the update path.

## 0.10.0

- Release versioning: one version source (`pyproject.toml`) synced by `scripts/bump_version.py`, a drift test, and an automatic tag + GitHub Release on every merge to `main`.
- Version bumped past 0.9.1 so existing installs see an update: `main` had moved 25+ commits since `v0.9.0` while every version field still read 0.9.1.

#!/usr/bin/env sh
# Bridge One-Command Machine Installer
# Usage:
#   curl -fsSL https://bridge.xray.tech/install.sh | sh
#   curl -fsSL https://bridge.xray.tech/install.sh | BRIDGE_API_KEY="xrkey_v1..." sh
#   curl -fsSL https://bridge.xray.tech/install.sh | sh -s -- --api-key "xrkey_v1..."
#
# Install source (BRIDGE_INSTALL_SOURCE):
#   auto  (default) the package index (PyPI) once INDEX_PUBLISHED=1 below, else the git URL;
#         if the index install fails, falls back to the git URL
#   index only the package index
#   git   only the git URL
# Update later with: uv tool upgrade bridge-plugin   (or: pipx upgrade bridge-plugin)

set -eu

PACKAGE="bridge-plugin"
GIT_SPEC="git+https://github.com/XRAY-INC/bridge-plugin.git"
# Flip to 1 once XRAY owns the PyPI project and the first release is published there.
# Until then "auto" installs from git, so an unclaimed PyPI name is never installed.
INDEX_PUBLISHED=0
INSTALL_SOURCE="${BRIDGE_INSTALL_SOURCE:-auto}"

API_KEY="${BRIDGE_API_KEY:-}"
INIT_ORG=""
INIT_REPO=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --api-key)
      API_KEY="${2:-}"
      shift 2
      ;;
    --api-key=*)
      API_KEY="${1#*=}"
      shift 1
      ;;
    --org)
      INIT_ORG="${2:-}"
      shift 2
      ;;
    --org=*)
      INIT_ORG="${1#*=}"
      shift 1
      ;;
    --repo)
      INIT_REPO="${2:-}"
      shift 2
      ;;
    --repo=*)
      INIT_REPO="${1#*=}"
      shift 1
      ;;
    *)
      shift 1
      ;;
  esac
done

printf "%s\n" "=== Bridge Machine Installer ==="

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

# 1. Ensure uv or pipx is available (automatically bootstrap uv if neither is installed)
if ! command -v uv >/dev/null 2>&1 && ! command -v pipx >/dev/null 2>&1; then
  printf "%s\n" "-> 'uv' not found on PATH; bootstrapping uv (https://astral.sh/uv)..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

case "$INSTALL_SOURCE" in
  auto)
    if [ "$INDEX_PUBLISHED" = "1" ]; then
      SOURCES="index git"
    else
      SOURCES="git"
    fi
    ;;
  index) SOURCES="index" ;;
  git) SOURCES="git" ;;
  *)
    printf "%s\n" "Error: BRIDGE_INSTALL_SOURCE must be auto, index or git (got '$INSTALL_SOURCE')." >&2
    exit 1
    ;;
esac

# install_from <index|git>: install or upgrade the CLI with uv (preferred) or pipx.
install_from() {
  if [ "$1" = "index" ]; then
    SPEC="$PACKAGE"
  else
    SPEC="$GIT_SPEC"
  fi
  if command -v uv >/dev/null 2>&1; then
    printf "%s\n" "-> Installing/upgrading $PACKAGE via uv tool from $1 ($SPEC)..."
    uv tool install --force --reinstall "$SPEC"
  elif command -v pipx >/dev/null 2>&1; then
    printf "%s\n" "-> Installing/upgrading $PACKAGE via pipx from $1 ($SPEC)..."
    pipx install --force "$SPEC"
  else
    printf "%s\n" "Error: Could not locate 'uv' or 'pipx' after bootstrap." >&2
    exit 1
  fi
}

INSTALLED=""
for SOURCE in $SOURCES; do
  if install_from "$SOURCE"; then
    INSTALLED="$SOURCE"
    break
  fi
  printf "%s\n" "-> Install from $SOURCE failed." >&2
done
if [ -z "$INSTALLED" ]; then
  printf "%s\n" "Error: could not install $PACKAGE (tried: $SOURCES)." >&2
  exit 1
fi

if command -v uv >/dev/null 2>&1; then
  UV_BIN_DIR="$(uv tool dir --bin 2>/dev/null || true)"
  if [ -n "$UV_BIN_DIR" ]; then
    export PATH="$UV_BIN_DIR:$PATH"
  fi
fi

BRG_BIN="brg"
if ! command -v brg >/dev/null 2>&1; then
  if [ -x "$HOME/.local/bin/brg" ]; then
    BRG_BIN="$HOME/.local/bin/brg"
  else
    printf "%s\n" "Error: 'brg' executable not found after installation. Add ~/.local/bin to your PATH." >&2
    exit 1
  fi
fi

# 2. If an API key is provided, authenticate first so MCP configs receive the key
if [ -n "$API_KEY" ]; then
  printf "%s\n" "-> Authenticating with Bridge..."
  "$BRG_BIN" auth login --api-key "$API_KEY"
fi

# 3. Configure global skills, MCP server, and safety hooks across Claude Code, Antigravity, Cursor, and Codex
printf "%s\n" "-> Configuring global agent harnesses & status-bar hooks..."
"$BRG_BIN" setup all --global

# 4. If inside a Git repository (or --org passed) and authenticated, initialize .bridge.json
if [ -n "$API_KEY" ] && { [ -d ".git" ] || [ -n "$INIT_ORG" ]; }; then
  printf "%s\n" "-> Binding current repository (.bridge.json)..."
  set -- init
  if [ -n "$INIT_ORG" ]; then
    set -- "$@" --org "$INIT_ORG"
  fi
  if [ -n "$INIT_REPO" ]; then
    set -- "$@" --repo "$INIT_REPO"
  fi
  "$BRG_BIN" "$@"
fi

printf "%s\n" "=== Bridge Machine Setup Complete ==="
printf "%s\n" "Verify anytime with: brg status-bar && brg auth whoami --verify"
printf "%s\n" "Update anytime with: uv tool upgrade $PACKAGE (or re-run this installer)"

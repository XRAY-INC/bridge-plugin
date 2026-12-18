#!/usr/bin/env sh
# Bridge One-Command Machine Installer
# Usage:
#   curl -fsSL https://bridge.xray.tech/install.sh | sh
#   curl -fsSL https://bridge.xray.tech/install.sh | BRIDGE_API_KEY="xrkey_v1..." sh
#   curl -fsSL https://bridge.xray.tech/install.sh | sh -s -- --api-key "xrkey_v1..."

set -eu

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

if command -v uv >/dev/null 2>&1; then
  printf "%s\n" "-> Installing/upgrading bridge-plugin via uv tool..."
  uv tool install --force --reinstall "git+https://github.com/XRAY-INC/bridge-plugin.git"
  UV_BIN_DIR="$(uv tool dir --bin 2>/dev/null || true)"
  if [ -n "$UV_BIN_DIR" ]; then
    export PATH="$UV_BIN_DIR:$PATH"
  fi
elif command -v pipx >/dev/null 2>&1; then
  printf "%s\n" "-> Installing/upgrading bridge-plugin via pipx..."
  pipx install --force "git+https://github.com/XRAY-INC/bridge-plugin.git"
else
  printf "%s\n" "Error: Could not locate 'uv' or 'pipx' after bootstrap." >&2
  exit 1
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

# 3. Claude Code plugin from the GitHub marketplace. Skipped when the `claude` CLI is absent or
#    BRIDGE_SKIP_CLAUDE_PLUGIN=1. Runs before `brg setup` so setup sees the plugin and does not
#    write a second copy of the hooks and skills into ~/.claude. Safe to re-run; a failure here
#    prints a warning and does not stop the rest of the installer.
BRIDGE_MARKETPLACE_NAME="bridge-plugin"
BRIDGE_MARKETPLACE_REPO="XRAY-INC/bridge-plugin"
BRIDGE_PLUGIN_ID="bridge@bridge-plugin"

# Prints "<source> <path-or-repo>" for the bridge-plugin marketplace, or nothing if it isn't registered.
bridge_marketplace_source() {
  _mk_json="$(claude plugin marketplace list --json 2>/dev/null || true)"
  [ -n "$_mk_json" ] || return 0
  if command -v python3 >/dev/null 2>&1; then
    printf "%s" "$_mk_json" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
for mk in data if isinstance(data, list) else []:
    if isinstance(mk, dict) and mk.get("name") == sys.argv[1]:
        print(mk.get("source", ""), mk.get("path") or mk.get("repo") or mk.get("url") or "")
        break
' "$BRIDGE_MARKETPLACE_NAME" || true
  else
    # Fallback without python3: `marketplace list --json` prints one field per line.
    printf "%s\n" "$_mk_json" | awk -F'"' -v want="$BRIDGE_MARKETPLACE_NAME" '
      /"name"[[:space:]]*:/ {name=$4}
      /"source"[[:space:]]*:/ {src=$4}
      /"(path|repo|url)"[[:space:]]*:/ {loc=$4}
      /}/ {if (name == want) {print src, loc; exit} name=""; src=""; loc=""}'
  fi
}

bridge_warn() {
  printf "%s\n" "   Warning: $1" >&2
}

if [ "${BRIDGE_SKIP_CLAUDE_PLUGIN:-}" = "1" ]; then
  printf "%s\n" "-> BRIDGE_SKIP_CLAUDE_PLUGIN=1: skipping the Claude Code plugin."
elif ! command -v claude >/dev/null 2>&1; then
  printf "%s\n" "-> 'claude' CLI not found; skipping the Claude Code plugin. After installing Claude Code, run:"
  printf "%s\n" "     claude plugin marketplace add $BRIDGE_MARKETPLACE_REPO && claude plugin install $BRIDGE_PLUGIN_ID"
else
  MK_INFO="$(bridge_marketplace_source)"
  MK_SOURCE="${MK_INFO%% *}"
  MK_LOCATION=""
  case "$MK_INFO" in *" "*) MK_LOCATION="${MK_INFO#* }" ;; esac
  MK_READY=1

  case "$MK_SOURCE" in
    "")
      printf "%s\n" "-> Registering the Bridge plugin marketplace from GitHub ($BRIDGE_MARKETPLACE_REPO)..."
      claude plugin marketplace add "$BRIDGE_MARKETPLACE_REPO" \
        || { MK_READY=0; bridge_warn "could not add $BRIDGE_MARKETPLACE_REPO. Retry: claude plugin marketplace add $BRIDGE_MARKETPLACE_REPO"; }
      ;;
    directory|file)
      printf "%s\n" "-> Found marketplace '$BRIDGE_MARKETPLACE_NAME' registered from a local $MK_SOURCE: $MK_LOCATION"
      printf "%s\n" "   A local-$MK_SOURCE marketplace never updates on its own, so it is being switched to GitHub ($BRIDGE_MARKETPLACE_REPO)."
      printf "%s\n" "   Removing the local registration uninstalls $BRIDGE_PLUGIN_ID; it is reinstalled from GitHub right after."
      printf "%s\n" "   The files at $MK_LOCATION are not touched."
      if claude plugin marketplace remove "$BRIDGE_MARKETPLACE_NAME"; then
        claude plugin marketplace add "$BRIDGE_MARKETPLACE_REPO" \
          || { MK_READY=0; bridge_warn "the local marketplace was removed but adding $BRIDGE_MARKETPLACE_REPO failed. Retry: claude plugin marketplace add $BRIDGE_MARKETPLACE_REPO && claude plugin install $BRIDGE_PLUGIN_ID"; }
      else
        bridge_warn "could not remove the local marketplace; leaving it in place."
      fi
      ;;
    github)
      printf "%s\n" "-> Marketplace '$BRIDGE_MARKETPLACE_NAME' is already registered from GitHub ($MK_LOCATION)."
      ;;
    *)
      printf "%s\n" "-> Marketplace '$BRIDGE_MARKETPLACE_NAME' is registered from a $MK_SOURCE source ($MK_LOCATION); leaving it as is."
      printf "%s\n" "   To switch to GitHub: claude plugin marketplace remove $BRIDGE_MARKETPLACE_NAME && claude plugin marketplace add $BRIDGE_MARKETPLACE_REPO"
      ;;
  esac

  if [ "$MK_READY" = "1" ]; then
    # `plugin install` exits 0 when the plugin is already installed; `plugin enable` exits 1
    # when it is already enabled, so that case is not an error.
    printf "%s\n" "-> Installing and enabling the $BRIDGE_PLUGIN_ID Claude Code plugin..."
    claude plugin install "$BRIDGE_PLUGIN_ID" --scope user \
      || bridge_warn "plugin install failed. Retry: claude plugin install $BRIDGE_PLUGIN_ID"
    claude plugin enable "$BRIDGE_PLUGIN_ID" --scope user >/dev/null 2>&1 || true

    # Claude Code has no CLI flag for marketplace auto-update, and it is off by default for
    # third-party marketplaces. Point at the toggle rather than editing the user's settings.
    printf "%s\n" "   To get new versions automatically, turn on auto-update once: run /plugin in Claude Code,"
    printf "%s\n" "   open Marketplaces, select '$BRIDGE_MARKETPLACE_NAME' and enable auto-update."
    printf "%s\n" "   Or update by hand: claude plugin update $BRIDGE_PLUGIN_ID"
  fi
fi

# 4. Configure global skills, MCP server, and safety hooks across Claude Code, Antigravity, Cursor, and Codex
printf "%s\n" "-> Configuring global agent harnesses & status-bar hooks..."
"$BRG_BIN" setup all --global

# 5. If inside a Git repository (or --org passed) and authenticated, initialize .bridge.json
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

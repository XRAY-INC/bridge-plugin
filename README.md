# `bridge-plugin` (`bridge` / `brg` CLI, MCP Server & Universal Agent Skills)

Shared team context layer, terminal decision gate, and seam write-back for **Claude Code**, **Cursor**, **Codex**, **Windsurf**, and **Antigravity**.

Zero-dependency, agent-native CLI, Model Context Protocol (MCP) server, and Cross-Agent Skills (`agentskills.io`) SDK for **[Bridge (`https://bridge.xray.tech`)](https://bridge.xray.tech)**. Also works with **Claude Desktop**, **Gemini CLI**, and CI/CD pipelines (`GitHub Actions`, `GitLab CI`, `Railway`, `Vercel`).

---

## Step 0: Get a Free Workspace & API Key

1. Create a free workspace at **[https://bridge.xray.tech/signup](https://bridge.xray.tech/signup)** *(30-day free trial, no credit card)*.
2. Generate an API key (`xrkey_v1.<payload>.<signature>`) in **Settings → API Keys**.
3. Reference links:
   - **Docs:** [https://bridge.xray.tech/docs](https://bridge.xray.tech/docs)
   - **OpenAPI Spec:** [https://bridge.xray.tech/openapi.json](https://bridge.xray.tech/openapi.json)
   - **Remote MCP Endpoint:** `https://bridge.xray.tech/mcp`

---

## Key Capabilities

1. **Universal 7-Day Organizational Context Gate (`bridge context` / `bridge_context_pull`):**
   - Pulls a single distilled 7-day organizational snapshot from `GET /api/v1/fleet/context`:
     - Active & recently verified `Task`s with 1-2 sentence verbatim speaker quotes & `FactSource` citations.
     - Strictly separates **Spoken Claims (`SPOKEN_CLAIM_RAIL_2` / `TIER2_CANDIDATE`, never treated as done)** from **Verified Proof (`VERIFIED_PROOF_RAIL_3_5` / `TIER1_READY` & `TIER0_AUTO`)**.
     - Pending & recently resolved `Decision`s with winning options & weighted criteria (`doNotViolate: true`).
     - Active `FleetLease` locks & recent `FleetSeam`s (`win`, `decision`, `friction`, `handoff`).
     - Latest `ORG` and `TEAM` Morning Briefs (`bridge_brief_latest` / `/api/v1/briefs`) plus active 72-hour `Correction`s.
     - **Session-Reloaded Organization Custom Instructions (`customInstructions`):** Automatically pulls organization-wide agent rules configured in Bridge (`Settings → Organization Custom Instructions`) and caches them locally at `.bridge/org_instructions.md` on every session start.
   - Opens every coding session with a **🟢 Green / 🟡 Yellow / 🔴 Red Alignment Check**.
2. **Organization Custom Instructions (`brg instructions`):**
   - Author once in Bridge (`/settings#custom-instructions` or `brg instructions set --file ...`) to customize how AI coding agents behave for every developer and harness in your organization at once.
   - Manage from the CLI with `brg instructions show`, `brg instructions pull`, `brg instructions set`, and `brg instructions clear`.
3. **Cross-Agent Skills Standard (`agentskills.io` / `npx skills add XRAY-INC/bridge-plugin -g`):**
   - `skills/bridge-context/SKILL.md` — Context gate, spoken-claim vs verified-proof rule, custom instructions enforcement, and `🟢/🟡/🔴` Alignment Check.
   - `skills/bridge-cli/SKILL.md` — Complete shell guide (`bridge` / `brg`, `BRIDGE_API_KEY`, `.bridge/bridge.json`, semantic exit codes `0-4`).
   - `skills/bridge-api/SKILL.md` — Direct REST API guide (`https://bridge.xray.tech/api/v1/*` with `xrkey_v1` tokens).
   - `skills/bridge-updates/SKILL.md` — High-signal write-back protocol (`bridge seam win|decision|friction`, `bridge decide propose`, `bridge handoff`).
   - `skills/bridge-afk/SKILL.md` — Unattended Away-From-Keyboard (`/afk`) run protocol with savepoints, frozen files, worktree isolation, scope claims, and `AFK_RECEIPT.md`.
   - Dual marketplace manifests (`.claude-plugin/marketplace.json`, `.claude-plugin/plugin.json`, `.agents/plugins/marketplace.json`) and `hooks/hooks.json` (`SessionStart` context-gate reminder, `PreToolUse` `brg guard`, and `PostToolUse` `brg guard --post`). Hooks are declared only in `plugin.json`: Claude Code refuses a file path for `hooks` in a marketplace entry and then fails to load the whole plugin.
4. **Local Safety, Savepoints, Frozen Files & Shared-Login Identity:**
   - **Shared-Login Teammate Identity (`brg user <alias|email> [--session|--roster|--clear]`):** Resolves organization roster aliases (synced via `brg context` into `.bridge/roster.json` or configured via `teamRoster` / `emailDomain` in `.bridge/bridge.json`, legacy fallback `.bridge.json`) on shared accounts or machines (`~/.config/bridge/credentials.json` or session-scoped `.bridge/session_user.json`, kept in `.git/bridge/` when `.bridge/` is not git-ignored) and attaches `userEmail`, `actorEmail`, and `userName` to every seam, claim, handoff, scratchpad entry, and decision card.
   - **Off-Branch Savepoints, Undo & Automatic GC (`brg savepoint`, `brg undo`, `brg rollback`, `brg savepoint prune`, `brg savepoint disable|enable`):** Creates deduplicated off-branch snapshots (`refs/bridge-snapshots/<snap-id>` with untracked trees stored in `.git/objects` + `.git/bridge/snapshots.json`, or content-addressed `~/.cache/bridge/snapshots` for non-Git folders — zero unpacked copies in `<repo>/.bridge/snapshots/`), skips oversized (>5 MB) modified/untracked files during auto-guard, automatically prunes evicted refs and legacy `.bridge/snapshots/` folders, and rewinds step-by-step without `git reset --hard` (rescuing newly created untracked files into `.bridge/rescued/<snap-id>/`). Disable snapshots globally or per-project with `brg savepoint disable [--global|--project|--prune]` or `BRIDGE_SNAPSHOTS=0`, or disable Bridge entirely for a directory with `brg disable [--project|--prune]` / `.nobridge` / `BRIDGE_DISABLED=1`.
   - **Frozen File Locks & `PreToolUse` Guard (`brg freeze`, `brg unfreeze`, `brg guard`):** Protects sensitive files (`.env*`, `prisma/migrations/**`, billing modules) and enforces cross-worktree scope claims and automatic pre-mutation savepoints before agent tool execution.
   - **`PostToolUse` Inbound Prompt-Injection Guard (`brg guard --post`):** Zero-dependency deterministic scanner (`<10 ms` on 100 KB, bounded `maxScanBytes = 262144`) protecting **Claude Code** (`PostToolUse`) and **Antigravity** (`PostToolUse` + `PreInvocation` transcript fallback) against hidden XML directives (`<ip_reminder>`, `<system-reminder>`, `<instructions>`), bracketed overrides, imperative HTML comments, concealment phrasing, invisible Unicode smuggling, and credential/exfil lures (`INJ_EXFIL_COMBO`).
     - **Modes (`--mode` / `postGuard.mode`):** `warn` *(default — injects `additionalContext` / `overwriteResult` banner)*, `quarantine` *(redacts directive blocks or halts `CRITICAL` turns)*, and `audit-only`.
     - **Zero-Custody Local Audit (`brg guard --audit`):** Logs detection metadata (SHA-256 + secret-masked excerpt `<= 160` chars, never full raw payloads) to `.bridge/guard-audit.jsonl`.
     - **Org Policy Sync & Precedence:** Workspace owners configure organization defaults in Bridge Settings (`/settings?tab=team-ai#post-guard-policy`), synced by `brg context` into `.bridge/org_post_guard.json` (and surfaced on `/fleet`). Effective resolution order: `CLI --mode > env > repo .bridge/bridge.json > org .bridge/org_post_guard.json > defaults` (with `allowPaths` / `allowPatterns` merged additively across org and repo configs).
     - **AFK Blocking Decision Escalation (`BRIDGE_AFK=1`):** When an unattended `/bridge-afk` (`BRIDGE_AFK=1`) or `quarantine` run triggers a `CRITICAL` `INJ_EXFIL_COMBO` detection (with `escalateOnAfkCritical: true`), `brg guard --post` halts the turn and dispatches a `BLOCKING` 1-Click Decision Card (`POST /api/v1/decide/escalate`) containing only redacted metadata (`Decision ID` surfaced in the stop message).
     - **Configuration & Env Overrides:** Optional `"postGuard"` block in `.bridge/bridge.json` (or `.bridge.json`): `{"enabled": true, "mode": "warn", "seamOnCritical": false, "escalateOnAfkCritical": true, "maxScanBytes": 262144, "allowPaths": [], "allowPatterns": []}`, plus `BRIDGE_POST_GUARD=0`, `BRIDGE_POST_GUARD_MODE=warn|quarantine|audit-only`, and `BRIDGE_POST_GUARD_ESCALATE_AFK=0|1`. *(Note: Codex CLI currently stays `PreToolUse`-only in `bridge setup codex` pending upstream `PostToolUse` tool-output exposure.)*
   - **Non-Git Workspace Linking (`brg init --project "<Project>" --client "<Workspace>"` / `brg link-project`):** Binds non-Git project folders to Bridge projects.
   - **Default-On Turn Status Bar (`brg status-bar`):** `brg setup` wires Claude Code's native footer `statusLine` (`brg status-bar --statusline`, preserving any existing custom `statusLine`) and Antigravity's `PreInvocation` hook (`brg status-bar --hook`) + always-on plugin rule (`rules/AGENTS.md`) to surface `[BRIDGE │ WORK/LOCAL │ repo:branch │ user │ agent/model │ ...]` out of the box. Background version checks (6h cache in `~/.cache/bridge/version-check.json`, zero-latency hot path) append `⬆️ update:vX.Y.Z` when a newer version is available (suppress with `brg status-bar --hide update` or `BRIDGE_NO_UPDATE_CHECK=1`). Toggle anytime with `brg status-bar --disable` / `--enable`.
5. **Dual-Binary Ergonomics (`bridge` + `brg`) & Semantic Exit Codes (`0-4`):**
   - Primary binary `bridge` + zero-collision 3-character alias `brg`.
   - TTY renders aligned tables; non-TTY pipes or `--json` emit deterministic JSON on `stdout`.
   - Exit codes: `0` (OK), `1` (Error, including `USAGE_ERROR` for a bad flag), `2` (Lease conflict or Decision block only), `3` (Auth Missing), `4` (Offline Spooled to `.bridge/spool.jsonl`).
   - CI: an API key alone does not bind a folder. Set `BRIDGE_ORG_ID` next to `BRIDGE_API_KEY` (or commit `.bridge/bridge.json`), and `BRIDGE_API_URL` (alias `BRIDGE_URL`) to point at another Bridge server.

---

## Installation

### 0. One-Command Machine Setup

```bash
export PATH="$HOME/.local/bin:$PATH"
export BRIDGE_API_KEY="xrkey_v1.<payload>.<signature>"
curl -fsSL https://bridge.xray.tech/install.sh | sh
```

### 1. Universal Agent Skills (`agentskills.io` — Claude Code, Codex, Cursor, Windsurf, Gemini CLI)

```bash
npx skills add XRAY-INC/bridge-plugin -g
```

### 2. Python CLI & MCP Server (`uv` / `pipx` / `pip`)

```bash
uv tool install --force git+https://github.com/XRAY-INC/bridge-plugin.git
# or
pipx install --force git+https://github.com/XRAY-INC/bridge-plugin.git
```

### 3. Claude Code & Codex Plugin Marketplaces

```bash
/plugin marketplace add XRAY-INC/bridge-plugin
/plugin install bridge@bridge-plugin
```

**Claude Code: use only one install path for hooks and skills.** The plugin registers the guard hooks (`brg guard`, `brg guard --post`), the skills and the MCP server itself. When it is enabled, `bridge setup` (and `install.sh`) no longer writes a second copy into `~/.claude`, and removes the copies an earlier setup run wrote; it still adds the status-bar hook. If you enable the plugin after running setup, run `bridge setup claude --global` once to clear the old copies. Without the plugin, setup writes the hooks and skills into `~/.claude` as before. The plugin still needs the `brg` CLI from step 2: its hooks run `~/.local/bin/brg guard` (the uv/pipx install location), or `brg` on `PATH` if that file doesn't exist. Check that the plugin and the CLI match the server with `brg version`.

### 4. One-Command Agent & Git Hook Setup

```bash
bridge setup
bridge setup claude
bridge setup cursor
bridge setup antigravity
bridge setup codex
bridge setup git-hooks
```

---

## Quickstart

```bash
# 1. Authenticate with your Bridge API key (xrkey_v1.<payload>.<signature>)
export BRIDGE_API_KEY="xrkey_v1.<payload>.<signature>"
bridge auth login --api-key "$BRIDGE_API_KEY"

# 2. Bind your repository (.bridge/bridge.json; legacy .bridge.json fallback still supported)
bridge init

# 3. Record your first seam write
bridge seam win "Implemented OAuth login flow"

# 4. Pull 7-day organizational context, custom instructions & 🟢/🟡/🔴 Alignment Check
brg context --days 7 --json
brg instructions show
brg briefs --json

# 5. Start a task branch and reserve file scope globs
bridge tasks start <taskId> --slug oauth-pkce  # from: brg tasks list --json
bridge claim "src/auth/*" --ttl 30m --reason "OAuth PKCE flow"

# 6. Propose or check 1-Click Decisions when hitting a trade-off
bridge decide propose \
  --title "Token Storage Strategy" \
  --context "Choose between HttpOnly cookie session vs Web Worker token" \
  --options "HttpOnly Cookie,Web Worker Token" \
  --mode advisory \
  --urgency HIGH

# 7. Close your turn by releasing leases and leaving a handoff
bridge release --all
bridge handoff "PKCE verifier merged; next up: token rotation endpoint"
```

### MCP Client Setup

**Local stdio (`bridge-mcp`):**

```bash
claude mcp add bridge -- bridge-mcp
```

**Remote Streamable HTTP (`https://bridge.xray.tech/mcp`):**

```json
{
  "mcpServers": {
    "bridge": {
      "url": "https://bridge.xray.tech/mcp",
      "headers": {
        "Authorization": "Bearer ${BRIDGE_API_KEY}"
      }
    }
  }
}
```

---

## Direct REST API Quickstart

Call Bridge directly over HTTPS with `Authorization: Bearer $BRIDGE_API_KEY` (full spec at [https://bridge.xray.tech/openapi.json](https://bridge.xray.tech/openapi.json)):

```bash
export BRIDGE_API_KEY="xrkey_v1.<payload>.<signature>"

# Check API & compatibility version
curl -sS "https://bridge.xray.tech/api/v1/version" \
  -H "Authorization: Bearer $BRIDGE_API_KEY"

# Pull 7-day organizational context snapshot
curl -sS "https://bridge.xray.tech/api/v1/fleet/context?days=7" \
  -H "Authorization: Bearer $BRIDGE_API_KEY"

# Fetch latest ORG and TEAM Morning Briefs + 72h corrections
curl -sS "https://bridge.xray.tech/api/v1/briefs" \
  -H "Authorization: Bearer $BRIDGE_API_KEY"

# List open 1-Click Decision Cards
curl -sS "https://bridge.xray.tech/api/v1/decide?status=OPEN" \
  -H "Authorization: Bearer $BRIDGE_API_KEY"

# Log a high-signal seam
curl -sS -X POST "https://bridge.xray.tech/api/v1/fleet/seam" \
  -H "Authorization: Bearer $BRIDGE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"tag":"WIN","summary":"Verified OAuth 2.1 PKCE flow","repository":"<owner>/<repo>"}'
```

---

## License

Bridge Customer SDK License — see [LICENSE](./LICENSE).

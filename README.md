# `bridge-plugin` (`bridge` / `brg` CLI, MCP Server & Universal Agent Skills)

Zero-dependency, agent-native CLI, Model Context Protocol (MCP) server, and Cross-Agent Skills (`agentskills.io`) SDK for **[Bridge (`https://bridge.xray.tech`)](https://bridge.xray.tech)**.

Works across **Claude Code**, **Claude Desktop**, **OpenAI Codex**, **Cursor**, **Windsurf**, and **Gemini CLI**, as well as CI/CD pipelines (`GitHub Actions`, `GitLab CI`, `Railway`, `Vercel`).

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
   - `skills/bridge-cli/SKILL.md` — Complete shell guide (`bridge` / `brg`, `BRIDGE_API_KEY`, `.bridge.json`, semantic exit codes `0-4`).
   - `skills/bridge-api/SKILL.md` — Direct REST API guide (`https://bridge.xray.tech/api/v1/*` with `xrkey_v1` tokens).
   - `skills/bridge-updates/SKILL.md` — High-signal write-back protocol (`bridge seam win|decision|friction`, `bridge decide propose`, `bridge handoff`).
   - `skills/bridge-afk/SKILL.md` — Unattended Away-From-Keyboard (`/afk`) run protocol with savepoints, frozen files, worktree isolation, scope claims, and `AFK_RECEIPT.md`.
   - Dual marketplace manifests (`.claude-plugin/marketplace.json`, `.claude-plugin/plugin.json`, `.agents/plugins/marketplace.json`) and `hooks/hooks.json` (`SessionStart` context-gate reminder, `PreToolUse` `brg guard`, and `PostToolUse` `brg guard --post`). Hooks are declared only in `plugin.json`: Claude Code refuses a file path for `hooks` in a marketplace entry and then fails to load the whole plugin.
4. **Local Safety, Savepoints, Frozen Files & Shared-Login Identity:**
   - **Shared-Login Teammate Identity (`brg user <alias|email> [--session|--roster|--clear]`):** Resolves organization roster aliases (synced via `brg context` into `.bridge/roster.json` or configured via `teamRoster` / `emailDomain` in `.bridge.json`) on shared accounts or machines (`~/.config/bridge/credentials.json` or session-scoped `.bridge/session_user.json`, kept in `.git/bridge/` when `.bridge/` is not git-ignored) and attaches `userEmail`, `actorEmail`, and `userName` to every seam, claim, handoff, scratchpad entry, and decision card.
   - **Off-Branch Savepoints, Undo & Automatic GC (`brg savepoint`, `brg undo`, `brg rollback`, `brg savepoint prune`, `brg savepoint disable|enable`):** Creates deduplicated off-branch snapshots (`refs/bridge-snapshots/<snap-id>` with untracked trees stored in `.git/objects` + `.git/bridge/snapshots.json`, or content-addressed `~/.cache/bridge/snapshots` for non-Git folders — zero unpacked copies in `<repo>/.bridge/snapshots/`), skips oversized (>5 MB) modified/untracked files during auto-guard, automatically prunes evicted refs and legacy `.bridge/snapshots/` folders, and rewinds step-by-step without `git reset --hard` (rescuing newly created untracked files into `.bridge/rescued/<snap-id>/`). Disable snapshots globally or per-project with `brg savepoint disable [--global|--project|--prune]` or `BRIDGE_SNAPSHOTS=0`, or disable Bridge entirely for a directory with `brg disable [--project|--prune]` / `.nobridge` / `BRIDGE_DISABLED=1`.
   - **Frozen File Locks & `PreToolUse` Guard (`brg freeze`, `brg unfreeze`, `brg guard`):** Protects sensitive files (`.env*`, `prisma/migrations/**`, billing modules) and enforces cross-worktree scope claims and automatic pre-mutation savepoints before agent tool execution.
   - **`PostToolUse` Inbound Prompt-Injection Guard (`brg guard --post`):** Zero-dependency deterministic scanner (`<10 ms` on 100 KB, bounded `maxScanBytes = 262144`) protecting **Claude Code** (`PostToolUse`) and **Antigravity** (`PostToolUse` + `PreInvocation` transcript fallback) against hidden XML directives (`<ip_reminder>`, `<system-reminder>`, `<instructions>`), bracketed overrides, imperative HTML comments, concealment phrasing, invisible Unicode smuggling, and credential/exfil lures (`INJ_EXFIL_COMBO`).
     - **Modes (`--mode` / `postGuard.mode`):** `warn` *(default — injects `additionalContext` / `overwriteResult` banner)*, `quarantine` *(redacts directive blocks or halts `CRITICAL` turns)*, and `audit-only`.
     - **Zero-Custody Local Audit (`brg guard --audit`):** Logs detection metadata (SHA-256 + secret-masked excerpt `<= 160` chars, never full raw payloads) to `.bridge/guard-audit.jsonl`.
     - **Org Policy Sync & Precedence:** Workspace owners configure organization defaults in Bridge Settings (`/settings?tab=team-ai#post-guard-policy`), synced by `brg context` into `.bridge/org_post_guard.json` (and surfaced on `/fleet`). Effective resolution order: `CLI --mode > env > repo .bridge.json > org .bridge/org_post_guard.json > defaults` (with `allowPaths` / `allowPatterns` merged additively across org and repo configs).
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
export BRIDGE_API_KEY="xrkey_v1..."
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

`install.sh` (step 0) runs these for you when the `claude` CLI is on `PATH`. See [Install & stay updated](#install--stay-updated-claude-code-plugin) for updates, switching from a local checkout, and org-wide rollout.

**Claude Code: use only one install path for hooks and skills.** The plugin registers the guard hooks (`brg guard`, `brg guard --post`), the skills and the MCP server itself. When it is enabled, `bridge setup` (and `install.sh`) no longer writes a second copy into `~/.claude`, and removes the copies an earlier setup run wrote; it still adds the status-bar hook. If you enable the plugin after running setup, run `bridge setup claude --global` once to clear the old copies. Without the plugin, setup writes the hooks and skills into `~/.claude` as before. The plugin still needs the `brg` CLI from step 2: its hooks run `~/.local/bin/brg guard` (the uv/pipx install location), or `brg` on `PATH` if that file doesn't exist. Check that the plugin and the CLI match the server with `brg version`.

### Install & stay updated (Claude Code plugin)

Install the plugin from the GitHub marketplace, not from a local clone. A marketplace added from a local directory reads your checkout in place and changes only when you `git pull`; a GitHub marketplace is a copy Claude Code can refresh for you.

**Individual install.** In your shell:

```bash
claude plugin marketplace add XRAY-INC/bridge-plugin
claude plugin install bridge@bridge-plugin
```

or inside a Claude Code session: `/plugin marketplace add XRAY-INC/bridge-plugin`, then `/plugin install bridge@bridge-plugin`. The marketplace is named `bridge-plugin` and the plugin `bridge`. `install.sh` does the same and is safe to re-run (set `BRIDGE_SKIP_CLAUDE_PLUGIN=1` to skip it). If your machine has no GitHub SSH key, set `CLAUDE_CODE_PLUGIN_PREFER_HTTPS=1` so installs and updates from `/plugin` clone over HTTPS.

**How updates arrive.**

- Background auto-update is **off by default** for third-party marketplaces like this one, and there is no `claude plugin` flag to turn it on. Turn it on once: run `/plugin`, open **Marketplaces**, select `bridge-plugin`, and enable auto-update. (An admin can turn it on for everyone; see Org rollout below.)
- With auto-update on, Claude Code refreshes the marketplace in the background during an interactive session (within about ten minutes of your first message) and updates the plugin on disk. Run `/reload-plugins` to load the new version in the running session, or it loads at the next start.
- Without auto-update, update by hand: `claude plugin update bridge@bridge-plugin` in your shell, or `/plugin marketplace update bridge-plugin` in a session.
- A new copy arrives only when the plugin's `version` changes. `.claude-plugin/plugin.json` pins `"version"`, so **maintainers must bump the version on every release** (in `plugin.json` and both marketplace manifests, which `tests/test_audit_pr12_plugin_loads.py` keeps in step); commits pushed without a bump don't reach users.
- `DISABLE_AUTOUPDATER=1`, `DISABLE_UPDATES=1` or `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` turn background plugin updates off unless `FORCE_AUTOUPDATE_PLUGINS=1` is also set.
- This only updates the Claude Code plugin. Re-run `install.sh` (or `uv tool install --force git+https://github.com/XRAY-INC/bridge-plugin.git`) to update the `brg` CLI the plugin's hooks call.

**Switch an existing local-directory install to GitHub.** Check how the marketplace is registered:

```bash
claude plugin marketplace list --json   # look for "name": "bridge-plugin", "source": "directory"
```

If the source is `directory` (or `file`), remove it and add it back from GitHub. Removing a marketplace uninstalls its plugins, so reinstall straight after. Your local clone is not touched.

```bash
claude plugin marketplace remove bridge-plugin
claude plugin marketplace add XRAY-INC/bridge-plugin
claude plugin install bridge@bridge-plugin
```

`install.sh` performs this migration automatically, printing what it does first. Then turn on auto-update as above and run `/reload-plugins` (or restart Claude Code).

#### Org rollout

An admin can register the marketplace, preinstall the plugin and turn on auto-update for everyone through Claude Code **managed settings**. Ready-to-paste policy ([`docs/org-rollout/managed-settings.example.json`](docs/org-rollout/managed-settings.example.json)):

```json
{
  "extraKnownMarketplaces": {
    "bridge-plugin": {
      "source": { "source": "github", "repo": "XRAY-INC/bridge-plugin" },
      "autoUpdate": true
    }
  },
  "enabledPlugins": {
    "bridge@bridge-plugin": true
  }
}
```

- `extraKnownMarketplaces` registers the marketplace on each machine, keyed by the marketplace's `name` (`bridge-plugin`). `enabledPlugins` installs and force-enables `bridge@bridge-plugin` at the start of the next session; users can't turn a managed `true` off. `"autoUpdate": true` keeps it refreshing in the background, and because it is set in managed settings, users can't toggle it off in `/plugin`.
- Deliver it one of three ways. Claude Code uses the **first** of these that delivers any policy key, so add these keys to whichever one the org already uses (or set `managedSourcesBehavior: "merge"`):
  1. **Server-managed settings**: claude.ai → Organization settings → Claude Code → Managed settings (Teams/Enterprise, Owner role).
  2. **MDM**: macOS configuration profile in the `com.anthropic.claudecode` domain; Windows `Settings` registry value (`REG_SZ`, the whole JSON) under `HKLM\SOFTWARE\Policies\ClaudeCode`.
  3. **File**: `managed-settings.json` (or a file in the `managed-settings.d/` drop-in directory beside it) at `/Library/Application Support/ClaudeCode/` on macOS, `/etc/claude-code/` on Linux and WSL, `C:\Program Files\ClaudeCode\` on Windows.
- Merge these keys into any existing policy rather than replacing it. A managed file that isn't valid JSON stops Claude Code from starting.
- Optional lockdown: `strictKnownMarketplaces` (alias `allowedMarketplaces`) is an allowlist of marketplace sources, e.g. `[{ "source": "github", "repo": "XRAY-INC/*" }, { "source": "github", "repo": "anthropics/claude-plugins-official" }, { "source": "skills-dir" }]`. It blocks every other marketplace, including plugins people already installed from them, and `[]` blocks everything. `blockedMarketplaces` is the matching blocklist. Leave these out unless the org decides to restrict marketplaces.
- Verify on a machine: `/status` lists `Enterprise managed settings` under setting sources, and `/plugin` shows `bridge-plugin` and `bridge`.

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
# 1. Authenticate with your Bridge API key (xrkey_v1...)
export BRIDGE_API_KEY="xrkey_v1..."
bridge auth login --api-key "$BRIDGE_API_KEY"

# 2. Bind your repository (.bridge.json)
bridge init

# 3. Pull 7-day organizational context, custom instructions & 🟢/🟡/🔴 Alignment Check
brg context --days 7 --team platform-eng --json
brg instructions show
brg briefs --json

# 4. Start a task branch and reserve file scope globs
bridge tasks start task_104 --slug oauth-pkce
bridge claim "src/auth/*" --ttl 30m --reason "OAuth PKCE flow"

# 5. Propose or check 1-Click Decisions when hitting a trade-off
bridge decide propose \
  --title "Token Storage Strategy" \
  --context "Choose between HttpOnly cookie session vs Web Worker token" \
  --options "HttpOnly Cookie,Web Worker Token" \
  --urgency HIGH

# 6. Log high-signal seams and close your turn with a handoff
bridge seam win "Implemented OAuth 2.1 PKCE verifier and unit tests"
bridge release --all
bridge handoff "PKCE verifier merged; next up: token rotation endpoint"
```

---

## License

Bridge Customer SDK License — see [LICENSE](./LICENSE).

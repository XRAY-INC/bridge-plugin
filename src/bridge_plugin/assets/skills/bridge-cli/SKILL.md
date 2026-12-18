---
name: bridge-cli
description: Complete guide to driving Bridge from the shell using bridge / brg commands, BRIDGE_API_KEY, .bridge.json, Organization Custom Instructions (brg instructions), TTY vs non-TTY JSON output, and semantic exit codes (0-4).
---

# Bridge CLI Skill (`bridge` / `brg`)

Use this skill when driving **Bridge (`https://bridge.xray.tech`)** from a terminal, shell script, or CI/CD runner using the `bridge` (or 3-character alias `brg`) CLI.

---

## 1. Configuration & Authentication Precedence

`bridge` / `brg` resolves configuration in the following order:

1. **CLI Flags:** `--url`, `--org`, `--repo`, `--api-key`, `--json`
2. **Environment Variables:**
   - `BRIDGE_API_KEY` (token format: `xrkey_v1.<payload>.<sig>`)
   - `BRIDGE_API_URL` (defaults to `https://bridge.xray.tech`; `BRIDGE_URL` is accepted as an alias, and `BRIDGE_API_URL` wins when both are set). Write results include the `apiUrl` they were sent to.
   - `BRIDGE_ORG_ID`
   - `BRIDGE_REPO` (`owner/name`)
3. **Repository Binding (`.bridge/bridge.json`, with legacy `.bridge.json` fallback):** Created via `brg init` or `brg link`.
4. **User Credentials (`~/.config/bridge/credentials.json`):** Saved via `brg auth login` (`0600` permissions).

**CI and other unbound folders.** An API key alone does not bind a folder: without `.bridge/bridge.json`, seams, claims and other session telemetry are refused with exit `3` (`LOCAL_WORKSPACE_UNBOUND`). In CI, set `BRIDGE_ORG_ID` next to `BRIDGE_API_KEY` (or commit `.bridge/bridge.json`). Explicit task calls (`brg tasks list`, `brg tasks create`) also work outside a bound folder when you pass `--org <organizationId>` or set `BRIDGE_ORG_ID`. The org saved by `brg auth login` is not used there, so a personal folder never reaches the work organization just because the machine is logged in.

```yaml
# GitHub Actions
env:
  BRIDGE_API_KEY: ${{ secrets.BRIDGE_API_KEY }}
  BRIDGE_ORG_ID: ${{ vars.BRIDGE_ORG_ID }}
```

```bash
# Authenticate and verify key against Bridge
export BRIDGE_API_KEY="xrkey_v1..."
brg auth login --api-key "$BRIDGE_API_KEY"
brg auth whoami --verify

# Bind current repository (.bridge/bridge.json) and keep local state in .bridge/* gitignored
brg init

# Bind or update repo -> project & client (also syncs repositoryFullName & clientName to /api/v1/projects).
# Inside git the repository stays the git repo's name (--repo overrides it); the project name is used
# as the repository only for a folder outside git.
brg link --repo acme-sync --project "Q4 Revenue Enablement" --client "Acme Corp"
brg projects list --json
brg projects set "Q4 Revenue Enablement" --repo acme-sync --client "Acme Corp"

# Set active teammate identity (for shared logins or pair sessions)
brg user alice@acme.com --name "Alice Chen"  # Set machine-level default
brg user bob --session                       # This workspace only (.bridge/session_user.json if git-ignored, else .git/bridge/; never committed)
brg user --roster                            # View organization roster aliases (synced from Bridge or .bridge.json)
```

A bare word after `brg user` must be an alias in the organization's roster (or pass an email address).
Anything else, such as `brg user help`, exits `1` with `UNKNOWN_TEAMMATE` and saves nothing. Add
`--email` or `--name` to set a teammate the roster does not know yet.

---

## 2. Deterministic JSON Output & Semantic Exit Codes

- When `stdout` is a non-TTY pipe (all headless agent subprocesses) or when `--json` is passed, `brg` emits **deterministic JSON on `stdout`** and routes human notices to `stderr`.
- Two exceptions: `brg` with no command prints help text, and a usage error (unknown command or flag, missing argument) is printed by the argument parser to `stderr` with exit code `2` and nothing on `stdout`. Treat empty `stdout` with exit `2` as a usage error, not a block.
- Always inspect the process exit code:

| Exit Code | Constant | Meaning | Agent Action |
| :--- | :--- | :--- | :--- |
| `0` | `EXIT_OK` | Command succeeded | Parse JSON from `stdout`. |
| `1` | `EXIT_ERROR` | Validation, API or usage error | Inspect `.error` and `.message` in JSON output. A bad flag or missing argument prints `{"ok":false,"error":"USAGE_ERROR",...}` on `stdout`. Any other `409` (e.g. `TICKET_KEY_ALREADY_EXISTS`) is exit 1 too. |
| `2` | `EXIT_CONCURRENCY_BLOCK` | **Governance / Lease Block** | **STOP.** Overlapping `FleetLease` (`LEASE_CONFLICT`) or task `BLOCKED_ON_DECISION`. Nothing else exits 2. |
| `3` | `EXIT_AUTH_MISSING` | Missing/invalid auth or `.bridge.json` | Run `brg auth whoami` or `brg init`. |
| `3` | `EXIT_UPGRADE_REQUIRED` | `CLIENT_UPGRADE_REQUIRED`: the plugin is below the server's `minPluginVersion` (cached check or HTTP 426) and could not update itself | Write commands already ran `brg self-update --yes` once and re-ran; if you still see this, auto-update is off or failed. Run `brg self-update --check`, then update by hand. Read-only commands keep working with a warning. |
| `4` | `EXIT_OFFLINE_SPOOLED` | Queued to `.bridge/spool.jsonl` | Safe to continue; replay later with `brg seam flush`. |

---

## 3. Core Command Reference

### Broad Organizational Context, Custom Instructions & Morning Briefs
```bash
# Pull 7-day org context (tasks + speaker quotes, customInstructions, decisions, leases, seams, briefs & 72h corrections)
brg context --days 7 --json
brg context --days 7 --team platform-eng --json

# Show, pull, update, or clear session-reloaded Organization Custom Instructions
brg instructions show
brg instructions show --cached
brg instructions pull --json
brg instructions set --file ./ORG_AGENT_RULES.md --reload-policy every_session
brg instructions clear

# Fetch latest ORG and TEAM Morning Briefs + active 72-hour Corrections
brg briefs --json
brg briefs --team platform-eng --kind TEAM_ROLLUP --json

# Show local workspace binding, active branch state, local claims, cached custom instructions path, and offline spool count
brg status --json

# Render or customize the modular Turn Status Bar ([BRIDGE │ WORK/LOCAL │ repo:branch │ user │ agent/model │ ...])
# Configured automatically by `brg setup` via Claude Code's native `statusLine` (`--statusline`)
# and Antigravity's `PreInvocation` hook (`--hook`) + always-on plugin rule (`rules/AGENTS.md`).
# Automatically surfaces `⬆️ update:vX.Y.Z` via a non-blocking 6h cache in `~/.cache/bridge/version-check.json`
# when a newer `bridge-plugin` release is available (suppress with `--hide update` or `BRIDGE_NO_UPDATE_CHECK=1`).
brg status-bar
brg status-bar --json
brg status-bar --statusline
brg status-bar --hide frozen,savepoints
brg status-bar --reset
brg status-bar --disable
brg status-bar --enable
```

### Tasks & Dispatched Agent Jobs
```bash
# List workspace tasks (`brg tasks` alone does the same; so do `brg decide`, `brg seam` and `brg jobs`)
brg tasks list --status IN_PROGRESS --json
brg tasks list --status CANCELED --json    # returns canceled tasks, including archived ones

# Create a task filed under a project (defaults to the bound project) and assigned to a teammate (roster alias, email or 'me')
brg tasks create "Add PKCE to OAuth login" --project "Web App" --assignee alice
# --tier is kept only with --proof; without it Bridge records UNVERIFIED and the CLI warns.
# The same title within 10 seconds returns the existing task: the output says "Reused task <id>" ("reused": true).
brg tasks create "Add PKCE to OAuth login" --tier TIER1_READY --proof "PR #42 merged, CI green"

# Add a note to a task's context-note history (--reason never overwrites the verification reasoning;
# with --status BLOCKED_ON_DECISION it also records why the task is blocked)
brg tasks update <taskId> --reason "Waiting on the API owner's review"

# Checkout feat/<taskId>-<slug> (or --worktree, which also copies .bridge/bridge.json into the worktree) and bind branch -> taskId in .bridge/state.json.
# Marks the task IN_PROGRESS in Bridge first and auto-surfaces its Capsule v2 summary (pass --no-capsule to skip).
# An id (or external id) Bridge doesn't know exits 1 with TASK_NOT_FOUND and creates no branch.
brg tasks start <taskId> --slug oauth-pkce

# Fetch or recompile a grounded Execution Context Capsule v2 (taskKind, DoD, open blockers, citations, canonical link)
brg capsule <taskId> --json
brg capsule "oauth pkce" --json
brg capsule <taskId> --recompile --json
brg tasks capsule <taskId> --compile-all --json

# Submit a bounded <=280 char verification fact for two-sided task reconciliation
brg tasks verify <taskId> "Verified PKCE token exchange in vitest suite (14/14 passing)"

# Claim and complete dispatched agent jobs
brg jobs list --status QUEUED --json
brg jobs claim <jobId> --globs "src/auth/*" --ttl 30
brg jobs complete <jobId> --pr "https://github.com/org/repo/pull/42" --commit "$(git rev-parse HEAD)"   # --pr and --commit are optional
```

### Cross-Worktree Scope Leases & Git Worktrees
```bash
# Reserve file/directory globs (exits 2 on 409 overlap with another agent).
# If Bridge fails to record the claim for any other reason, it exits 1 with "remote": false and a warning:
# the claim is then local to this machine and teammates cannot see it.
brg claim "src/auth/*" "src/middleware/*" --ttl 30m --reason "OAuth PKCE implementation"

# List active claims in the repository
brg claims --json

# Release this agent's claims (or --everyone to clear all repo claims)
brg release --all

# Create/list/remove isolated Git worktrees (.worktrees/<slug>)
brg worktree create oauth-pkce
brg worktree list --json
brg worktree rm oauth-pkce
```

### 1-Click Decisions (`decide`)
```bash
# List open or resolved decisions: the newest 50 by default (the server's default; the MCP tool and
# the context gate use the same), --limit up to 100. The result says when more exist.
brg decide list --status OPEN --json
brg decide show <decisionId> --json

# Check if current task is blocked by an open BLOCKING decision (exits 2 if blocked; exits 0 if only ADVISORY decisions are open).
# With no bound task it checks this folder's project (or repository) only, not every card in the org.
brg decide check --json

# Propose & distribute a 1-Click Decision Card with AI confidence, caveats & extra context.
# Prints the card's link (<apiUrl>/decide/<id>, "decisionUrl" in JSON) to share with teammates.
brg decide propose \
  --title "Session Token Storage" \
  --context "Choose between HttpOnly cookie session and Web Worker memory token" \
  --to "alice,bob" \
  --mode blocking \
  --options "HttpOnly Cookie,Web Worker Token" \
  --criteria "Security:10,UX Latency:8" \
  --scores "0:0:9:Zero XSS surface,1:1:9:Sub-ms worker reads" \
  --confidence 82 \
  --confidence-reason "Strong fit for cookie model; Safari iframe behavior needs one smoke check." \
  --caveat "Requires SameSite=Lax verification inside embedded iframes" \
  --additional-info "Rolling back to headers takes under 15 minutes if an embed client objects." \
  --urgency HIGH

# Add or append confidence, caveats, and additional info onto an open decision later
brg decide annotate <decisionId> \
  --confidence 68 \
  --confidence-reason "Found an older enterprise client using embedded IE-mode SSO." \
  --caveat "Verify Okta embed session before removing fallback" \
  --additional-info "Customer Acme Corp renewal depends on Thursday verification."

# Propose an ADVISORY ("Default-Unless-Vetoed") Decision Card during overnight or release runs without blocking execution
brg decide propose \
  --title "Release Cohort 2 Cutover" \
  --context "Proceeding with Cohort 2 rollout unless overridden via 1-Click Magic Link" \
  --to "alice,bob" \
  --mode advisory \
  --options "Roll Out Cohort 2 Now,Hold Cohort 2" \
  --criteria "Velocity:9,Safety:8"

# Score an option (1-10) or resolve a decision
brg decide score <decisionId> --option 0 --criterion 0 --score 9 --rationale "Zero XSS surface"
brg decide resolve <decisionId> --option <optionId> --rationale "Approved HttpOnly cookie"
```

### Interstitial Seams, Scratchpad & Handoffs
```bash
# Log high-signal seams (win, decision, friction, handoff)
brg seam win "Shipped SAML 2.0 metadata parser with 12 unit tests"
brg seam decision "Adopted HKDF-SHA256 per-tenant key derivation"
brg seam friction "Third-party sandbox rate-limits OAuth token endpoint to 10 req/min"

# Log backlogged / historical wins (--at sets createdAt & FactSource.sourceAt; --historical suppresses today's Morning Brief)
brg seam win "Shipped v1 Stripe webhook retry queue" --at 2026-10-15 --historical

# Edit, move to a project, retract, list, or flush offline spooled seams
brg seam edit last "Updated summary with PR #418 benchmark numbers"
brg seam edit <seamId> --project "Q4 Revenue Enablement" --bind-repo
brg seam edit last --at 2026-10-15 --historical
brg seam retract last
brg seam list --limit 20 --json             # org-wide by default
brg seam list --repo web-app --json         # repo filter: case-insensitive, matches owner/web-app too
brg seam list --historical true --json
brg seam flush --json

# Read/write shared working-memory scratchpad notes and close turn with a handoff
brg scratchpad read --json
brg scratchpad write "auth-architecture" "Using HKDF-SHA256 per tenant."
brg handoff "Completed SAML staging handler; next step: SCIM webhook verification"
```

### Local Git Savepoints, Undo / Rollback, Frozen File Locks & Guard
```bash
# Capture an off-branch Git savepoint (stored in .git/objects & .git/bridge, or ~/.cache/bridge in non-Git folders)
brg savepoint create --label "before-auth-refactor"
brg savepoint list --json

# Reclaim legacy .bridge/snapshots bloat or orphaned savepoint refs (single repo or entire code directory)
brg savepoint prune
brg savepoint prune --all
brg savepoint prune --scan ~/Documents/Code

# Disable/enable auto-snapshots (per-project, globally, or in .bridge/bridge.json) and inspect snapshot settings
brg savepoint disable              # Disable auto-snapshots for this directory (stored in ~/.config/bridge/credentials.json)
brg savepoint disable --prune      # Disable and wipe existing snapshots + run Git GC
brg savepoint disable --global     # Disable auto-snapshots globally (use BRIDGE_SNAPSHOTS=0 for env override)
brg savepoint disable --project    # Persist "snapshots": false in .bridge/bridge.json
brg savepoint enable               # Re-enable auto-snapshots for this directory (overrides --global)
brg savepoint status --json        # Show effective snapshot enablement, size caps, and opt-out paths

# Disable/enable Bridge entirely per project (guard, auto-snapshots, and status-bar)
brg disable                        # Disable this directory without creating repo files (or create a .nobridge marker / set BRIDGE_DISABLED=1)
brg disable --prune                # Disable and prune existing snapshots
brg disable --project              # Persist "disabled": true in .bridge/bridge.json
brg disable --list                 # List disabled paths
brg enable                         # Re-enable this directory

# Rewind a single step or roll back to a named savepoint (rescuing untracked files to .bridge/rescued/)
brg undo --dry-run
brg undo
brg rollback before-auth-refactor

# Freeze / unfreeze invariant files (.bridge/frozen.json) so unattended runs cannot modify them
brg freeze "prisma/migrations/**" ".env*"
brg freeze --list
brg unfreeze --all
```

"""Ground-up argparse dispatcher for `bridge` and `brg` with TTY vs. non-TTY JSON auto-switching."""

from __future__ import annotations

import argparse
import contextlib
import io
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import __version__
from .client import BridgeClient
from .commands.auth import (
    handle_auth_login,
    handle_auth_logout,
    handle_auth_whoami,
    handle_init,
    handle_projects,
    handle_setup,
    handle_status,
    handle_user,
)
from .commands.concurrency import (
    handle_claim,
    handle_claims_list,
    handle_release,
    handle_worktree,
)
from .commands.context import (
    handle_brief_latest,
    handle_context_pull,
    handle_instructions,
)
from .commands.decide import (
    handle_decide_annotate,
    handle_decide_check,
    handle_decide_edit,
    handle_decide_list,
    handle_decide_propose,
    handle_decide_retract,
    handle_decide_resolve,
    handle_decide_score,
    handle_decide_show,
)
from .commands.memory import (
    handle_handoff,
    handle_memory_list,
    handle_memory_pin,
    handle_scratchpad_read,
    handle_scratchpad_write,
)
from .commands.safety import (
    handle_disable,
    handle_enable,
    handle_freeze,
    handle_guard,
    handle_rollback,
    handle_savepoint,
    handle_undo,
    handle_unfreeze,
)
from .commands.seam import (
    handle_seam_edit,
    handle_seam_flush,
    handle_seam_list,
    handle_seam_log,
    handle_seam_retract,
)
from .commands.selfupdate import handle_self_update, make_upgrade_handler
from .commands.statusbar import handle_status_bar
from .commands.version import handle_version
from .commands.tasks import (
    handle_jobs_claim,
    handle_jobs_complete,
    handle_jobs_dispatch,
    handle_jobs_list,
    handle_tasks_cancel,
    handle_tasks_capsule,
    handle_tasks_create,
    handle_tasks_list,
    handle_tasks_start,
    handle_tasks_update,
    handle_tasks_verify,
)
from .config import USER_SHOW_WORDS, resolve_config
from .mcp_server import McpSession, run_stdio_server
from .runtime import (
    EXIT_ERROR,
    EXIT_OK,
    detect_runtime_context,
    emit_output,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bridge",
        description="Bridge CLI (bridge / brg) — Seams, 1-Click Decisions, Scope Claims, Task Branching & MCP Server.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"bridge-plugin {__version__}",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Force deterministic JSON output on stdout.",
    )
    parser.add_argument("--org", help="Override Bridge organizationId.")
    parser.add_argument(
        "--agency-org",
        dest="agency_org",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--internal",
        "--agency",
        dest="internal",
        action="store_true",
        default=False,
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--url", help="Override Bridge API URL.")
    parser.add_argument("--repo", help="Override repository slug (owner/name).")
    parser.add_argument("--cwd", dest="global_cwd", help="Run Bridge CLI against a target workspace directory.")
    parser.add_argument("--api-key", dest="global_api_key", help="Override Bridge API key.")
    parser.add_argument("--user", dest="global_user", help="Override active teammate alias or email for this command.")

    subparsers = parser.add_subparsers(dest="command")

    # 1. Onboarding & Setup: auth, user, init (aliases: connect, link, link-project), status, setup
    auth_parser = subparsers.add_parser("auth", help="Authenticate with Bridge (login, whoami, logout).")
    auth_sub = auth_parser.add_subparsers(dest="auth_action")

    login_p = auth_sub.add_parser("login", help="Save Bridge API key to ~/.config/bridge/credentials.json.")
    login_p.add_argument("--api-key", help="Bridge API key (xrkey_v1...) or '-' for stdin.")
    login_p.add_argument("--url", default=argparse.SUPPRESS, help="Bridge API base URL.")
    login_p.add_argument("--org", help="Default organization ID.")
    login_p.add_argument("--email", help="Developer email address.")
    login_p.add_argument("--json", action="store_true", default=False)

    whoami_p = auth_sub.add_parser("whoami", help="Show active Bridge authentication.")
    whoami_p.add_argument("--verify", action="store_true", help="Verify key against Bridge API.")
    whoami_p.add_argument("--json", action="store_true", default=False)

    logout_p = auth_sub.add_parser("logout", help="Remove saved Bridge credentials.")
    logout_p.add_argument("--json", action="store_true", default=False)

    for user_cmd in ("user", "whoami"):
        user_p = subparsers.add_parser(
            user_cmd,
            help="View, set, list workspace roster aliases, or clear active teammate identity (for shared logins or pair sessions).",
        )
        user_p.add_argument("identifier", nargs="?", help="Teammate alias or email (e.g. alice@acme.com or alice).")
        user_p.add_argument("--email", help="Explicit teammate email address.")
        user_p.add_argument("--name", help="Explicit teammate display name.")
        user_p.add_argument(
            "--session",
            action="store_true",
            default=False,
            help="Scope identity to this workspace (.bridge/session_user.json when git-ignored, else the repo's .git/bridge/) instead of machine credentials.",
        )
        user_p.add_argument("--roster", action="store_true", default=False, help="List workspace roster aliases.")
        user_p.add_argument("--clear", action="store_true", default=False, help="Clear saved teammate identity.")
        user_p.add_argument("--verify", action="store_true", default=False, help="Verify API key when called as 'brg whoami --verify'.")
        user_p.add_argument("--json", action="store_true", default=False)

    for init_cmd in ("init", "connect", "link", "link-project"):
        init_p = subparsers.add_parser(init_cmd, help="Bind repository or non-Git folder to Bridge by writing .bridge/bridge.json.")
        init_p.add_argument("--org", help="Bridge organization ID.")
        init_p.add_argument("--agency-org", dest="agency_org", help=argparse.SUPPRESS)
        init_p.add_argument("--repo", default=argparse.SUPPRESS, help="Repository slug (owner/name or repo name).")
        init_p.add_argument("--project", help="Project name (syncs repo & client onto the Bridge project record when authenticated).")
        init_p.add_argument("--client", help="Client name (for client folders and delivery rollups).")
        init_p.add_argument("--url", default=argparse.SUPPRESS, help="Bridge API URL.")
        init_p.add_argument("--no-setup", action="store_true", default=False, help="Skip automatic agent skill/MCP setup.")
        init_p.add_argument("--json", action="store_true", default=False)

    for proj_cmd in ("projects", "project"):
        proj_p = subparsers.add_parser(proj_cmd, help="List or update Bridge project records (/api/v1/projects).")
        proj_p.add_argument("--search", help="Filter projects by name, slug, or repo.")
        proj_p.add_argument("--repo", default=argparse.SUPPRESS, help="Filter projects by repository.")
        proj_p.add_argument("--json", action="store_true", default=False)
        proj_sub = proj_p.add_subparsers(dest="projects_action")

        proj_list = proj_sub.add_parser("list", help="List workspace projects.")
        proj_list.add_argument("--search", help="Filter projects by name, slug, or repo.")
        proj_list.add_argument("--repo", default=argparse.SUPPRESS, help="Filter projects by repository.")
        proj_list.add_argument("--json", action="store_true", default=False)

        for set_cmd in ("set", "upsert", "update", "bind"):
            proj_set = proj_sub.add_parser(set_cmd, help="Create or update a Bridge project's repository and client metadata.")
            proj_set.add_argument("name", nargs="?", help="Project name (defaults to .bridge/bridge.json project).")
            proj_set.add_argument("--id", dest="project_id", help="Optional explicit project ID.")
            proj_set.add_argument("--slug", help="Optional project slug.")
            proj_set.add_argument("--repo", default=argparse.SUPPRESS, help="Repository slug or name (defaults to current repo).")
            proj_set.add_argument("--client", help="Client name.")
            proj_set.add_argument("--description", help="Project description.")
            proj_set.add_argument("--json", action="store_true", default=False)

    status_p = subparsers.add_parser("status", help="Show Bridge workspace status, bound task, claims, and spool.")
    status_p.add_argument("--json", action="store_true", default=False)

    version_p = subparsers.add_parser(
        "version",
        help="Show this plugin's version and the Bridge server's (GET /api/v1/version), and warn when they don't match.",
    )
    version_p.add_argument(
        "--refresh-cache",
        action="store_true",
        default=False,
        help="Refresh the local plugin update-check cache silently and exit.",
    )
    version_p.add_argument("--json", action="store_true", default=False)

    su_p = subparsers.add_parser(
        "self-update",
        help="Update bridge-plugin (uv tool / pipx install) to the latest release and refresh the Claude Code plugin.",
    )
    su_p.add_argument("--check", action="store_true", default=False, help="Show what would be updated and exit.")
    su_p.add_argument("--yes", "-y", action="store_true", default=False, help="Apply without asking.")
    su_p.add_argument("--auto", action="store_true", default=False, help=argparse.SUPPRESS)
    su_p.add_argument("--background", action="store_true", default=False, help=argparse.SUPPRESS)
    su_p.add_argument("--json", action="store_true", default=False)

    for sb_cmd in ("status-bar", "statusbar", "banner"):
        sb_p = subparsers.add_parser(
            sb_cmd,
            help="Render or configure the modular Bridge turn status bar ([BRIDGE │ WORK/LOCAL │ repo:branch │ user │ agent/model │ ...]).",
        )
        sb_p.add_argument("--enable", action="store_true", default=False, help="Enable the status bar globally.")
        sb_p.add_argument("--disable", action="store_true", default=False, help="Disable the status bar globally.")
        sb_p.add_argument("--show", action="append", help="Show specific segments (scope,repo,git,user,agent,model,task,leases,savepoints,frozen,spool,update).")
        sb_p.add_argument("--hide", action="append", help="Hide specific segments.")
        sb_p.add_argument("--only", help="Show only the specified comma-separated segments.")
        sb_p.add_argument("--reset", action="store_true", default=False, help="Reset all segments to default visible.")
        sb_p.add_argument("--cwd", help="Workspace directory override.")
        sb_p.add_argument("--agent", help="Agent harness override.")
        sb_p.add_argument("--model", help="Model name override.")
        sb_p.add_argument("--user", help="Teammate alias or email override.")
        sb_p.add_argument("--force", action="store_true", default=False, help="Render line even if status bar is disabled.")
        sb_p.add_argument("--text", action="store_true", default=False, help="Always emit single-line status bar text even in non-TTY subshells.")
        sb_p.add_argument("--hook", action="store_true", default=False, help="Read hook payload from stdin (workspacePaths/cwd) and emit PreInvocation JSON ({injectSteps:[{ephemeralMessage:...}]}).")
        sb_p.add_argument("--statusline", action="store_true", default=False, help="Read Claude Code statusLine JSON payload from stdin (workspace.current_dir/cwd, model) and emit a single status bar line.")
        sb_p.add_argument("--json", action="store_true", default=False)

    context_p = subparsers.add_parser(
        "context",
        help="Pull distilled 7-day organizational context (tasks, quotes, decisions, leases, seams, briefs & 72h corrections).",
    )
    context_p.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7).")
    context_p.add_argument("--team", help="Optional team slug or ID filter.")
    context_p.add_argument("--repo", default=argparse.SUPPRESS, help="Optional repository slug filter.")
    context_p.add_argument("--json", action="store_true", default=False)

    briefs_p = subparsers.add_parser(
        "briefs",
        help="Fetch latest ORG and TEAM Morning Briefs plus active 72-hour Corrections.",
    )
    briefs_p.add_argument("--team", help="Optional team slug or ID filter.")
    briefs_p.add_argument(
        "--kind",
        choices=["DAILY_BRIEF", "ACCOMPLISHMENT_DIGEST", "TEAM_ROLLUP"],
        help="Optional brief kind filter.",
    )
    briefs_p.add_argument("--json", action="store_true", default=False)

    inst_p = subparsers.add_parser(
        "instructions",
        help="Show, pull, update, or clear organization-wide custom agent instructions (/api/v1/settings/custom-instructions).",
    )
    inst_p.add_argument("--pull", action="store_true", default=False, help="Fetch latest organization custom instructions from Bridge and update local cache.")
    inst_p.add_argument("--cached", action="store_true", default=False, help="Read cached instructions from .bridge/org_instructions.json without network call.")
    inst_p.add_argument("--json", action="store_true", default=False)
    inst_sub = inst_p.add_subparsers(dest="instructions_action")

    inst_show = inst_sub.add_parser("show", help="Display active organization custom instructions.")
    inst_show.add_argument("--pull", action="store_true", default=False, help="Force fresh pull from Bridge.")
    inst_show.add_argument("--cached", action="store_true", default=False, help="Read from local .bridge/org_instructions.json cache only.")
    inst_show.add_argument("--json", action="store_true", default=False)

    inst_pull = inst_sub.add_parser("pull", help="Pull latest organization custom instructions into .bridge/org_instructions.md.")
    inst_pull.add_argument("--json", action="store_true", default=False)

    inst_set = inst_sub.add_parser("set", help="Save organization-wide custom instructions (requires Owner/Admin or settings:write scope).")
    inst_set.add_argument("markdown", nargs="?", help="Instructions Markdown text (or '-' for stdin, or use --file).")
    inst_set.add_argument("--body", dest="body_flag", help="Explicit Markdown text flag.")
    inst_set.add_argument("--file", help="Read instructions Markdown from a local file path.")
    inst_set.add_argument(
        "--reload-policy",
        choices=["every_session", "hourly"],
        default="every_session",
        help="Reload cadence across agent sessions (default: every_session).",
    )
    inst_set.add_argument("--enable", action="store_true", default=False, help="Enable organization custom instructions.")
    inst_set.add_argument("--disable", action="store_true", default=False, help="Save instructions in disabled state.")
    inst_set.add_argument("--json", action="store_true", default=False)

    inst_clear = inst_sub.add_parser("clear", help="Clear organization custom instructions and remove local cache.")
    inst_clear.add_argument("--json", action="store_true", default=False)

    setup_p = subparsers.add_parser(
        "setup",
        help="Configure machine or workspace harnesses for Bridge (all, machine, claude, cursor, antigravity, codex, git-hooks).",
    )
    setup_p.add_argument(
        "target",
        nargs="?",
        default="all",
        choices=["all", "machine", "claude", "cursor", "antigravity", "codex", "git-hooks"],
        help="Target harness or 'all'/'machine' (default: all).",
    )
    setup_p.add_argument(
        "--global",
        dest="global_scope",
        action="store_true",
        default=False,
        help="Configure global machine harnesses (~/.claude, ~/.gemini, ~/.cursor, ~/.agents).",
    )
    setup_p.add_argument(
        "--no-auto-update",
        dest="auto_update",
        action="store_const",
        const=False,
        default=None,
        help="Turn off automatic background updates (credentials.json autoUpdate=false); changes only this setting.",
    )
    setup_p.add_argument(
        "--auto-update",
        dest="auto_update",
        action="store_const",
        const=True,
        help="Turn automatic background updates back on; changes only this setting.",
    )
    setup_p.add_argument("--json", action="store_true", default=False)

    # 2. Seams: win, decision, friction, handoff, list, edit, retract (rm/delete), flush
    seam_parser = subparsers.add_parser("seam", help="Log, list, edit, retract, or flush interstitial seams.")
    seam_sub = seam_parser.add_subparsers(dest="seam_action")

    for tag_name in ("win", "decision", "friction", "handoff"):
        tag_p = seam_sub.add_parser(tag_name, help=f"Log a {tag_name.upper()} seam.")
        tag_p.add_argument("summary", help="Seam summary text (or '-' to read from stdin).")
        tag_p.add_argument("--task", help="Task ID (defaults to current branch binding).")
        tag_p.add_argument("--project", help="Project name, slug, or ID override (defaults to .bridge/bridge.json project).")
        tag_p.add_argument("--job", help="Agent Job ID.")
        tag_p.add_argument("--branch", help="Git branch override.")
        tag_p.add_argument("--commit", help="Commit SHA override.")
        tag_p.add_argument("--repo", default=argparse.SUPPRESS, help="Repository slug override.")
        tag_p.add_argument("--agent", help="Agent ID override.")
        tag_p.add_argument("--confidence", type=int, help="Confidence (1-100).")
        tag_p.add_argument(
            "--at",
            "--date",
            "--created-at",
            dest="created_at",
            help="Backlogged timestamp (YYYY-MM-DD or ISO-8601).",
        )
        tag_p.add_argument(
            "--historical",
            "--backfill",
            dest="historical",
            action="store_true",
            default=False,
            help="Mark as historical/backlogged (records on dossier & memory without triggering today's brief).",
        )
        tag_p.add_argument("--json", action="store_true", default=False)

    seam_list_p = seam_sub.add_parser("list", help="List recent seams.")
    seam_list_p.add_argument("--tag", help="Filter by tag (WIN, DECISION, FRICTION, HANDOFF).")
    seam_list_p.add_argument("--repo", default=argparse.SUPPRESS, help="Filter by repository slug.")
    seam_list_p.add_argument("--project", help="Filter by project ID, slug, or name.")
    seam_list_p.add_argument("--task", help="Filter by task ID.")
    seam_list_p.add_argument(
        "--historical",
        dest="historical_filter",
        choices=["true", "false"],
        help="Filter by historical flag (true or false).",
    )
    seam_list_p.add_argument("--limit", type=int, default=25, help="Max records.")
    seam_list_p.add_argument("--json", action="store_true", default=False)

    seam_edit_p = seam_sub.add_parser("edit", help="Edit an existing seam in place.")
    seam_edit_p.add_argument("seam_id", help="Seam ID or 'last'.")
    seam_edit_p.add_argument("summary", nargs="?", default=None, help="Updated summary (or '-' for stdin).")
    seam_edit_p.add_argument("--tag", help="Optional updated tag.")
    seam_edit_p.add_argument("--project", help="Move seam to project (name, slug, or ID; pass '' to unlink).")
    seam_edit_p.add_argument("--task", help="Link or update task ID (pass '' to unlink).")
    seam_edit_p.add_argument("--commit", help="Update commit SHA.")
    seam_edit_p.add_argument(
        "--bind-repo",
        dest="bind_repo",
        action="store_true",
        default=False,
        help="Also bind the seam's repository onto the target project record.",
    )
    seam_edit_p.add_argument(
        "--at",
        "--date",
        "--created-at",
        dest="created_at",
        help="Updated timestamp (YYYY-MM-DD or ISO-8601).",
    )
    seam_edit_p.add_argument(
        "--historical",
        "--backfill",
        dest="historical",
        action="store_true",
        default=None,
        help="Mark seam as historical/backlogged.",
    )
    seam_edit_p.add_argument(
        "--live",
        "--no-historical",
        dest="historical",
        action="store_false",
        help="Clear historical flag on seam.",
    )
    seam_edit_p.add_argument("--json", action="store_true", default=False)

    for retract_cmd in ("retract", "rm", "delete"):
        seam_retract_p = seam_sub.add_parser(retract_cmd, help="Soft-retract a seam by ID or 'last'.")
        seam_retract_p.add_argument("seam_id", help="Seam ID or 'last'.")
        seam_retract_p.add_argument("--json", action="store_true", default=False)

    seam_flush_p = seam_sub.add_parser("flush", help="Idempotently replay queued offline seams from .bridge/spool.jsonl.")
    seam_flush_p.add_argument("--json", action="store_true", default=False)

    # 3. Decide Governance: list, show, propose, score, resolve, check
    decide_parser = subparsers.add_parser("decide", help="1-Click Decisions governance (list, show, propose, score, resolve, check).")
    decide_sub = decide_parser.add_subparsers(dest="decide_action")

    dec_list_p = decide_sub.add_parser("list", help="List workspace decisions.")
    dec_list_p.add_argument("--status", help="Filter by status (OPEN, DECIDED).")
    dec_list_p.add_argument("--urgency", help="Filter by urgency (CRITICAL, HIGH, STANDARD, LOW).")
    dec_list_p.add_argument("--task", help="Filter by blockedTaskId.")
    dec_list_p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Max decisions, 1-100 (default 50, the server's default); larger values are clamped to 100, the server's cap. A note says when more exist.",
    )
    dec_list_p.add_argument("--json", action="store_true", default=False)

    dec_show_p = decide_sub.add_parser("show", help="Show details and rankings for a decision.")
    dec_show_p.add_argument("decision_id", help="Decision ID.")
    dec_show_p.add_argument("--json", action="store_true", default=False)

    dec_prop_p = decide_sub.add_parser("propose", help="Escalate an architectural trade-off as a 1-Click Decision Card.")
    dec_prop_p.add_argument("--title", required=True, help="Decision title.")
    dec_prop_p.add_argument("--context", required=True, help="Trade-off context summary.")
    dec_prop_p.add_argument("--urgency", default="STANDARD", help="Urgency (CRITICAL, HIGH, STANDARD, LOW).")
    dec_prop_p.add_argument("--options", help="Comma-separated option labels or JSON array.")
    dec_prop_p.add_argument("--criteria", help="Comma-separated 'Name:Weight' pairs or JSON array.")
    dec_prop_p.add_argument(
        "--to",
        "--recipients",
        dest="to",
        help="Comma-separated recipient handles/emails (e.g. 'alice,bob') to receive 1-Click Magic Links.",
    )
    dec_prop_p.add_argument(
        "--mode",
        choices=["blocking", "advisory", "BLOCKING", "ADVISORY"],
        default="blocking",
        help="Delivery mode: 'blocking' (blocks task until resolved) or 'advisory' (Default-Unless-Vetoed — notifies recipients without blocking).",
    )
    dec_prop_p.add_argument(
        "--advisory",
        action="store_true",
        default=False,
        help="Shorthand for --mode advisory (Default-Unless-Vetoed).",
    )
    dec_prop_p.add_argument("--scores", help="JSON array or comma-separated 'optIdx:critIdx:score[:rationale]' initial matrix scores.")
    dec_prop_p.add_argument(
        "--flow",
        "--flows",
        dest="flow",
        help=(
            "Impact flow, sent as a Mermaid diagram: pipe-separated 'id:label[:kind]' steps (drawn in order), "
            "or a JSON array of {title, mermaidSource} or {title, nodes:[{id,label}], edges:[{from,to,label}]}."
        ),
    )
    dec_prop_p.add_argument("--confidence", help="AI confidence score (0-100) or level (high, medium, low).")
    dec_prop_p.add_argument("--confidence-reason", dest="confidence_reason", help="Why AI holds that confidence level.")
    dec_prop_p.add_argument("--caveat", "--caveats", action="append", dest="caveats", help="AI caveat or risk note (repeatable or pipe-separated / JSON array).")
    dec_prop_p.add_argument("--additional-info", "--notes", dest="additional_info", help="Extra background context or plain-English notes for reviewers.")
    dec_prop_p.add_argument("--task", help="Blocked task ID (defaults to current branch task).")
    dec_prop_p.add_argument("--job", help="Source agent job ID.")
    dec_prop_p.add_argument("--json", action="store_true", default=False)

    dec_score_p = decide_sub.add_parser("score", help="Score an option against a criterion (1-10).")
    dec_score_p.add_argument("decision_id", help="Decision ID.")
    dec_score_p.add_argument("--option", required=True, help="Option ID or 0-based index.")
    dec_score_p.add_argument("--criterion", required=True, help="Criterion ID or 0-based index.")
    dec_score_p.add_argument("--score", type=int, required=True, help="Score from 1 to 10.")
    dec_score_p.add_argument("--rationale", help="Score rationale.")
    dec_score_p.add_argument("--weight", type=int, help="Optional criterion weight update (1-10).")
    dec_score_p.add_argument("--json", action="store_true", default=False)

    dec_res_p = decide_sub.add_parser("resolve", help="Endorse an option and mark decision DECIDED.")
    dec_res_p.add_argument("decision_id", help="Decision ID.")
    dec_res_p.add_argument("--option", required=True, help="Chosen Option ID.")
    dec_res_p.add_argument("--rationale", help="Decision rationale.")
    dec_res_p.add_argument("--json", action="store_true", default=False)

    for edit_cmd in ("edit", "update"):
        dec_edit_p = decide_sub.add_parser(edit_cmd, help="Edit an existing decision's title, context, options (with pros/cons), criteria, or scores in place.")
        dec_edit_p.add_argument("decision_id", help="Decision ID.")
        dec_edit_p.add_argument("--title", help="Updated decision title.")
        dec_edit_p.add_argument("--context", help="Updated trade-off context summary.")
        dec_edit_p.add_argument("--urgency", help="Updated urgency (CRITICAL, HIGH, STANDARD, LOW).")
        dec_edit_p.add_argument("--options", help="Updated options (comma-separated labels or JSON array with pros/cons).")
        dec_edit_p.add_argument("--criteria", help="Updated criteria ('Name:Weight' pairs or JSON array).")
        dec_edit_p.add_argument("--scores", help="Updated matrix scores ('optIdx:critIdx:score[:rationale]' or JSON array).")
        dec_edit_p.add_argument("--confidence", help="AI confidence score (0-100) or level (high, medium, low).")
        dec_edit_p.add_argument("--confidence-reason", dest="confidence_reason", help="Why AI holds that confidence level.")
        dec_edit_p.add_argument("--caveat", "--caveats", action="append", dest="caveats", help="AI caveat or risk note (repeatable or pipe-separated / JSON array).")
        dec_edit_p.add_argument("--append-caveats", dest="append_caveats", action="store_true", default=False, help="Append caveats instead of replacing existing ones.")
        dec_edit_p.add_argument("--additional-info", "--notes", dest="additional_info", help="Extra background context or plain-English notes.")
        dec_edit_p.add_argument("--append-info", dest="append_info", action="store_true", default=False, help="Append additional info instead of replacing existing notes.")
        dec_edit_p.add_argument("--json", action="store_true", default=False)

    for ann_cmd in ("annotate", "enrich", "note"):
        dec_ann_p = decide_sub.add_parser(ann_cmd, help="Attach or append AI confidence, caveats, and additional notes to a decision.")
        dec_ann_p.add_argument("decision_id", help="Decision ID.")
        dec_ann_p.add_argument("--confidence", help="AI confidence score (0-100) or level (high, medium, low).")
        dec_ann_p.add_argument("--confidence-reason", dest="confidence_reason", help="Why AI holds that confidence level.")
        dec_ann_p.add_argument("--caveat", "--caveats", action="append", dest="caveats", help="AI caveat or risk note (repeatable or pipe-separated / JSON array).")
        dec_ann_p.add_argument("--replace-caveats", dest="replace_caveats", action="store_true", default=False, help="Replace existing caveats instead of appending.")
        dec_ann_p.add_argument("--additional-info", "--notes", dest="additional_info", help="Extra background context or plain-English notes.")
        dec_ann_p.add_argument("--replace-info", dest="replace_info", action="store_true", default=False, help="Replace existing extra notes instead of appending.")
        dec_ann_p.add_argument("--json", action="store_true", default=False)

    for retract_cmd in ("retract", "rm", "delete"):
        dec_ret_p = decide_sub.add_parser(retract_cmd, help="Retract (archive) or delete a decision so it does not clutter /decide.")
        dec_ret_p.add_argument("decision_id", help="Decision ID.")
        dec_ret_p.add_argument("--hard", action="store_true", default=False, help="Permanently delete the decision record.")
        dec_ret_p.add_argument("--rationale", help="Optional retraction reason.")
        dec_ret_p.add_argument("--json", action="store_true", default=False)

    dec_chk_p = decide_sub.add_parser("check", help="Check if active task has an open blocking decision (exits 2 if blocked).")
    dec_chk_p.add_argument("--task", help="Task ID override.")
    dec_chk_p.add_argument("--json", action="store_true", default=False)

    # 4. Tasks & Agent Jobs
    tasks_parser = subparsers.add_parser("tasks", help="List, create, start (issue-driven branching), or verify tasks.")
    tasks_sub = tasks_parser.add_subparsers(dest="tasks_action")

    t_list_p = tasks_sub.add_parser("list", help="List workspace tasks.")
    t_list_p.add_argument("--status", help="Filter by status (TODO, IN_PROGRESS, BLOCKED_ON_DECISION, DONE).")
    t_list_p.add_argument("--json", action="store_true", default=False)

    t_create_p = tasks_sub.add_parser("create", help="Create a new WorkspaceTask in Bridge.")
    t_create_p.add_argument("title", nargs="?", help="Task title (or --title / '-' for stdin).")
    t_create_p.add_argument("--title", dest="title_flag", help="Explicit task title flag.")
    t_create_p.add_argument("--description", default="", help="Task description.")
    t_create_p.add_argument(
        "--source",
        "--provider",
        dest="source",
        default="NATIVE",
        help="External source (NATIVE, GITHUB_ISSUES, LINEAR, JIRA, ASANA, MONDAY, NOTION).",
    )
    t_create_p.add_argument("--external-id", help="Optional external tracker ID.")
    t_create_p.add_argument("--external-url", help="Optional external tracker URL.")
    t_create_p.add_argument("--tier", default="UNVERIFIED", help="Initial verification tier.")
    t_create_p.add_argument("--proof", help="Optional verification proof note.")
    t_create_p.add_argument("--parent", dest="parent_id", default=None, help="Parent task ID or external tracker reference.")
    t_create_p.add_argument("--project", help="Project name, slug, or ID (defaults to the project in .bridge/bridge.json).")
    t_create_p.add_argument("--assignee", help="Teammate alias, email, or 'me' (resolved through the org roster).")
    t_create_p.add_argument("--json", action="store_true", default=False)

    t_start_p = tasks_sub.add_parser("start", help="Checkout feat/<taskId>-<slug> and bind branch -> taskId in .bridge/state.json.")
    t_start_p.add_argument("task_id", help="Task ID.")
    t_start_p.add_argument("--slug", help="Branch slug suffix.")
    t_start_p.add_argument("--branch", help="Explicit branch name.")
    t_start_p.add_argument("--job", help="Associated agent job ID.")
    t_start_p.add_argument("--worktree", action="store_true", help="Create isolated git worktree.")
    t_start_p.add_argument("--no-checkout", action="store_true", help="Bind state without git checkout.")
    t_start_p.add_argument(
        "--no-capsule",
        action="store_true",
        default=False,
        help="Skip fetching and printing Capsule v2 summary on task start.",
    )
    t_start_p.add_argument(
        "--reopen",
        action="store_true",
        help="Mark a DONE or verified task IN_PROGRESS again (by default a finished task is not reopened).",
    )
    t_start_p.add_argument("--json", action="store_true", default=False)

    t_verify_p = tasks_sub.add_parser("verify", help="Ingest bounded <=280 char verification fact for two-sided task reconciliation.")
    t_verify_p.add_argument("task_id", help="Task ID.")
    t_verify_p.add_argument("statement", help="Verification statement (or '-' for stdin).")
    t_verify_p.add_argument("--kind", default="OUTCOME", help="Fact kind (OUTCOME, DECISION, COMMITMENT, BLOCKER, ACCOMPLISHMENT).")
    t_verify_p.add_argument("--confidence", type=int, default=90, help="Confidence (1-100).")
    t_verify_p.add_argument("--json", action="store_true", default=False)

    t_update_p = tasks_sub.add_parser("update", help="Update task status, parent link (--parent), or rationale.")
    t_update_p.add_argument("task_id", help="Task ID.")
    t_update_p.add_argument("--status", help="New status (BACKLOG, TODO, IN_PROGRESS, BLOCKED_ON_DECISION, DONE, CANCELED).")
    t_update_p.add_argument("--parent", dest="parent_id", default=None, help="Parent task ID or external tracker reference.")
    t_update_p.add_argument(
        "--reason",
        help=(
            "Update note, added to the task's context notes. On a task that is (or is being set) "
            "BLOCKED_ON_DECISION it also becomes the block's rationale. An empty --reason \"\" sends "
            "nothing: it never clears a saved rationale."
        ),
    )
    t_update_p.add_argument("--tier", help="Verification tier override.")
    t_update_p.add_argument("--json", action="store_true", default=False)

    t_cancel_p = tasks_sub.add_parser("cancel", help="Cancel one or more duplicate/superseded tasks.")
    t_cancel_p.add_argument("task_ids", nargs="+", help="One or more Task IDs to cancel.")
    t_cancel_p.add_argument("--reason", default="Superseded / duplicate task canceled via Bridge CLI", help="Cancellation reason.")
    t_cancel_p.add_argument("--json", action="store_true", default=False)

    t_capsule_p = tasks_sub.add_parser("capsule", help="Compile or fetch a grounded Execution Context Capsule for a task.")
    t_capsule_p.add_argument("task_id", nargs="?", help="Task ID, external ID, or search phrase (defaults to bound branch taskId).")
    t_capsule_p.add_argument("--recompile", action="store_true", default=False, help="Force POST /api/v1/fleet/capsules recompile.")
    t_capsule_p.add_argument("--compile-all", action="store_true", help="Compile capsules for all open non-archived workspace tasks.")
    t_capsule_p.add_argument("--frozen-globs", "--globs", dest="frozen_globs", help="Optional comma-separated frozen file globs.")
    t_capsule_p.add_argument("--verify-cmd", help="Optional verification command override.")
    t_capsule_p.add_argument("--json", action="store_true", default=False)

    cap_p = subparsers.add_parser(
        "capsule",
        help="Fetch or recompile a grounded Execution Context Capsule v2 for a task (by ID or search phrase).",
    )
    cap_p.add_argument("task_id", nargs="?", help="Task ID, external ID, or search phrase (defaults to bound branch taskId).")
    cap_p.add_argument("--recompile", action="store_true", default=False, help="Force POST /api/v1/fleet/capsules recompile.")
    cap_p.add_argument("--compile-all", action="store_true", help="Compile capsules for all open non-archived workspace tasks.")
    cap_p.add_argument("--frozen-globs", "--globs", dest="frozen_globs", help="Optional comma-separated frozen file globs.")
    cap_p.add_argument("--verify-cmd", help="Optional verification command override.")
    cap_p.add_argument("--json", action="store_true", default=False)
    cap_p.set_defaults(prefer_get=True)

    jobs_parser = subparsers.add_parser("jobs", help="List, dispatch, claim, or complete dispatched agent jobs.")
    jobs_sub = jobs_parser.add_subparsers(dest="jobs_action")

    j_list_p = jobs_sub.add_parser("list", help="List agent jobs.")
    j_list_p.add_argument("--status", help="Filter by status (QUEUED, CLAIMED, COMPLETED, BLOCKED_ON_DECISION).")
    j_list_p.add_argument("--task", help="Filter by task ID.")
    j_list_p.add_argument("--json", action="store_true", default=False)

    j_disp_p = jobs_sub.add_parser("dispatch", help="Create a ContextCapsule and dispatch a queued AgentJob.")
    j_disp_p.add_argument("task_id", nargs="?", help="Task ID (or --task / bound branch taskId).")
    j_disp_p.add_argument("--task", dest="task_flag", help="Explicit task ID flag.")
    j_disp_p.add_argument("--goal", "--prompt", dest="goal", help="Capsule goal summary.")
    j_disp_p.add_argument("--capsule", help="Existing ContextCapsule ID (if already created).")
    j_disp_p.add_argument("--frozen-globs", "--globs", dest="frozen_globs", default="prisma/migrations/**", help="Comma-separated frozen file globs.")
    j_disp_p.add_argument("--verify-cmd", default="npm test", help="Verification command for the capsule.")
    j_disp_p.add_argument("--harness", default="claude-code", help="Target agent harness (claude-code, cursor, antigravity, codex).")
    j_disp_p.add_argument("--markdown", help="Optional compiled markdown override.")
    j_disp_p.add_argument("--json", action="store_true", default=False)

    j_claim_p = jobs_sub.add_parser("claim", help="Atomically claim a dispatched agent job (exits 2 on 409 conflict).")
    j_claim_p.add_argument("job_id", help="Job ID.")
    j_claim_p.add_argument("--globs", default="src/**", help="Comma-separated scope globs.")
    j_claim_p.add_argument("--ttl", type=int, help="Lease TTL in minutes.")
    j_claim_p.add_argument("--branch", help="Worktree branch name.")
    j_claim_p.add_argument("--agent", help="Agent ID override.")
    j_claim_p.add_argument("--json", action="store_true", default=False)

    j_comp_p = jobs_sub.add_parser("complete", help="Mark a claimed agent job completed.")
    j_comp_p.add_argument("job_id", nargs="?", help="Job ID (defaults to bound branch jobId).")
    j_comp_p.add_argument("--pr", help="Pull request URL.")
    j_comp_p.add_argument("--commit", help="Commit SHA.")
    j_comp_p.add_argument("--files", help="Comma-separated modified files.")
    j_comp_p.add_argument("--notes", help="Completion notes.")
    j_comp_p.add_argument("--failed", action="store_true", help="Mark verification as failed.")
    j_comp_p.add_argument("--json", action="store_true", default=False)

    # 5. Concurrency: claim, release, claims (leases), worktree
    claim_p = subparsers.add_parser("claim", help="Claim file/directory globs across worktrees (exits 2 on overlap conflict).")
    claim_p.add_argument("globs", nargs="+", help="One or more glob patterns (e.g. 'src/auth/*').")
    claim_p.add_argument("--ttl", default="30m", help="Lease duration (e.g. 30m, 1800s).")
    claim_p.add_argument("--reason", help="Reason for claiming scope.")
    claim_p.add_argument("--branch", help="Branch override.")
    claim_p.add_argument("--repo", default=argparse.SUPPRESS, help="Repository override.")
    claim_p.add_argument("--agent", help="Agent ID override.")
    claim_p.add_argument("--json", action="store_true", default=False)

    release_p = subparsers.add_parser("release", help="Release active scope claims.")
    release_p.add_argument("--lease-id", help="Specific lease ID to release.")
    release_p.add_argument("--all", action="store_true", help="Release all of this agent's claims.")
    release_p.add_argument("--everyone", action="store_true", help="Release every agent's claims in this repository.")
    release_p.add_argument("--repo", default=argparse.SUPPRESS, help="Repository override.")
    release_p.add_argument("--agent", help="Agent ID override.")
    release_p.add_argument("--json", action="store_true", default=False)

    for claims_cmd in ("claims", "leases"):
        claims_p = subparsers.add_parser(claims_cmd, help="List active scope claims.")
        claims_p.add_argument("--repo", default=argparse.SUPPRESS, help="Filter by repository.")
        claims_p.add_argument("--json", action="store_true", default=False)

    wt_parser = subparsers.add_parser("worktree", help="Manage isolated Git worktrees (list, create, rm).")
    wt_sub = wt_parser.add_subparsers(dest="worktree_action")
    wt_list = wt_sub.add_parser("list", help="List Git worktrees.")
    wt_list.add_argument("--json", action="store_true", default=False)
    wt_create = wt_sub.add_parser("create", help="Create isolated worktree in .worktrees/<slug>.")
    wt_create.add_argument("slug", help="Worktree slug.")
    wt_create.add_argument("--branch", help="Branch name.")
    wt_create.add_argument("--json", action="store_true", default=False)
    for rm_cmd in ("rm", "remove"):
        wt_rm = wt_sub.add_parser(rm_cmd, help="Remove isolated worktree.")
        wt_rm.add_argument("slug", help="Worktree slug.")
        wt_rm.add_argument("--json", action="store_true", default=False)

    # 6. Working Memory: scratchpad (read/write), handoff
    sp_parser = subparsers.add_parser("scratchpad", help="Read or write working-memory scratchpad notes.")
    sp_sub = sp_parser.add_subparsers(dest="scratchpad_action")

    sp_read = sp_sub.add_parser("read", help="Read working-memory scratchpad notes.")
    sp_read.add_argument("--topic", help="Filter by topic.")
    sp_read.add_argument("--repo", default=argparse.SUPPRESS, help="Filter by repository.")
    sp_read.add_argument("--limit", type=int, default=20)
    sp_read.add_argument("--json", action="store_true", default=False)

    sp_write = sp_sub.add_parser("write", help="Upsert a working-memory scratchpad note.")
    sp_write.add_argument("topic", help="Note topic.")
    sp_write.add_argument("body", nargs="?", help="Markdown body (or '-' for stdin, or use --file).")
    sp_write.add_argument("--file", help="Read markdown body from file path (avoids shell backtick expansion).")
    sp_write.add_argument("--repo", default=argparse.SUPPRESS, help="Repository override.")
    sp_write.add_argument("--branch", help="Branch override.")
    sp_write.add_argument("--json", action="store_true", default=False)

    mem_parser = subparsers.add_parser("memory", help="List or pin playbooks, setup guides, and topology chunks into Company Memory (/knowledge).")
    mem_sub = mem_parser.add_subparsers(dest="memory_action")

    mem_list = mem_sub.add_parser("list", help="List Company Memory pins, automations, and source scopes.")
    mem_list.add_argument("--json", action="store_true", default=False)

    mem_pin = mem_sub.add_parser("pin", help="Publish a rich Markdown guide/playbook and KnowledgeChunk to Company Memory (/knowledge).")
    mem_pin.add_argument("title", help="Resource / playbook title.")
    mem_pin.add_argument("body", nargs="?", help="Markdown body (or '-' for stdin, or use --file).")
    mem_pin.add_argument("--body", dest="body_flag", help="Explicit markdown body flag.")
    mem_pin.add_argument("--file", help="Read markdown body from file path.")
    mem_pin.add_argument("--url", dest="pin_url", help="Canonical deep-link URL.")
    mem_pin.add_argument("--provider", default="bridge", help="Connector/provider slug (e.g. github, linear, zoom).")
    mem_pin.add_argument("--type", dest="resource_type", default="PLAYBOOK", help="Resource type (PLAYBOOK, RUNBOOK, DOC, SCHEMA).")
    mem_pin.add_argument(
        "--pillar",
        default="PROCEDURAL_GUARDRAIL",
        choices=["UNSTRUCTURED_EPISODIC", "STRUCTURED_TOPOLOGY", "PROCEDURAL_GUARDRAIL"],
        help="Knowledge Graph pillar.",
    )
    mem_pin.add_argument("--json", action="store_true", default=False)

    handoff_p = subparsers.add_parser("handoff", help="Log a turn-closure HANDOFF seam and update scratchpad.")
    handoff_p.add_argument("summary", help="Handoff summary (or '-' for stdin).")
    handoff_p.add_argument("--topic", help="Optional scratchpad topic.")
    handoff_p.add_argument("--task", help="Optional task ID.")
    handoff_p.add_argument("--branch", help="Optional branch override.")
    handoff_p.add_argument("--repo", default=argparse.SUPPRESS, help="Optional repository override.")
    handoff_p.add_argument("--json", action="store_true", default=False)

    # 7. Local Safety & Unattended AFK Guard: savepoint, undo, rollback, freeze, unfreeze, guard
    for sp_cmd in ("savepoint", "snapshot"):
        savepoint_p = subparsers.add_parser(sp_cmd, help="Create, list, or prune off-branch Git / workspace savepoints.")
        savepoint_sub = savepoint_p.add_subparsers(dest="savepoint_action")
        sp_create = savepoint_sub.add_parser("create", help="Capture an off-branch savepoint.")
        sp_create.add_argument("--label", "-m", default="manual", help="Savepoint label.")
        sp_create.add_argument("--json", action="store_true", default=False)
        sp_list = savepoint_sub.add_parser("list", help="List recorded savepoints.")
        sp_list.add_argument("--json", action="store_true", default=False)
        for prune_cmd in ("prune", "gc", "clean"):
            sp_prune = savepoint_sub.add_parser(
                prune_cmd,
                help="Prune evicted savepoints, orphaned Git snapshot refs, cache blobs, and legacy .bridge/snapshots folders.",
            )
            sp_prune.add_argument("--keep", type=int, default=None, help="Retain at most N recent savepoints (default: 25).")
            sp_prune.add_argument("--all", action="store_true", default=False, help="Delete all local savepoints and run aggressive Git GC.")
            sp_prune.add_argument("--scan", default=None, help="Scan a parent directory (e.g. ~/Documents/Code) and prune all child workspaces.")
            sp_prune.add_argument("--json", action="store_true", default=False)
        sp_disable = savepoint_sub.add_parser(
            "disable",
            help="Disable automatic Bridge snapshots globally, per-project, or in project config.",
        )
        sp_disable.add_argument("path", nargs="?", help="Optional workspace path (defaults to current workspace).")
        sp_disable.add_argument("--global", dest="global_scope", action="store_true", default=False, help="Disable auto-snapshots globally in ~/.config/bridge/credentials.json.")
        sp_disable.add_argument("--project", action="store_true", default=False, help="Persist snapshots=false in .bridge/bridge.json.")
        sp_disable.add_argument("--prune", action="store_true", default=False, help="Also prune all existing snapshots and run Git GC.")
        sp_disable.add_argument("--json", action="store_true", default=False)
        sp_enable = savepoint_sub.add_parser(
            "enable",
            help="Re-enable automatic Bridge snapshots globally, per-project, or in project config.",
        )
        sp_enable.add_argument("path", nargs="?", help="Optional workspace path (defaults to current workspace).")
        sp_enable.add_argument("--global", dest="global_scope", action="store_true", default=False, help="Enable auto-snapshots globally in ~/.config/bridge/credentials.json.")
        sp_enable.add_argument("--project", action="store_true", default=False, help="Persist snapshots=true in .bridge/bridge.json.")
        sp_enable.add_argument("--json", action="store_true", default=False)
        sp_status = savepoint_sub.add_parser(
            "status",
            help="Show effective snapshot enablement, limits, and opt-out paths.",
        )
        sp_status.add_argument("--json", action="store_true", default=False)
        savepoint_p.add_argument("--label", "-m", default="manual", help="Savepoint label when called directly.")
        savepoint_p.add_argument("--json", action="store_true", default=False)

    disable_p = subparsers.add_parser(
        "disable",
        help="Disable Bridge guard, auto-snapshots, and status bar for this directory (or --project).",
    )
    disable_p.add_argument("path", nargs="?", help="Optional workspace path (defaults to current workspace).")
    disable_p.add_argument("--project", action="store_true", default=False, help="Write disabled=true to .bridge/bridge.json instead of ~/.config/bridge/credentials.json.")
    disable_p.add_argument("--list", action="store_true", default=False, help="List all disabled paths.")
    disable_p.add_argument("--prune", action="store_true", default=False, help="Also prune all existing snapshots and run Git GC.")
    disable_p.add_argument("--json", action="store_true", default=False)

    enable_p = subparsers.add_parser(
        "enable",
        help="Re-enable Bridge for a previously disabled directory or project.",
    )
    enable_p.add_argument("path", nargs="?", help="Optional workspace path (defaults to current workspace).")
    enable_p.add_argument("--project", action="store_true", default=False, help="Set disabled=false in .bridge/bridge.json.")
    enable_p.add_argument("--json", action="store_true", default=False)

    undo_p = subparsers.add_parser("undo", help="Rewind working tree & index to the most recent savepoint (rescuing untracked files).")
    undo_p.add_argument("--dry-run", action="store_true", default=False, help="Preview files to restore/rescue without modifying the workspace.")
    undo_p.add_argument("--force", action="store_true", default=False, help="Restore even if HEAD moved since the savepoint.")
    undo_p.add_argument("--json", action="store_true", default=False)

    rollback_p = subparsers.add_parser("rollback", help="Restore working tree & index to a specific savepoint ID or label.")
    rollback_p.add_argument("snapshot_id", help="Savepoint ID (e.g. snap_...) or label.")
    rollback_p.add_argument("--dry-run", action="store_true", default=False, help="Preview files to restore/rescue without modifying the workspace.")
    rollback_p.add_argument("--force", action="store_true", default=False, help="Restore even if HEAD moved since the savepoint.")
    rollback_p.add_argument("--json", action="store_true", default=False)

    freeze_p = subparsers.add_parser("freeze", help="Freeze file/directory globs (.bridge/frozen.json) so unattended runs cannot modify them.")
    freeze_p.add_argument("globs", nargs="*", help="One or more glob patterns to freeze (e.g. 'prisma/migrations/**').")
    freeze_p.add_argument("--list", action="store_true", default=False, help="List currently frozen globs.")
    freeze_p.add_argument("--json", action="store_true", default=False)

    unfreeze_p = subparsers.add_parser("unfreeze", help="Unfreeze specific file/directory globs or --all.")
    unfreeze_p.add_argument("globs", nargs="*", help="Glob patterns to unfreeze.")
    unfreeze_p.add_argument("--all", action="store_true", default=False, help="Remove all frozen glob patterns.")
    unfreeze_p.add_argument("--json", action="store_true", default=False)

    for g_cmd in ("guard", "hook"):
        guard_p = subparsers.add_parser(
            g_cmd,
            help="PreToolUse outbound safety guard and PostToolUse inbound prompt-injection guard (--post).",
        )
        guard_p.add_argument("hook_target", nargs="?", help="Optional hook target or 'audit' to inspect guard-audit.jsonl.")
        guard_p.add_argument("--tool", help="Tool name override (e.g. Edit, Write, Bash).")
        guard_p.add_argument("--file", help="Target file path override.")
        guard_p.add_argument("--command", dest="command_str", help="Shell command string override.")
        guard_p.add_argument("--post", action="store_true", default=False, help="Run PostToolUse / PreInvocation inbound prompt-injection guard.")
        guard_p.add_argument("--mode", choices=["warn", "quarantine", "audit-only"], default=None, help="PostToolUse guard mode override.")
        guard_p.add_argument("--audit", action="store_true", default=False, help="Inspect recent local .bridge/guard-audit.jsonl entries.")
        guard_p.add_argument("--limit", type=int, default=20, help="Maximum audit entries to show with --audit (default: 20).")
        guard_p.add_argument("--json", action="store_true", default=False)

    # 8. MCP Server
    mcp_p = subparsers.add_parser("mcp", help="Run the stdio JSON-RPC 2.0 MCP server.")
    mcp_p.add_argument("--json", action="store_true", default=False)

    return parser


# Hooks, the status bar, the MCP server and the update commands never block on a synchronous
# update; a refused write there just fails with CLIENT_UPGRADE_REQUIRED (exit 3).
NO_SYNC_UPDATE_COMMANDS = frozenset(
    {None, "guard", "hook", "status-bar", "statusbar", "banner", "self-update", "version", "mcp", "setup"}
)


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    stdin_stream: Any = None,
    stdout_stream: Any = None,
    transport: Any = None,
) -> int:
    """Execute a Bridge CLI command and return its semantic exit code (0-4)."""
    parser = build_parser()
    args_list = list(argv) if argv is not None else sys.argv[1:]
    force_json = "--json" in args_list

    # Strip --json, --internal/--agency, and hoist --org / --agency-org / --user / --cwd from subparser positions
    explicit_org: str | None = None
    explicit_agency_org: str | None = None
    explicit_user: str | None = None
    explicit_cwd: str | None = None
    force_internal = False
    cleaned_args: list[str] = []
    idx = 0
    while idx < len(args_list):
        token = args_list[idx]
        if token == "--json":
            idx += 1
            continue
        if token in ("--internal", "--agency"):
            force_internal = True
            idx += 1
            continue
        if token == "--org" and idx + 1 < len(args_list):
            explicit_org = args_list[idx + 1]
            idx += 2
            continue
        if token.startswith("--org="):
            explicit_org = token.split("=", 1)[1]
            idx += 1
            continue
        if token == "--agency-org" and idx + 1 < len(args_list):
            explicit_agency_org = args_list[idx + 1]
            idx += 2
            continue
        if token.startswith("--agency-org="):
            explicit_agency_org = token.split("=", 1)[1]
            idx += 1
            continue
        if token == "--user" and idx + 1 < len(args_list):
            explicit_user = args_list[idx + 1]
            idx += 2
            continue
        if token.startswith("--user="):
            explicit_user = token.split("=", 1)[1]
            idx += 1
            continue
        if token == "--cwd" and idx + 1 < len(args_list):
            explicit_cwd = args_list[idx + 1]
            idx += 2
            continue
        if token.startswith("--cwd="):
            explicit_cwd = token.split("=", 1)[1]
            idx += 1
            continue
        if token == "#" and (
            idx == 0
            or args_list[idx - 1]
            not in (
                "--summary",
                "--title",
                "--body",
                "--context",
                "--reason",
                "--rationale",
                "-m",
                "--at",
                "--date",
                "--created-at",
            )
        ):
            # Tolerate unquoted trailing '# comment' tokens pasted into interactive zsh (NO_INTERACTIVE_COMMENTS)
            break
        cleaned_args.append(token)
        idx += 1

    if not cleaned_args:
        parser.print_help(file=stdout_stream or sys.stdout)
        return EXIT_ERROR

    usage_err = io.StringIO()
    try:
        with contextlib.redirect_stderr(usage_err):
            args = parser.parse_args(cleaned_args)
    except SystemExit as exc:
        err_text = usage_err.getvalue()
        if err_text:
            sys.stderr.write(err_text)
        if exc.code in (0, None):
            return EXIT_OK
        # argparse exits 2 on a usage error, but exit 2 means "a lease or decision blocks you,
        # stop". A mistyped flag is an ordinary error: exit 1, with JSON for agents.
        lines = [line for line in err_text.strip().splitlines() if line.strip()]
        message = lines[-1] if lines else "Invalid command line."
        if ": error: " in message:
            message = message.split(": error: ", 1)[1]
        emit_output(
            {"ok": False, "error": "USAGE_ERROR", "message": message, "usage": "\n".join(lines[:-1]) or None},
            f"Error: USAGE_ERROR: {message}",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    args.json = force_json
    args.internal = force_internal or bool(getattr(args, "internal", False))
    if explicit_org is not None:
        args.org = explicit_org
    if explicit_agency_org is not None:
        args.agency_org = explicit_agency_org
    if explicit_user is not None:
        args.global_user = explicit_user
    effective_cwd = Path(explicit_cwd).resolve() if explicit_cwd else cwd

    config = resolve_config(
        cwd=effective_cwd,
        env=env,
        explicit_org=getattr(args, "org", None),
        explicit_agency_org=getattr(args, "agency_org", None),
        explicit_url=getattr(args, "url", None),
        explicit_repo=getattr(args, "repo", None),
        explicit_api_key=getattr(args, "global_api_key", None),
        explicit_user=getattr(args, "global_user", None),
    )
    if getattr(args, "internal", False):
        config = config.for_agency()
    runtime = detect_runtime_context(cwd=config.workspace_root, env=env, api_key=config.api_key)
    client = BridgeClient(config, agent_id=runtime["agentId"], transport=transport, env=env)

    cmd = getattr(args, "command", None)
    if cmd not in NO_SYNC_UPDATE_COMMANDS:
        # A write refused for an old version (below the cached minPluginVersion, or HTTP 426)
        # runs `brg self-update --yes` once and re-execs this same command line.
        client.upgrade_handler = make_upgrade_handler(config, args_list, environ=env)

    if cmd == "auth":
        sub = getattr(args, "auth_action", None) or "whoami"
        if sub == "login":
            return handle_auth_login(
                args,
                config,
                client,
                force_json=force_json,
                stdin_stream=stdin_stream,
                stdout_stream=stdout_stream,
            )
        if sub == "logout":
            return handle_auth_logout(
                args,
                config,
                force_json=force_json,
                stdout_stream=stdout_stream,
            )
        return handle_auth_whoami(
            args,
            config,
            client,
            force_json=force_json,
            stdout_stream=stdout_stream,
        )

    if cmd == "whoami":
        if (
            getattr(args, "identifier", None)
            and not getattr(args, "email", None)
            and not getattr(args, "name", None)
            and str(args.identifier).strip().lower() in USER_SHOW_WORDS
            and str(args.identifier).strip().lower() not in (config.team_roster or {})
        ):
            args.identifier = None
        if getattr(args, "identifier", None) or getattr(args, "email", None) or getattr(args, "roster", False) or getattr(args, "clear", False):
            return handle_user(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        return handle_auth_whoami(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "user":
        return handle_user(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd in ("init", "connect", "link", "link-project"):
        return handle_init(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd in ("projects", "project"):
        return handle_projects(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "status":
        return handle_status(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "version":
        return handle_version(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "self-update":
        return handle_self_update(
            args,
            config,
            force_json=force_json,
            stdin_stream=stdin_stream,
            stdout_stream=stdout_stream,
        )

    if cmd in ("status-bar", "statusbar", "banner"):
        return handle_status_bar(
            args,
            config,
            force_json=force_json,
            stdin_stream=stdin_stream,
            stdout_stream=stdout_stream,
        )

    if cmd == "context":
        return handle_context_pull(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "briefs":
        return handle_brief_latest(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "instructions":
        return handle_instructions(
            args,
            config,
            client,
            force_json=force_json,
            stdin_stream=stdin_stream,
            stdout_stream=stdout_stream,
        )

    if cmd == "setup":
        return handle_setup(args, config, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "seam":
        sub = getattr(args, "seam_action", None) or "list"
        if sub in ("win", "decision", "friction", "handoff"):
            args.tag = sub.upper()
            return handle_seam_log(
                args,
                config,
                client,
                force_json=force_json,
                stdin_stream=stdin_stream,
                stdout_stream=stdout_stream,
            )
        if sub == "list":
            return handle_seam_list(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "edit":
            return handle_seam_edit(
                args,
                config,
                client,
                force_json=force_json,
                stdin_stream=stdin_stream,
                stdout_stream=stdout_stream,
            )
        if sub in ("retract", "rm", "delete"):
            return handle_seam_retract(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "flush":
            return handle_seam_flush(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "decide":
        sub = getattr(args, "decide_action", None) or "list"
        if sub == "list":
            return handle_decide_list(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "show":
            return handle_decide_show(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "propose":
            return handle_decide_propose(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "score":
            return handle_decide_score(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "resolve":
            return handle_decide_resolve(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub in ("edit", "update"):
            return handle_decide_edit(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub in ("annotate", "enrich", "note"):
            return handle_decide_annotate(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub in ("retract", "rm", "delete"):
            return handle_decide_retract(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "check":
            return handle_decide_check(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "tasks":
        sub = getattr(args, "tasks_action", None) or "list"
        if sub == "list":
            return handle_tasks_list(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "create":
            if getattr(args, "title_flag", None) and not getattr(args, "title", None):
                args.title = args.title_flag
            return handle_tasks_create(
                args,
                config,
                client,
                force_json=force_json,
                stdin_stream=stdin_stream,
                stdout_stream=stdout_stream,
            )
        if sub == "start":
            return handle_tasks_start(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "verify":
            return handle_tasks_verify(
                args,
                config,
                client,
                force_json=force_json,
                stdin_stream=stdin_stream,
                stdout_stream=stdout_stream,
            )
        if sub == "update":
            return handle_tasks_update(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "cancel":
            return handle_tasks_cancel(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "capsule":
            return handle_tasks_capsule(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "capsule":
        return handle_tasks_capsule(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "jobs":
        sub = getattr(args, "jobs_action", None) or "list"
        if sub == "list":
            return handle_jobs_list(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "dispatch":
            if getattr(args, "task_flag", None) and not getattr(args, "task_id", None):
                args.task_id = args.task_flag
            return handle_jobs_dispatch(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "claim":
            return handle_jobs_claim(args, config, client, force_json=force_json, stdout_stream=stdout_stream)
        if sub == "complete":
            return handle_jobs_complete(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "claim":
        return handle_claim(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "release":
        return handle_release(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd in ("claims", "leases"):
        return handle_claims_list(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "worktree":
        return handle_worktree(args, config, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "scratchpad":
        sub = getattr(args, "scratchpad_action", None) or "read"
        if sub == "write":
            return handle_scratchpad_write(
                args,
                config,
                client,
                force_json=force_json,
                stdin_stream=stdin_stream,
                stdout_stream=stdout_stream,
            )
        return handle_scratchpad_read(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "memory":
        sub = getattr(args, "memory_action", None) or "list"
        if sub == "pin":
            if getattr(args, "body_flag", None) and not getattr(args, "body", None):
                args.body = args.body_flag
            return handle_memory_pin(
                args,
                config,
                client,
                force_json=force_json,
                stdin_stream=stdin_stream,
                stdout_stream=stdout_stream,
            )
        return handle_memory_list(args, config, client, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "handoff":
        return handle_handoff(
            args,
            config,
            client,
            force_json=force_json,
            stdin_stream=stdin_stream,
            stdout_stream=stdout_stream,
        )

    if cmd in ("savepoint", "snapshot"):
        return handle_savepoint(args, config, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "disable":
        return handle_disable(args, config, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "enable":
        return handle_enable(args, config, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "undo":
        return handle_undo(args, config, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "rollback":
        return handle_rollback(args, config, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "freeze":
        return handle_freeze(args, config, force_json=force_json, stdout_stream=stdout_stream)

    if cmd == "unfreeze":
        return handle_unfreeze(args, config, force_json=force_json, stdout_stream=stdout_stream)

    if cmd in ("guard", "hook"):
        return handle_guard(
            args,
            config,
            client=client,
            force_json=force_json,
            stdin_stream=stdin_stream,
            stdout_stream=stdout_stream,
        )

    if cmd == "mcp":
        # Re-resolved per request (see McpSession): the flags given here pin only what they name.
        session = McpSession(
            cwd=effective_cwd,
            env=env,
            explicit_url=getattr(args, "url", None),
            explicit_api_key=getattr(args, "global_api_key", None),
            explicit_org=getattr(args, "org", None),
            explicit_agency_org=getattr(args, "agency_org", None),
            explicit_repo=getattr(args, "repo", None),
            explicit_user=getattr(args, "global_user", None),
            transport=transport,
            internal=bool(getattr(args, "internal", False)),
        )
        return run_stdio_server(stdin_stream=stdin_stream, stdout_stream=stdout_stream, session=session)

    emit_output(
        {"ok": False, "error": "UNKNOWN_COMMAND", "command": cmd},
        f"Unknown command: {cmd}",
        force_json=force_json,
        stdout_stream=stdout_stream,
    )
    return EXIT_ERROR


def main() -> None:
    sys.exit(run_cli())


if __name__ == "__main__":
    main()

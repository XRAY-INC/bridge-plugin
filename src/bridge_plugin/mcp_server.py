"""Stdio JSON-RPC 2.0 MCP Server for Bridge: 3 Resources, 3 Prompts, and 8 Consolidated Tools (<1600 schema tokens)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping

from . import __version__
from .client import BridgeClient
from .commands.concurrency import (
    handle_claim,
    handle_claims_list,
    handle_release,
)
from .commands.context import (
    handle_brief_latest,
    handle_context_pull,
)
from .commands.decide import (
    DECIDE_LIST_DEFAULT,
    DECIDE_LIST_MAX,
    handle_decide_annotate,
    handle_decide_check,
    handle_decide_edit,
    handle_decide_list,
    handle_decide_propose,
    handle_decide_resolve,
    handle_decide_score,
    handle_decide_show,
)
from .commands.seam import (
    handle_seam_edit,
    handle_seam_list,
    handle_seam_log,
    handle_seam_retract,
)
from .commands.tasks import (
    handle_jobs_claim,
    handle_jobs_complete,
    handle_jobs_dispatch,
    handle_jobs_list,
    handle_tasks_capsule,
    handle_tasks_verify,
)
from .config import (
    BridgeConfig,
    get_branch_state,
    load_cached_custom_instructions,
    load_local_claims,
    resolve_config,
    save_cached_custom_instructions,
)
from .runtime import (
    EXIT_OK,
    detect_git_branch,
    detect_runtime_context,
)

SUPPORTED_MCP_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
MCP_PROTOCOL_VERSION = SUPPORTED_MCP_PROTOCOL_VERSIONS[0]

# ---------------------------------------------------------------------------
# 1. Three URI-Addressed MCP Resources
# ---------------------------------------------------------------------------

MCP_RESOURCES: list[dict[str, Any]] = [
    {
        "uri": "bridge://context",
        "name": "Bridge Workspace Context",
        "description": "Unified snapshot of repo binding, active branch task/job, scope leases, open decisions, and scratchpad notes.",
        "mimeType": "application/json",
    },
    {
        "uri": "bridge://decisions/open",
        "name": "Open 1-Click Decisions",
        "description": "Open decision cards with weighted criteria and option rankings.",
        "mimeType": "application/json",
    },
    {
        "uri": "bridge://tasks/active",
        "name": "Active Tasks & Queued Jobs",
        "description": "Active workspace tasks and queued agent execution capsules.",
        "mimeType": "application/json",
    },
]

# ---------------------------------------------------------------------------
# 2. Three Parameterized MCP Prompts
# ---------------------------------------------------------------------------

MCP_PROMPTS: list[dict[str, Any]] = [
    {
        "name": "bridge-session-brief",
        "description": "Hydrate an agent at session boot with Bridge repo context, branch state, claims, and open decisions.",
        "arguments": [
            {"name": "repository", "description": "Optional repository slug override", "required": False},
            {"name": "branch", "description": "Optional git branch override", "required": False},
        ],
    },
    {
        "name": "bridge-escalate-decision",
        "description": "Structured trade-off template for proposing a 1-Click Decision Card in Bridge.",
        "arguments": [
            {"name": "title", "description": "Short decision title", "required": True},
            {"name": "tradeoff", "description": "Core architectural or product trade-off summary", "required": True},
            {"name": "blocked_task_id", "description": "Optional task ID blocked by this decision", "required": False},
        ],
    },
    {
        "name": "bridge-turn-handoff",
        "description": "Structured turn-closure handoff template for releasing scope claims and updating the Bridge scratchpad.",
        "arguments": [
            {"name": "summary", "description": "Summary of what shipped or changed in this turn", "required": True},
            {"name": "next_steps", "description": "Open threads or next steps for the next agent/human", "required": False},
        ],
    },
]

# ---------------------------------------------------------------------------
# 3. Eight Consolidated Action Tools (< 1600 total schema tokens; every field a handler reads is declared,
#    old names are listed as deprecated in the descriptions, and only `action` defaults are spelled out
#    where the default writes: the handlers apply the rest)
# ---------------------------------------------------------------------------

_S: dict[str, Any] = {"type": "string"}
_B: dict[str, Any] = {"type": "boolean"}
_I: dict[str, Any] = {"type": "integer"}
# Every tool takes these: the folder (absolute, or relative to the project) and the org the call is
# for. Config, key and teammate are re-resolved from them on every call, so `brg init` or an
# identity switch after the session started takes effect at once.
_COMMON: dict[str, Any] = {"cwd": _S, "org": _S, "internal": _B}


def _ann(read_only: bool, destructive: bool, idempotent: bool, open_world: bool = True) -> dict[str, bool]:
    return {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": open_world,
    }


def _tool(
    name: str,
    description: str,
    props: dict[str, Any],
    *,
    annotations: dict[str, bool] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    tool_def: dict[str, Any] = {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": {**props, **_COMMON}, **extra},
    }
    if annotations is not None:
        tool_def["annotations"] = annotations
    return tool_def


MCP_TOOLS: list[dict[str, Any]] = [
    _tool(
        "bridge_context",
        "Status, branch, claims, user, scratchpad.",
        {
            "user": _S,
            "email": _S,
            "name": _S,
            "session": _B,
            "write_topic": _S,
            "write_body": _S,
            "repo": _S,
            "branch": _S,
        },
        annotations=_ann(False, False, True),
    ),
    _tool(
        "bridge_context_pull",
        "Pull 7d context: tasks, decisions, leases, seams, briefs.",
        {"days": _I, "team": _S, "repo": _S},
        annotations=_ann(True, False, True),
    ),
    _tool(
        "bridge_brief_latest",
        "ORG/TEAM briefs and 72h corrections.",
        {"team": _S, "kind": {"type": "string", "enum": ["DAILY_BRIEF", "ACCOMPLISHMENT_DIGEST", "TEAM_ROLLUP"]}},
        annotations=_ann(True, False, True),
    ),
    _tool(
        "bridge_seam",
        "Log/edit/retract/list seams (list is org-wide unless repo set).",
        {
            "action": {"type": "string", "enum": ["log", "edit", "retract", "list"], "default": "log"},
            "tag": {"type": "string", "enum": ["win", "decision", "friction", "handoff"]},
            "summary": _S,
            "seam_id": _S,
            "task_id": _S,
            "job_id": _S,
            "project": _S,
            "repo": _S,
            "branch": _S,
            "commit_sha": _S,
            "agent": _S,
            "confidence": _I,
            "user": _S,
            "created_at": _S,
            "historical": _B,
            "bind_repo": _B,
            "limit": _I,
        },
        annotations=_ann(False, True, False),
    ),
    _tool(
        "bridge_decide",
        "List/propose/edit/annotate/score/resolve/check decisions.",
        {
            "action": {"type": "string", "enum": ["list", "propose", "edit", "annotate", "score", "resolve", "status"]},
            "decision_id": _S,
            "title": _S,
            "context": _S,
            "urgency": {"type": "string", "enum": ["CRITICAL", "HIGH", "STANDARD", "LOW"]},
            "mode": {"type": "string", "enum": ["BLOCKING", "ADVISORY"]},
            "to": _S,
            "options": _S,
            "criteria": _S,
            "scores": _S,
            "flow": _S,
            "confidence": {"type": "string", "description": "0-100 or high|med|low (as string)"},
            "confidence_reason": _S,
            "caveats": {"type": "array", "items": _S, "description": "one caveat per item"},
            "append_caveats": _B,
            "replace_caveats": _B,
            "additional_info": _S,
            "append_info": _B,
            "replace_info": _B,
            "option": {"type": "string", "description": "id/index/label"},
            "criterion": {"type": "string", "description": "id/index/name"},
            "score": {"type": "integer", "minimum": 1, "maximum": 10},
            "weight": _I,
            "rationale": _S,
            "task_id": _S,
            "job_id": _S,
            "status": _S,
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        annotations=_ann(False, True, False),
    ),
    _tool(
        "bridge_scope",
        "Claim/release/list leases; freeze/savepoint/undo files.",
        {
            "action": {"type": "string", "enum": ["claim", "release", "list", "freeze", "unfreeze", "savepoint", "undo"]},
            "globs": {"type": "array", "items": _S},
            "ttl": _S,
            "reason": _S,
            "lease_id": _S,
            "all": _B,
            "branch": _S,
            "repo": _S,
            "agent": _S,
        },
        annotations=_ann(False, True, False),
    ),
    _tool(
        "bridge_job",
        "List/dispatch/claim/complete/compile agent jobs.",
        {
            "action": {"type": "string", "enum": ["list", "dispatch", "claim", "complete", "capsule"]},
            "job_id": _S,
            "task_id": _S,
            "status": _S,
            "globs": {"type": "string", "description": "comma-separated"},
            "ttl": _I,
            "branch": _S,
            "agent": _S,
            "goal": _S,
            "capsule_id": _S,
            "verify_cmd": _S,
            "harness": _S,
            "markdown": _S,
            "compile_all": _B,
            "recompile": _B,
            "search": _S,
            "pr_url": _S,
            "commit_sha": _S,
            "files": {"type": "string", "description": "comma-separated"},
            "notes": _S,
            "failed": _B,
        },
        annotations=_ann(False, True, False),
    ),
    _tool(
        "bridge_fact",
        "Ingest <=280-char task verification fact.",
        {
            "statement": _S,
            "task_id": _S,
            "kind": {"type": "string", "enum": ["OUTCOME", "DECISION", "COMMITMENT", "BLOCKER", "ACCOMPLISHMENT"]},
            "confidence": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        annotations=_ann(False, False, False),
        required=["statement"],
    ),
]

# Old argument names, still accepted and read by the handlers below, and named as deprecated in
# each tool's description (declaring them as properties would break the schema token budget).
# `agency` (old name of `internal`) works on every tool and is named once, on bridge_context.
_ALIASES: dict[str, tuple[str, ...]] = {
    "bridge_context_pull": ("repository",),
    "bridge_seam": ("at", "createdAt", "occurred_at"),
    "bridge_decide": ("advisory", "recipients", "flows", "append_additional_info"),
    "bridge_job": ("prompt", "title"),
}
_COMMON_ALIASES: tuple[str, ...] = ("agency",)


for _t in MCP_TOOLS:
    if _t["name"] in _ALIASES:
        _t["description"] += " Deprecated: " + ", ".join(_ALIASES[_t["name"]]) + "."
    elif _t["name"] == "bridge_context":
        _t["description"] += " Deprecated: agency (any tool)."

_TOOL_ARGS: dict[str, frozenset[str]] = {
    t["name"]: frozenset(t["inputSchema"]["properties"]) | frozenset(_ALIASES.get(t["name"], ())) | frozenset(_COMMON_ALIASES)
    for t in MCP_TOOLS
}

_TOOL_ACTIONS: dict[str, tuple[str, ...]] = {
    t["name"]: tuple(t["inputSchema"]["properties"]["action"]["enum"])
    for t in MCP_TOOLS
    if "action" in t["inputSchema"]["properties"]
}


class _StringBuffer:
    def __init__(self) -> None:
        self.parts: list[str] = []

    def write(self, text: str) -> None:
        self.parts.append(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def get_json(self) -> dict[str, Any]:
        raw = "".join(self.parts).strip()
        if not raw:
            return {"ok": True}
        try:
            return json.loads(raw)
        except Exception:
            return {"ok": False, "raw": raw}


def build_context_snapshot(config: BridgeConfig, client: BridgeClient) -> dict[str, Any]:
    """Assemble the unified bridge://context payload."""
    runtime = detect_runtime_context(cwd=config.workspace_root, env=config.env, api_key=config.api_key)
    branch = detect_git_branch(cwd=config.workspace_root, env=config.env)
    branch_state = get_branch_state(config, branch=branch)
    local_claims = load_local_claims(config)
    spool_entries = client.read_spool()

    open_decisions: list[Any] = []
    scratchpad_notes: list[Any] = []
    remote_leases: list[Any] = []
    custom_instructions: dict[str, Any] | None = load_cached_custom_instructions(config.workspace_root)

    if config.is_work_context and (config.is_authenticated or config.is_bound):
        dec_resp = _fetch_open_decisions(config, client)
        if dec_resp.ok and isinstance(dec_resp.data.get("decisions"), list):
            open_decisions = dec_resp.data["decisions"]

        sp_params = {"repository": config.repository} if config.repository else {}
        sp_resp = client.request("GET", "/api/v1/fleet/scratchpad", params=sp_params, require_auth=False)
        if sp_resp.ok and isinstance(sp_resp.data.get("notes"), list):
            scratchpad_notes = sp_resp.data["notes"]

        lease_resp = client.request("GET", "/api/v1/fleet/leases", params=sp_params, require_auth=False)
        if lease_resp.ok and isinstance(lease_resp.data.get("leases"), list):
            remote_leases = lease_resp.data["leases"]

        inst_params = {"organizationId": config.organization_id} if config.organization_id else {}
        inst_resp = client.request(
            "GET",
            "/api/v1/settings/custom-instructions",
            params=inst_params,
            require_auth=False,
        )
        if inst_resp.ok and isinstance(inst_resp.data, dict):
            raw_inst = (
                inst_resp.data.get("customInstructions")
                if isinstance(inst_resp.data.get("customInstructions"), dict)
                else (inst_resp.data if "markdown" in inst_resp.data else None)
            )
            if isinstance(raw_inst, dict):
                try:
                    save_cached_custom_instructions(config.workspace_root, raw_inst)
                except Exception:
                    pass
                custom_instructions = (
                    raw_inst
                    if raw_inst.get("enabled") and str(raw_inst.get("markdown") or "").strip()
                    else None
                )

    if isinstance(custom_instructions, dict) and (
        not custom_instructions.get("enabled") or not str(custom_instructions.get("markdown") or "").strip()
    ):
        custom_instructions = None

    return {
        "ok": True,
        "uri": "bridge://context",
        "workContext": config.is_work_context,
        "mode": "WORK" if config.is_work_context else "LOCAL",
        "organizationId": config.organization_id,
        "repository": config.repository,
        "projectName": config.project_name,
        "clientName": config.client_name,
        "userEmail": config.user_email,
        "userName": config.user_name,
        "userAlias": config.user_alias,
        "apiUrl": config.api_url,
        "authenticated": config.is_authenticated,
        "gitBranch": branch,
        "branchState": branch_state,
        "runtime": runtime,
        "activeClaims": local_claims or remote_leases,
        "openDecisions": open_decisions,
        "scratchpadNotes": scratchpad_notes,
        "customInstructions": custom_instructions,
        "offlineSpoolCount": len(spool_entries),
    }


# One default everywhere (see commands/decide.py): the CLI, this tool's list and the open-decision
# fetch all show DECIDE_LIST_DEFAULT cards, the server's own default page.
OPEN_DECISIONS_PAGE = DECIDE_LIST_DEFAULT
MCP_DECIDE_LIST_DEFAULT = DECIDE_LIST_DEFAULT


def _decision_outside_repository(decision: Any, repository: str) -> bool:
    """True when a card states a repository and it is not this one.

    The server's rule (GET /api/v1/decide): the card's effective project, its own or its blocked
    task's, has this repositoryFullName, or one ending in `/<repository>`. A card that carries no
    repository fields at all says nothing either way and is kept.
    """
    if not isinstance(decision, dict):
        return True
    project = decision.get("project")
    states_repo = "repositoryFullName" in decision or (
        isinstance(project, dict) and "repositoryFullName" in project
    ) or ("project" in decision and project is None)
    if not states_repo:
        return False
    project_repo = project.get("repositoryFullName") if isinstance(project, dict) else None
    repo = str(decision.get("repositoryFullName") or project_repo or "").lower()
    want = repository.strip().lower()
    return not (repo and (repo == want or repo.endswith(f"/{want}")))


def _fetch_open_decisions(config: BridgeConfig, client: BridgeClient) -> Any:
    """Open decisions for the context gate, with an honest truncation flag.

    GET /api/v1/decide applies `repository` before it takes the page, so this asks the server for
    this repository's open cards directly. It asks for one more than it shows, so "more exist" is
    a fact rather than a guess.

    An older server ignores `repository` and returns the org's newest page. Cards from other
    repositories are dropped here, and since this repository's older cards may then be missing
    from that page, the result is marked possibly truncated.
    """
    params: dict[str, Any] = {"status": "OPEN", "limit": min(OPEN_DECISIONS_PAGE + 1, DECIDE_LIST_MAX)}
    if config.repository:
        params["repository"] = config.repository
    resp = client.request("GET", "/api/v1/decide", params=params, require_auth=False)
    if not (resp.ok and isinstance(resp.data, dict)):
        return resp
    decisions = resp.data.get("decisions")
    if not isinstance(decisions, list):
        return resp
    more_exist = len(decisions) > OPEN_DECISIONS_PAGE
    filter_ignored = False
    if config.repository:
        resp.data["repository"] = config.repository
        kept = [d for d in decisions if not _decision_outside_repository(d, config.repository)]
        filter_ignored = len(kept) != len(decisions)
        decisions = kept
    if more_exist:
        decisions = decisions[:OPEN_DECISIONS_PAGE]
    if more_exist or filter_ignored:
        resp.data["decisions"] = decisions
        resp.data["count"] = len(decisions)
        resp.data["truncated"] = True
        resp.data["truncatedCertain"] = more_exist and not filter_ignored
    if filter_ignored:
        resp.data["note"] = (
            "Bridge returned open decisions from other repositories (an older server that ignores "
            "the repository filter); they were dropped, and older open decisions for this "
            "repository may be missing. Run 'brg decide list --status OPEN --limit 100' to see more."
        )
    elif more_exist:
        resp.data["note"] = (
            f"Showing the newest {OPEN_DECISIONS_PAGE} open decisions"
            + (" for this repository" if config.repository else "")
            + "; older open ones exist. Run 'brg decide list --status OPEN --limit 100' to see more."
        )
    return resp


def read_mcp_resource(uri: str, config: BridgeConfig, client: BridgeClient) -> dict[str, Any]:
    """Resolve one of the 3 URI-addressed MCP resources."""
    if uri == "bridge://context":
        data = build_context_snapshot(config, client)
    elif uri == "bridge://decisions/open":
        resp = _fetch_open_decisions(config, client)
        decisions = resp.data.get("decisions", []) if isinstance(resp.data.get("decisions"), list) else []
        data = {
            "ok": resp.ok,
            "uri": uri,
            "decisions": decisions,
        }
        if resp.data.get("truncated"):
            data["truncated"] = True
            data["note"] = resp.data.get("note")
    elif uri == "bridge://tasks/active":
        repo_params = {"repository": config.repository} if config.repository else None
        tasks_resp = client.request("GET", "/api/v1/tasks", params=repo_params, require_auth=False)
        jobs_resp = client.request("GET", "/api/v1/fleet/jobs", params=repo_params, require_auth=False)
        data = {
            "ok": tasks_resp.ok or jobs_resp.ok,
            "uri": uri,
            "tasks": tasks_resp.data.get("tasks", []),
            "jobs": jobs_resp.data.get("jobs", []),
        }
    else:
        raise ValueError(f"Unknown resource URI: {uri}")

    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(data, indent=2, default=str),
            }
        ]
    }


def get_mcp_prompt(
    name: str,
    arguments: Mapping[str, Any] | None,
    config: BridgeConfig,
    client: BridgeClient,
) -> dict[str, Any]:
    """Render one of the 3 parameterized MCP prompts."""
    args = dict(arguments or {})
    if name == "bridge-session-brief":
        snapshot = build_context_snapshot(config, client)
        inst = snapshot.get("customInstructions")
        inst_block = ""
        if isinstance(inst, dict) and inst.get("enabled") and str(inst.get("markdown") or "").strip():
            inst_block = (
                "\n## Organization Custom Instructions (Session Reloaded)\n"
                f"{str(inst.get('markdown')).strip()}\n\n"
            )
        return {
            "description": "Bridge session boot brief",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            "You are operating in a repository connected to Bridge.\n"
                            f"{inst_block}"
                            "Review the current workspace context before editing files:\n\n"
                            f"```json\n{json.dumps(snapshot, indent=2, default=str)}\n```"
                        ),
                    },
                }
            ],
        }
    if name == "bridge-escalate-decision":
        title = args.get("title") or "Architectural Trade-Off"
        tradeoff = args.get("tradeoff") or "Describe options and weighted criteria"
        blocked_task = args.get("blocked_task_id") or get_branch_state(config).get("taskId")
        return {
            "description": f"Escalate decision: {title}",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"Propose a 1-Click Decision Card in Bridge using tool `bridge_decide` (action='propose'):\n"
                            f"- Title: {title}\n"
                            f"- Trade-off Context: {tradeoff}\n"
                            f"- Blocked Task ID: {blocked_task or '(none)'}\n"
                            "Include 2-3 clear options and weighted evaluation criteria (1-10)."
                        ),
                    },
                }
            ],
        }
    if name == "bridge-turn-handoff":
        summary = args.get("summary") or "Completed implementation step"
        next_steps = args.get("next_steps") or "Run verification suite"
        return {
            "description": "Bridge turn-closure handoff",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            "Close this coding turn cleanly in Bridge:\n"
                            "1. Call `bridge_scope` with `action='release', all=true`.\n"
                            f"2. Call `bridge_seam` with `action='log', tag='handoff', summary='{summary} — Next: {next_steps}'`."
                        ),
                    },
                }
            ],
        }
    raise ValueError(f"Unknown prompt name: {name}")


def call_mcp_tool_handler(
    name: str,
    arguments: Mapping[str, Any] | None,
    config: BridgeConfig,
    client: BridgeClient,
) -> dict[str, Any]:
    """Execute one of the 8 consolidated MCP tools and return an MCP CallToolResult dict."""
    args_dict = dict(arguments or {})
    known_args = _TOOL_ARGS.get(name)
    unknown = sorted(k for k in args_dict if known_args is not None and k not in known_args)
    if unknown:
        # An undeclared key used to be dropped without a word, so a typo or an old name the
        # handler no longer reads silently did nothing.
        return _tool_error(
            {
                "ok": False,
                "error": "UNKNOWN_ARGUMENT",
                "arguments": unknown,
                "message": f"{name} does not take {', '.join(unknown)}.",
            },
            config,
        )
    if args_dict.get("internal") or args_dict.get("agency"):
        config = config.for_agency()
        client = BridgeClient(config, agent_id=client.agent_id, transport=client._transport, env=config.env)
    buf = _StringBuffer()

    allowed_actions = _TOOL_ACTIONS.get(name)
    if allowed_actions is not None and args_dict.get("action") not in (None, ""):
        requested = str(args_dict.get("action")).strip().lower()
        if requested not in allowed_actions:
            # An unknown action used to fall through to `list` (or `log`), so `action:"show"`
            # quietly returned a list.
            return _tool_error(
                {
                    "ok": False,
                    "error": "UNKNOWN_ACTION",
                    "action": requested,
                    "allowed": list(allowed_actions),
                    "message": f"{name} has no action '{requested}'. Use one of: {', '.join(allowed_actions)}.",
                },
                config,
            )

    if name == "bridge_context":
        if args_dict.get("user"):
            from .commands.auth import handle_user

            ns = argparse.Namespace(
                identifier=str(args_dict["user"]),
                email=args_dict.get("email"),
                name=args_dict.get("name"),
                session=bool(args_dict.get("session", True)),
                roster=False,
                clear=False,
            )
            code = handle_user(ns, config, client, force_json=True, stdout_stream=buf)
            result_data = buf.get_json()
        elif args_dict.get("write_topic") and args_dict.get("write_body"):
            from .commands.memory import handle_scratchpad_write

            ns = argparse.Namespace(
                topic=args_dict["write_topic"],
                body=args_dict["write_body"],
                repo=args_dict.get("repo"),
                branch=args_dict.get("branch"),
            )
            code = handle_scratchpad_write(ns, config, client, force_json=True, stdout_stream=buf)
            result_data = buf.get_json()
        else:
            result_data = build_context_snapshot(config, client)
            code = EXIT_OK

    elif name == "bridge_context_pull":
        ns = argparse.Namespace(
            days=args_dict.get("days", 7),
            team=args_dict.get("team"),
            repo=args_dict.get("repo") or args_dict.get("repository"),
        )
        code = handle_context_pull(ns, config, client, force_json=True, stdout_stream=buf)
        result_data = buf.get_json()

    elif name == "bridge_brief_latest":
        ns = argparse.Namespace(
            team=args_dict.get("team"),
            kind=args_dict.get("kind"),
        )
        code = handle_brief_latest(ns, config, client, force_json=True, stdout_stream=buf)
        result_data = buf.get_json()

    elif name == "bridge_seam":
        if args_dict.get("user"):
            from dataclasses import replace as dc_replace

            from .commands.auth import fetch_server_roster
            from .config import resolve_user_identity

            raw_user = str(args_dict["user"]).strip()
            roster = dict(config.team_roster)
            if "@" not in raw_user and raw_user.lower() not in roster:
                # Not in the local roster (which may be a hand-written teamRoster): ask the
                # server for the org's roster, as tasks --assignee does, before the emailDomain
                # guess.
                roster = {**fetch_server_roster(config, client), **roster}
            resolved_u = resolve_user_identity(raw_user, roster=roster, email_domain=config.email_domain)
            if not resolved_u["email"]:
                # Seams are credited by email: keeping the old email under the new name would
                # credit the machine's default teammate with someone else's work.
                return _tool_error(
                    {
                        "ok": False,
                        "error": "USER_NOT_RESOLVED",
                        "user": raw_user,
                        "message": (
                            f"No email for teammate '{raw_user}': not in the roster and no emailDomain is set. "
                            "Pass an email address, or see 'brg user --roster'."
                        ),
                    },
                    config,
                )
            config = dc_replace(
                config,
                user_email=resolved_u["email"],
                user_name=resolved_u["name"] or config.user_name,
                user_alias=resolved_u["alias"] or config.user_alias,
            )
            client = BridgeClient(config, agent_id=client.agent_id, timeout=client.timeout, transport=client._transport, env=client._env)
        action = str(args_dict.get("action") or "log").lower()
        if action == "list":
            raw_hist = args_dict.get("historical")
            hist_filter = "true" if raw_hist is True else "false" if raw_hist is False else None
            ns = argparse.Namespace(
                repo=args_dict.get("repo"),
                tag=args_dict.get("tag"),
                task=args_dict.get("task_id"),
                project=args_dict.get("project"),
                historical_filter=hist_filter,
                limit=args_dict.get("limit") or 20,
            )
            code = handle_seam_list(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "edit":
            raw_edit_ts = _created_at(args_dict)
            ns = argparse.Namespace(
                seam_id=args_dict.get("seam_id") or "last",
                summary=args_dict.get("summary"),
                tag=args_dict.get("tag"),
                project=args_dict.get("project"),
                task=args_dict.get("task_id"),
                commit=args_dict.get("commit_sha"),
                bind_repo=bool(args_dict.get("bind_repo", False)),
                created_at=raw_edit_ts,
                historical=args_dict.get("historical") if "historical" in args_dict else None,
            )
            code = handle_seam_edit(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "retract":
            ns = argparse.Namespace(seam_id=args_dict.get("seam_id") or "last")
            code = handle_seam_retract(ns, config, client, force_json=True, stdout_stream=buf)
        else:
            raw_log_ts = _created_at(args_dict)
            ns = argparse.Namespace(
                tag=args_dict.get("tag") or "win",
                summary=args_dict.get("summary") or "",
                task=args_dict.get("task_id"),
                project=args_dict.get("project"),
                job=args_dict.get("job_id"),
                branch=args_dict.get("branch"),
                commit=args_dict.get("commit_sha"),
                repo=args_dict.get("repo"),
                agent=args_dict.get("agent"),
                confidence=args_dict.get("confidence"),
                created_at=raw_log_ts,
                historical=bool(args_dict.get("historical", False)),
            )
            code = handle_seam_log(ns, config, client, force_json=True, stdout_stream=buf)
        result_data = buf.get_json()

    elif name == "bridge_decide":
        action = str(args_dict.get("action") or "list").lower()
        if action == "propose":
            ns = argparse.Namespace(
                title=args_dict.get("title") or "",
                context=args_dict.get("context") or "",
                urgency=args_dict.get("urgency") or "STANDARD",
                options=args_dict.get("options"),
                criteria=args_dict.get("criteria"),
                to=args_dict.get("to") or args_dict.get("recipients"),
                mode=args_dict.get("mode") or ("ADVISORY" if args_dict.get("advisory") else "BLOCKING"),
                advisory=bool(args_dict.get("advisory", False)) and not args_dict.get("mode"),
                scores=args_dict.get("scores"),
                flow=args_dict.get("flow") or args_dict.get("flows"),
                confidence=args_dict.get("confidence"),
                confidence_reason=args_dict.get("confidence_reason"),
                caveats=args_dict.get("caveats"),
                additional_info=args_dict.get("additional_info"),
                task=args_dict.get("task_id"),
                job=args_dict.get("job_id"),
            )
            code = handle_decide_propose(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "edit":
            ns = argparse.Namespace(
                decision_id=args_dict.get("decision_id") or "",
                title=args_dict.get("title"),
                context=args_dict.get("context"),
                urgency=args_dict.get("urgency"),
                options=args_dict.get("options"),
                criteria=args_dict.get("criteria"),
                scores=args_dict.get("scores"),
                confidence=args_dict.get("confidence"),
                confidence_reason=args_dict.get("confidence_reason"),
                caveats=args_dict.get("caveats"),
                append_caveats=bool(args_dict.get("append_caveats", False)),
                additional_info=args_dict.get("additional_info"),
                append_info=bool(args_dict.get("append_info", args_dict.get("append_additional_info", False))),
            )
            code = handle_decide_edit(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "annotate":
            ns = argparse.Namespace(
                decision_id=args_dict.get("decision_id") or "",
                confidence=args_dict.get("confidence"),
                confidence_reason=args_dict.get("confidence_reason"),
                caveats=args_dict.get("caveats"),
                replace_caveats=bool(args_dict.get("replace_caveats", False)),
                additional_info=args_dict.get("additional_info"),
                replace_info=bool(args_dict.get("replace_info", False)),
            )
            code = handle_decide_annotate(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "score":
            # No defaults: a call that leaves a field out used to record a 5 on option 0, criterion 0.
            missing = [f for f in ("decision_id", "option", "criterion", "score") if args_dict.get(f) in (None, "")]
            if missing:
                return _tool_error(
                    {
                        "ok": False,
                        "error": "MISSING_ARGUMENT",
                        "missing": missing,
                        "message": f"bridge_decide score needs {', '.join(missing)}.",
                    },
                    config,
                )
            ns = argparse.Namespace(
                decision_id=str(args_dict["decision_id"]),
                option=str(args_dict["option"]),
                criterion=str(args_dict["criterion"]),
                score=args_dict["score"],
                rationale=args_dict.get("rationale"),
                weight=args_dict.get("weight"),
            )
            code = handle_decide_score(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "resolve":
            ns = argparse.Namespace(
                decision_id=args_dict.get("decision_id") or "",
                option=args_dict.get("option") or "",
                rationale=args_dict.get("rationale"),
            )
            code = handle_decide_resolve(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "status":
            if args_dict.get("decision_id"):
                ns = argparse.Namespace(decision_id=args_dict["decision_id"])
                code = handle_decide_show(ns, config, client, force_json=True, stdout_stream=buf)
            else:
                ns = argparse.Namespace(task=args_dict.get("task_id"))
                code = handle_decide_check(ns, config, client, force_json=True, stdout_stream=buf)
        else:
            ns = argparse.Namespace(
                status=args_dict.get("status"),
                urgency=args_dict.get("urgency"),
                task=args_dict.get("task_id"),
                # The same default as the CLI and the server (50). `limit` (1-100) and `status` are
                # in the tool schema, and the result says when more exist. 0 or junk is passed
                # through so it gets the CLI's INVALID_LIMIT, not a silent default.
                limit=(
                    MCP_DECIDE_LIST_DEFAULT
                    if args_dict.get("limit") is None or args_dict.get("limit") == ""
                    else args_dict.get("limit")
                ),
            )
            code = handle_decide_list(ns, config, client, force_json=True, stdout_stream=buf)
        result_data = buf.get_json()

    elif name == "bridge_scope":
        action = str(args_dict.get("action") or "list").lower()
        globs = args_dict.get("globs") or []
        if isinstance(globs, str):
            globs = [globs]
        if action == "claim":
            ns = argparse.Namespace(
                globs=globs,
                ttl=args_dict.get("ttl"),
                reason=args_dict.get("reason"),
                branch=args_dict.get("branch"),
                repo=args_dict.get("repo"),
                agent=args_dict.get("agent"),
            )
            code = handle_claim(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "release":
            ns = argparse.Namespace(
                lease_id=args_dict.get("lease_id"),
                all=bool(args_dict.get("all", False)),
                repo=args_dict.get("repo"),
                agent=args_dict.get("agent"),
            )
            code = handle_release(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "freeze":
            from .commands.safety import handle_freeze

            ns = argparse.Namespace(globs=globs, list=not bool(globs))
            code = handle_freeze(ns, config, force_json=True, stdout_stream=buf)
        elif action == "unfreeze":
            from .commands.safety import handle_unfreeze

            ns = argparse.Namespace(globs=globs, all=bool(args_dict.get("all", False)))
            code = handle_unfreeze(ns, config, force_json=True, stdout_stream=buf)
        elif action == "savepoint":
            from .commands.safety import handle_savepoint

            ns = argparse.Namespace(savepoint_action="create", label=args_dict.get("reason") or "mcp")
            code = handle_savepoint(ns, config, force_json=True, stdout_stream=buf)
        elif action == "undo":
            from .commands.safety import handle_undo

            ns = argparse.Namespace(dry_run=False, force=bool(args_dict.get("all", False)))
            code = handle_undo(ns, config, force_json=True, stdout_stream=buf)
        else:
            ns = argparse.Namespace(repo=args_dict.get("repo"))
            code = handle_claims_list(ns, config, client, force_json=True, stdout_stream=buf)
        result_data = buf.get_json()

    elif name == "bridge_job":
        action = str(args_dict.get("action") or "list").lower()
        if action == "dispatch":
            ns = argparse.Namespace(
                task_id=args_dict.get("task_id") or args_dict.get("job_id"),
                goal=(
                    args_dict.get("goal")
                    or args_dict.get("prompt")
                    or args_dict.get("notes")
                    or args_dict.get("title")
                ),
                capsule=args_dict.get("capsule_id"),
                frozen_globs=args_dict.get("globs") or "prisma/migrations/**",
                verify_cmd=args_dict.get("verify_cmd") or "npm test",
                harness=args_dict.get("harness") or "claude-code",
                markdown=args_dict.get("markdown"),
            )
            code = handle_jobs_dispatch(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "capsule":
            ns = argparse.Namespace(
                task_id=args_dict.get("task_id") or args_dict.get("search") or args_dict.get("job_id"),
                compile_all=bool(args_dict.get("compile_all", False)),
                recompile=bool(args_dict.get("recompile", False)),
                prefer_get=not bool(args_dict.get("recompile", False)),
                frozen_globs=args_dict.get("globs"),
                verify_cmd=args_dict.get("verify_cmd"),
            )
            code = handle_tasks_capsule(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "claim":
            ns = argparse.Namespace(
                job_id=args_dict.get("job_id") or "",
                globs=args_dict.get("globs") or "src/**",
                ttl=args_dict.get("ttl"),
                branch=args_dict.get("branch"),
                agent=args_dict.get("agent"),
            )
            code = handle_jobs_claim(ns, config, client, force_json=True, stdout_stream=buf)
        elif action == "complete":
            ns = argparse.Namespace(
                job_id=args_dict.get("job_id"),
                pr=args_dict.get("pr_url"),
                commit=args_dict.get("commit_sha"),
                files=args_dict.get("files"),
                notes=args_dict.get("notes"),
                failed=bool(args_dict.get("failed", False)),
            )
            code = handle_jobs_complete(ns, config, client, force_json=True, stdout_stream=buf)
        else:
            ns = argparse.Namespace(
                status=args_dict.get("status"),
                task=args_dict.get("task_id"),
            )
            code = handle_jobs_list(ns, config, client, force_json=True, stdout_stream=buf)
        result_data = buf.get_json()

    elif name == "bridge_fact":
        ns = argparse.Namespace(
            task_id=args_dict.get("task_id") or get_branch_state(config).get("taskId") or "workspace",
            statement=args_dict.get("statement") or "",
            kind=args_dict.get("kind") or "OUTCOME",
            confidence=args_dict.get("confidence") or 90,
        )
        code = handle_tasks_verify(ns, config, client, force_json=True, stdout_stream=buf)
        result_data = buf.get_json()

    else:
        raise ValueError(f"Unknown tool: {name}")

    if not isinstance(result_data, dict):
        result_data = {"ok": code in (0, 4), "result": result_data}
    result_data["exitCode"] = code
    _stamp_binding(result_data, config)
    is_error = code not in (0, 4)
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(result_data, indent=2, default=str),
            }
        ],
        "isError": is_error,
    }


def _created_at(args_dict: Mapping[str, Any]) -> Any:
    """`created_at`, or one of its deprecated names (`at`, `createdAt`, `occurred_at`)."""
    for key in ("created_at", "at", "createdAt", "occurred_at"):
        if args_dict.get(key):
            return args_dict[key]
    return None


def _stamp_binding(result_data: dict[str, Any], config: BridgeConfig) -> None:
    """Say which org, config file and server a tool call used (it can differ per call)."""
    result_data.setdefault("organizationId", config.organization_id)
    result_data["configPath"] = str(config.config_path) if config.config_path else None
    result_data.setdefault("apiUrl", config.api_url)


def _tool_error(payload: dict[str, Any], config: BridgeConfig, code: int = 1) -> dict[str, Any]:
    data = dict(payload)
    data["exitCode"] = code
    _stamp_binding(data, config)
    return {
        "content": [{"type": "text", "text": json.dumps(data, indent=2, default=str)}],
        "isError": True,
    }


class McpSession:
    """Resolves Bridge config for each MCP request instead of once at startup.

    The folder for a call is, in order: the tool's `cwd` argument, the server's `--cwd`, the
    CLAUDE_PROJECT_DIR the harness sets, then the process's working folder. The tool's `org`
    argument may only name the folder's bound org or its agency org, and `cwd` must stay
    inside the base folder. Because the config is read again on every call, a
    `brg init` or a teammate switch (`bridge_context {user}`) made after startup applies to the
    next call, and each result says which organizationId and configPath it used.
    (MCP roots are not used: this server does not request or track them.)
    """

    def __init__(
        self,
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        explicit_url: str | None = None,
        explicit_api_key: str | None = None,
        explicit_org: str | None = None,
        explicit_agency_org: str | None = None,
        explicit_repo: str | None = None,
        explicit_user: str | None = None,
        transport: Any = None,
        agent_id: str | None = None,
        internal: bool = False,
    ) -> None:
        self.cwd = Path(cwd).resolve() if cwd else None
        self.env: Mapping[str, str] = env if env is not None else os.environ
        self.explicit_url = explicit_url
        self.explicit_api_key = explicit_api_key
        self.explicit_org = explicit_org
        self.explicit_agency_org = explicit_agency_org
        self.explicit_repo = explicit_repo
        self.explicit_user = explicit_user
        self.transport = transport
        self.agent_id = agent_id
        self.internal = internal

    @classmethod
    def from_config(cls, config: BridgeConfig, client: BridgeClient | None = None) -> "McpSession":
        """A session for a caller that resolved its config up front (tests, embedding).

        The org, URL, repository, agency org, a flag-given user and the internal (agency) target
        are carried as explicit fields, so the session does not quietly fall back to whatever the
        folder or saved login says. The org and agency org are carried only for a work-bound
        config: either one would bind the folder, and a LOCAL config must stay LOCAL.
        """
        return cls(
            cwd=config.workspace_root,
            env=config.env,
            explicit_url=config.api_url or None,
            explicit_api_key=config.api_key if config.auth_source == "flag" else None,
            explicit_org=config.organization_id if config.work_bound else None,
            explicit_agency_org=config.agency_organization_id if config.work_bound else None,
            explicit_repo=config.repository,
            explicit_user=(config.user_email or config.user_alias) if config.user_source == "flag" else None,
            transport=client._transport if client is not None else None,
            agent_id=client.agent_id if client is not None else None,
            internal=bool(config.is_internal_target),
        )

    def base_cwd(self) -> Path:
        if self.cwd is not None:
            return self.cwd
        project_dir = str(self.env.get("CLAUDE_PROJECT_DIR", "") or "").strip()
        if project_dir and Path(project_dir).expanduser().is_dir():
            return Path(project_dir).expanduser().resolve()
        return Path.cwd().resolve()

    def resolve(self, tool_args: Mapping[str, Any] | None = None) -> tuple[BridgeConfig, BridgeClient]:
        args = tool_args or {}
        base = self.base_cwd()
        raw_cwd = str(args.get("cwd") or "").strip()
        work_dir = base
        if raw_cwd:
            candidate = Path(raw_cwd).expanduser()
            work_dir = (candidate if candidate.is_absolute() else base / candidate).resolve()
            # Privacy: a tool call may only pick a folder inside the server's own base folder.
            # The check runs on the resolved path, so a symlink cannot point outside it.
            if not work_dir.is_relative_to(base.resolve()):
                raise McpArgumentError(
                    {
                        "ok": False,
                        "error": "CWD_NOT_ALLOWED",
                        "cwd": raw_cwd,
                        "message": f"cwd must be inside this session's folder ({base}).",
                    }
                )
            if not work_dir.is_dir():
                raise McpArgumentError(
                    {"ok": False, "error": "CWD_NOT_FOUND", "cwd": raw_cwd, "message": f"No folder at '{work_dir}'."}
                )
        cfg = resolve_config(
            cwd=work_dir,
            env=self.env,
            explicit_org=self.explicit_org,
            explicit_agency_org=self.explicit_agency_org,
            explicit_url=self.explicit_url,
            explicit_repo=self.explicit_repo,
            explicit_api_key=self.explicit_api_key,
            explicit_user=self.explicit_user,
        )
        # Privacy: the per-call `org` only picks between the folder's own org and its agency org.
        # It never binds a LOCAL folder and never pulls another org's saved key.
        raw_org = str(args.get("org") or "").strip()
        if raw_org:
            if cfg.work_bound and raw_org == (cfg.organization_id or ""):
                pass
            elif cfg.work_bound and raw_org == (cfg.agency_organization_id or ""):
                cfg = cfg.for_agency()
            else:
                raise McpArgumentError(
                    {
                        "ok": False,
                        "error": "ORG_NOT_ALLOWED",
                        "org": raw_org,
                        "message": "org must be this folder's bound org or its agency org.",
                    }
                )
        if self.internal and not cfg.is_internal_target:
            cfg = cfg.for_agency()
        agent_id = self.agent_id or detect_runtime_context(
            cwd=cfg.workspace_root, env=cfg.env, api_key=cfg.api_key
        )["agentId"]
        return cfg, BridgeClient(cfg, agent_id=agent_id, transport=self.transport, env=self.env)


class McpArgumentError(Exception):
    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(str(payload.get("message") or payload.get("error")))
        self.payload = payload


def handle_jsonrpc_message(
    message: Mapping[str, Any],
    *,
    config: BridgeConfig | None = None,
    client: BridgeClient | None = None,
    cwd: Path | None = None,
    session: McpSession | None = None,
) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 request/notification dict and return the response dict (or None for notifications).

    Config is resolved for each request (see McpSession). A `config` passed in only seeds the
    session's folder, env and transport; it is not reused as-is.
    """
    if session is None:
        session = McpSession.from_config(config, client) if config is not None else McpSession(cwd=cwd)

    method = str(message.get("method") or "")
    msg_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), Mapping) else {}

    # Notifications (no id field) do not return a JSON-RPC response
    if "id" not in message:
        return None

    try:
        if method == "initialize":
            requested_version = str(params.get("protocolVersion") or "").strip()
            negotiated_version = (
                requested_version
                if requested_version in SUPPORTED_MCP_PROTOCOL_VERSIONS
                else MCP_PROTOCOL_VERSION
            )
            result = {
                "protocolVersion": negotiated_version,
                "capabilities": {
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": "bridge-mcp",
                    "version": __version__,
                },
            }
        elif method == "ping":
            result = {}
        elif method == "resources/list":
            result = {"resources": MCP_RESOURCES}
        elif method == "resources/read":
            uri = str(params.get("uri") or "")
            cfg, cli = session.resolve()
            result = read_mcp_resource(uri, cfg, cli)
        elif method == "prompts/list":
            result = {"prompts": MCP_PROMPTS}
        elif method == "prompts/get":
            name = str(params.get("name") or "")
            prompt_args = params.get("arguments") if isinstance(params.get("arguments"), Mapping) else {}
            cfg, cli = session.resolve()
            result = get_mcp_prompt(name, prompt_args, cfg, cli)
        elif method == "tools/list":
            result = {"tools": MCP_TOOLS}
        elif method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), Mapping) else {}
            try:
                cfg, cli = session.resolve(tool_args)
            except McpArgumentError as arg_err:
                result = {
                    "content": [{"type": "text", "text": json.dumps({**arg_err.payload, "exitCode": 1}, indent=2)}],
                    "isError": True,
                }
            else:
                result = call_mcp_tool_handler(tool_name, tool_args, cfg, cli)
        else:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {
                    "code": -32601,
                    "message": f"Method not found: {method}",
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": result,
        }
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {
                "code": -32602,
                "message": str(exc),
            },
        }


def run_stdio_server(
    *,
    stdin_stream: Any = None,
    stdout_stream: Any = None,
    config: BridgeConfig | None = None,
    client: BridgeClient | None = None,
    session: McpSession | None = None,
) -> int:
    """Run the JSON-RPC 2.0 MCP server over newline-delimited stdio."""
    in_stream = stdin_stream if stdin_stream is not None else sys.stdin
    out_stream = stdout_stream if stdout_stream is not None else sys.stdout
    if session is None:
        session = McpSession.from_config(config, client) if config is not None else McpSession()

    for raw_line in in_stream:
        line = str(raw_line).strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
            out_stream.write(json.dumps(err_resp) + "\n")
            out_stream.flush()
            continue

        if isinstance(msg, dict):
            resp = handle_jsonrpc_message(msg, session=session)
            if resp is not None:
                out_stream.write(json.dumps(resp) + "\n")
                out_stream.flush()
    return EXIT_OK


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(prog="bridge-mcp", add_help=False)
    parser.add_argument("--url", dest="url", default=None)
    parser.add_argument("--api-key", dest="api_key", default=None)
    parser.add_argument("--cwd", dest="cwd", default=None)
    known, _ = parser.parse_known_args()
    session = McpSession(
        cwd=Path(known.cwd).resolve() if known.cwd else None,
        explicit_url=known.url,
        explicit_api_key=known.api_key,
    )
    sys.exit(run_stdio_server(session=session))


if __name__ == "__main__":
    main()

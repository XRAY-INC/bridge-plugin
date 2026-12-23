"""Tasks (list, create, start, verify) and Agent Jobs (list, dispatch, claim, complete) commands."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from ..client import BridgeClient
from .auth import fetch_server_roster
from ..config import (
    BridgeConfig,
    bind_branch_state,
    get_branch_state,
    hydrate_worktree_config,
)
from ..runtime import (
    EXIT_AUTH_MISSING,
    EXIT_CONCURRENCY_BLOCK,
    EXIT_ERROR,
    EXIT_OK,
    compute_idempotency_key,
    detect_git_branch,
    detect_git_commit_sha,
    detect_runtime_context,
    emit_output,
    format_response_error,
    format_table,
    resolve_stdin_or_arg,
)


def _slugify(text: str, max_len: int = 36) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return (cleaned[:max_len].rstrip("-")) or "work"


# Verification tiers that mean the task is confirmed done (the server's `task.verified` tiers).
_VERIFIED_TIERS = frozenset({"TIER1_READY", "TIER0_AUTO"})


def _task_is_verified(task: dict[str, Any]) -> bool:
    return str(task.get("verificationTier") or "").upper() in _VERIFIED_TIERS


def _server_unreachable(status_code: int) -> bool:
    """No answer (0), rate-limited (429) or a server-side failure (5xx): Bridge can't say now.

    A 4xx such as 401, 403 or 404 is an answer, and the caller must stop on it.
    """
    return status_code == 0 or status_code == 429 or status_code >= 500


def _run_git_steps(cwd: Path, attempts: list[list[str]]) -> str | None:
    """Run each git command until one succeeds. None on success, else the first command's error."""
    first_error: str | None = None
    for cmd in attempts:
        try:
            res = subprocess.run(
                cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
            )
        except OSError as exc:
            return str(exc)
        if res.returncode == 0:
            return None
        if first_error is None:
            first_error = (res.stderr or res.stdout or "").strip() or f"exit status {res.returncode}"
    return first_error


def _unbound_task_error(config: BridgeConfig) -> dict[str, Any] | None:
    """Refusal for an explicit task call from an unbound folder, saying how to make one.

    `--org` and BRIDGE_ORG_ID already make the call explicit (they bind the call, not the
    folder). The org saved by `brg auth login` is deliberately not used: a personal folder must
    not reach the work organization just because this machine is logged in.
    """
    if config.is_work_context:
        return None
    repo_label = config.repository or config.workspace_root.name
    return {
        "ok": False,
        "localOnly": True,
        "mode": "LOCAL",
        "repository": repo_label,
        "error": "LOCAL_WORKSPACE_UNBOUND",
        "message": (
            f"'{repo_label}' is not bound to Bridge. For a one-off task call, pass --org <organizationId> "
            "(or set BRIDGE_ORG_ID) with your API key; to bind this folder, run 'brg init'."
        ),
    }


def handle_tasks_list(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """List workspace tasks from /api/v1/tasks."""
    refusal = _unbound_task_error(config)
    if refusal is not None:
        emit_output(refusal, format_response_error(refusal), force_json=force_json, stdout_stream=stdout_stream)
        return EXIT_AUTH_MISSING
    status_filter = str(getattr(args, "status", "") or "").strip().upper()
    # The server leaves canceled and archived tasks out unless asked (GET /api/v1/tasks
    # `includeArchived`), so a CANCELED filter on the default list was always empty.
    params = {"includeArchived": "true"} if status_filter == "CANCELED" else None
    resp = client.request("GET", "/api/v1/tasks", params=params)
    tasks = resp.data.get("tasks", []) if isinstance(resp.data.get("tasks"), list) else []
    if status_filter:
        tasks = [
            t for t in tasks
            if isinstance(t, dict) and str(t.get("status", "")).upper() == status_filter
        ]
    else:
        tasks = [
            t for t in tasks
            if isinstance(t, dict) and str(t.get("status", "")).upper() != "CANCELED"
        ]

    rows = [
        [
            t.get("id", ""),
            t.get("status", "TODO"),
            t.get("verificationTier", "UNVERIFIED"),
            t.get("externalSource", "NATIVE"),
            (t.get("title") or "")[:52],
        ]
        for t in tasks
        if isinstance(t, dict)
    ]
    payload = {**resp.data, "tasks": tasks}
    table = (
        format_table(["ID", "STATUS", "VERIFICATION", "SOURCE", "TITLE"], rows)
        if resp.ok
        else format_response_error(resp.data, resp.error)
    )
    emit_output(payload, table, force_json=force_json, stdout_stream=stdout_stream)
    return resp.exit_code


def _resolve_assignee(
    raw: str,
    config: BridgeConfig,
    client: BridgeClient,
) -> str | None:
    """Resolve `--assignee` (alias, email, mailbox, `me`, or a membership id) to a membership id.

    The server takes `assigneeMembershipId` and silently drops one it can't find in the org, so
    the CLI resolves it and refuses anything it can't match. A local alias (a hand-written
    `teamRoster` in bridge.json has no membership ids) is first mapped to its email; that email,
    the alias and the raw value are then matched against the roster, cached and then the
    server's (/api/v1/fleet/context), which carries membershipIds.
    """
    want = raw.strip().lower()
    if want == "me":
        want = (config.user_email or config.user_alias or "").strip().lower()
        if not want:
            return None
    candidates = {want}
    local = config.team_roster.get(want) if isinstance(config.team_roster, dict) else None
    if isinstance(local, dict):
        email = str(local.get("email") or "").strip().lower()
        if email:
            candidates.add(email)
            candidates.add(email.split("@", 1)[0])
        if local.get("alias"):
            candidates.add(str(local["alias"]).lower())
    elif "@" not in want and config.email_domain:
        candidates.add(f"{want}@{config.email_domain.lower()}")

    def _match(roster: dict[str, dict[str, str]]) -> str | None:
        for key, entry in roster.items():
            mid = str(entry.get("membershipId") or "").strip()
            if not mid:
                continue
            names = {key, mid.lower(), str(entry.get("email") or "").strip().lower(), str(entry.get("alias") or "").lower()}
            if candidates & names:
                return mid
        return None

    return _match(dict(config.team_roster)) or _match(fetch_server_roster(config, client))


def handle_tasks_create(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdin_stream: Any = None,
    stdout_stream: Any = None,
) -> int:
    """Create a WorkspaceTask via POST /api/v1/tasks."""
    title = resolve_stdin_or_arg(getattr(args, "title", None), stdin_stream=stdin_stream)
    if not title or len(title.strip()) < 2:
        emit_output(
            {"ok": False, "error": "TITLE_REQUIRED", "message": "Task title (min 2 chars) is required."},
            "Error: Task title is required.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    description = str(getattr(args, "description", "") or "").strip()
    external_source = str(getattr(args, "source", "NATIVE") or "NATIVE").strip().upper()
    external_id = getattr(args, "external_id", None)
    external_url = getattr(args, "external_url", None)
    tier = str(getattr(args, "tier", "UNVERIFIED") or "UNVERIFIED").strip().upper()
    proof = getattr(args, "proof", None)
    warnings: list[str] = []
    if tier != "UNVERIFIED" and not str(proof or "").strip():
        # POST /api/v1/tasks keeps a tier only with a stated proof; without one it records UNVERIFIED.
        warnings.append(
            f"--tier {tier} without --proof: Bridge records the task as UNVERIFIED. "
            "Pass --proof with what shows the work is done to keep the tier."
        )

    refusal = _unbound_task_error(config)
    if refusal is not None:
        emit_output(refusal, format_response_error(refusal), force_json=force_json, stdout_stream=stdout_stream)
        return EXIT_AUTH_MISSING

    assignee_raw = str(getattr(args, "assignee", None) or "").strip()
    assignee_id: str | None = None
    if assignee_raw:
        assignee_id = _resolve_assignee(assignee_raw, config, client)
        if not assignee_id:
            emit_output(
                {
                    "ok": False,
                    "error": "ASSIGNEE_NOT_FOUND",
                    "assignee": assignee_raw,
                    "message": f"No teammate '{assignee_raw}' in this organization's roster. See 'brg user --roster'.",
                },
                f"Error: ASSIGNEE_NOT_FOUND: no teammate '{assignee_raw}' in the roster (see 'brg user --roster').",
                force_json=force_json,
                stdout_stream=stdout_stream,
            )
            return EXIT_ERROR

    branch = detect_git_branch(cwd=config.workspace_root)
    commit_sha = detect_git_commit_sha(cwd=config.workspace_root)
    repo = config.repository or "workspace-repo"
    idempotency_key = compute_idempotency_key(
        org_id=config.organization_id or "",
        repo=repo,
        branch=branch,
        commit_sha=commit_sha,
        tag=f"TASK_CREATE:{external_source}:{external_id or ''}",
        summary=title.strip(),
    )

    body: dict[str, Any] = {
        "title": title.strip()[:240],
        "description": description[:2000],
        "externalSource": external_source,
        "verificationTier": tier,
    }
    if external_id:
        body["externalId"] = str(external_id).strip()[:80]
    if external_url:
        body["externalUrl"] = str(external_url).strip()[:500]
    if proof:
        body["verificationProof"] = str(proof).strip()[:500]
    parent_id = getattr(args, "parent_id", None) or getattr(args, "parent", None)
    if parent_id:
        body["parentTaskId"] = str(parent_id).strip()
        body["externalParentRef"] = str(parent_id).strip()
    project = str(getattr(args, "project", None) or config.project_name or "").strip()
    if project:
        body["project"] = project[:160]
    if config.config_path is not None and config.repository:
        # Only a bound folder's repository: a scratch folder's name is not a repository.
        body["repository"] = str(config.repository)[:160]
    if assignee_id:
        body["assigneeMembershipId"] = assignee_id
    if config.organization_id:
        body["organizationId"] = config.organization_id

    resp = client.request(
        "POST",
        "/api/v1/tasks",
        json_body=body,
        idempotency_key=idempotency_key,
        spool_on_offline=True,
    )
    task_obj = resp.data.get("task") if isinstance(resp.data.get("task"), dict) else {}
    task_id = task_obj.get("id") or resp.data.get("id")
    # The server returns the existing task, with `deduplicated: true`, when one with the same
    # title was created in the last 10 seconds: nothing new was created.
    # A spooled call's `deduplicated` means "already queued offline", not an existing task.
    reused = bool(resp.ok and not resp.spooled and resp.data.get("deduplicated"))
    out = {
        **resp.data,
        "taskId": task_id,
        "reused": reused,
        "idempotencyKey": idempotency_key,
        "apiUrl": config.api_url,
    }
    if warnings:
        out["warnings"] = warnings
    human_lines = [
        f"[SPOOLED] Queued task creation: {title.strip()}"
        if resp.spooled
        else f"Reused task {task_id} (a task with this title was created moments ago): {title.strip()}"
        if reused
        else f"Created task {task_id}: {title.strip()}"
        if resp.ok
        else f"Error creating task: {format_response_error(resp.data, resp.error)[len('Error: '):]}"
    ]
    human_lines.extend(f"Warning: {w}" for w in warnings)
    emit_output(out, human_lines, force_json=force_json, stdout_stream=stdout_stream)
    return resp.exit_code


def _current_task_status(client: BridgeClient, task_ref: str) -> str | None:
    """The task's status on the board (matched by id or external id), or None if unknown."""
    resp = client.request("GET", "/api/v1/tasks", require_auth=False)
    if not resp.ok or not isinstance(resp.data.get("tasks"), list):
        return None
    for item in resp.data["tasks"]:
        if isinstance(item, dict) and task_ref in (str(item.get("id") or ""), str(item.get("externalId") or "")):
            return str(item.get("status") or "").upper() or None
    return None


def handle_tasks_update(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Update a WorkspaceTask status, parent link, or rationale via PATCH /api/v1/tasks."""
    task_id = str(getattr(args, "task_id", "") or "").strip()
    if not task_id:
        emit_output(
            {"ok": False, "error": "TASK_ID_REQUIRED", "message": "taskId is required."},
            "Error: taskId is required.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    body: dict[str, Any] = {"taskId": task_id}
    status_val = getattr(args, "status", None)
    if status_val:
        body["status"] = str(status_val).strip().upper()
    parent_id = getattr(args, "parent_id", None)
    if parent_id is None:
        parent_id = getattr(args, "parent", None)
    if parent_id is not None:
        # Deliberate null: `--parent ""` clears the link, and the PATCH schema takes
        # `.nullable()` for both fields. This is the one place the CLI sends null on purpose,
        # so `""` must not be collapsed to "not given" above.
        body["parentTaskId"] = str(parent_id).strip() or None
        body["externalParentRef"] = str(parent_id).strip() or None
    # An empty --reason sends nothing, so it can never clear a saved decisionRationale.
    reason = str(getattr(args, "reason", None) or "").strip()
    if reason:
        # A note joins the task's context-note history; it no longer overwrites the AI judge's
        # verification reasoning (aiJudgeReasoning) with each update.
        note: dict[str, Any] = {"note": reason[:5000]}
        author = str(config.user_name or config.user_email or "").strip()
        if author:
            note["authorName"] = author
        body["contextNote"] = note
        blocked = body.get("status") == "BLOCKED_ON_DECISION" or (
            "status" not in body
            and config.is_authenticated
            and _current_task_status(client, task_id) == "BLOCKED_ON_DECISION"
        )
        if blocked:
            # Why it is blocked: the server copies this onto the task's blocked children.
            body["decisionRationale"] = reason[:500]
    tier = getattr(args, "tier", None)
    if tier:
        body["verificationTier"] = str(tier).strip().upper()
    if config.user_email:
        body["actorEmail"] = config.user_email
    if config.organization_id:
        body["organizationId"] = config.organization_id

    resp = client.request("PATCH", "/api/v1/tasks", json_body=body)
    task_obj = resp.data.get("task") if isinstance(resp.data.get("task"), dict) else {}
    out = {**resp.data, "taskId": task_obj.get("id") or task_id, "apiUrl": config.api_url}
    human = (
        f"Updated task {task_id} (status={task_obj.get('status') or body.get('status', 'unchanged')}, parent={task_obj.get('externalParentRef') or body.get('externalParentRef')})"
        if resp.ok
        else f"Error updating task {task_id}: {resp.error}"
    )
    emit_output(out, human, force_json=force_json, stdout_stream=stdout_stream)
    return resp.exit_code


def handle_tasks_cancel(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Cancel one or more duplicate/superseded WorkspaceTasks via PATCH /api/v1/tasks."""
    raw_ids = getattr(args, "task_ids", None) or []
    if isinstance(raw_ids, str):
        raw_ids = [raw_ids]
    task_ids = [str(tid).strip() for tid in raw_ids if str(tid).strip()]
    if not task_ids:
        emit_output(
            {"ok": False, "error": "TASK_ID_REQUIRED", "message": "At least one taskId is required."},
            "Error: At least one taskId is required.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    reason = str(getattr(args, "reason", "") or "Canceled via Bridge CLI").strip()[:500]
    canceled: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for tid in task_ids:
        body: dict[str, Any] = {
            "taskId": tid,
            "status": "CANCELED",
            "aiJudgeReasoning": reason,
        }
        if config.user_email:
            body["actorEmail"] = config.user_email
        if config.organization_id:
            body["organizationId"] = config.organization_id
        resp = client.request("PATCH", "/api/v1/tasks", json_body=body)
        if resp.ok:
            task_obj = resp.data.get("task") if isinstance(resp.data.get("task"), dict) else {}
            canceled.append({
                "taskId": tid,
                "status": task_obj.get("status", "CANCELED"),
                "title": task_obj.get("title", ""),
            })
        else:
            errors.append({"taskId": tid, "error": resp.error})

    ok = len(errors) == 0
    payload = {
        "ok": ok,
        "canceledCount": len(canceled),
        "canceled": canceled,
        "errors": errors,
        "reason": reason,
    }
    human_lines = [
        f"Canceled {tid} ({item.get('title', '')})" for item in canceled for tid in [item.get("taskId")]
    ]
    for err in errors:
        human_lines.append(f"Error canceling {err['taskId']}: {err['error']}")
    emit_output(payload, human_lines or "No tasks canceled.", force_json=force_json, stdout_stream=stdout_stream)
    return EXIT_OK if ok else EXIT_ERROR




def handle_tasks_start(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Fetch task from Bridge, verify not blocked by Decision, checkout feat/<taskId>-<slug>, and bind .bridge/state.json."""
    task_id = str(getattr(args, "task_id", "")).strip()
    if not task_id:
        emit_output(
            {"ok": False, "error": "TASK_ID_REQUIRED"},
            "Error: taskId is required.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    task_title: str | None = getattr(args, "slug", None)
    task_status = "TODO"
    target_task: dict[str, Any] | None = None
    task_map: dict[str, dict[str, Any]] = {}

    warnings: list[str] = []
    server_checked = False
    # Look the task up when this machine can reach Bridge. Without a key, or offline, the branch is
    # still bound locally, and the result says the task was neither checked nor marked started.
    if config.is_authenticated and config.is_work_context:
        resp = client.request("GET", "/api/v1/tasks", require_auth=False)
        if not resp.ok and not _server_unreachable(resp.status_code):
            emit_output(
                {**resp.data, "ok": False, "taskId": task_id},
                f"Error looking up task {task_id}: {format_response_error(resp.data, resp.error)[len('Error: '):]}",
                force_json=force_json,
                stdout_stream=stdout_stream,
            )
            return resp.exit_code or EXIT_ERROR
        if not resp.ok:
            warnings.append(
                f"Bridge is unreachable or busy ({resp.error or f'HTTP {resp.status_code}'}): "
                f"task {task_id} was not checked or marked IN_PROGRESS (bound on this machine only)."
            )
        if resp.ok and isinstance(resp.data.get("tasks"), list):
            server_checked = True
            for item in resp.data["tasks"]:
                if isinstance(item, dict):
                    tid = str(item.get("id") or "")
                    ext_id = str(item.get("externalId") or "")
                    if tid:
                        task_map[tid] = item
                    if ext_id:
                        task_map[ext_id] = item
                    if (tid == task_id or ext_id == task_id) and target_task is None:
                        target_task = item
                        task_title = task_title or str(item.get("title") or "")
                        task_status = str(item.get("status") or "TODO").upper()

    if server_checked and target_task is None:
        payload = {
            "ok": False,
            "error": "TASK_NOT_FOUND",
            "taskId": task_id,
            "message": (
                f"No open task '{task_id}' in this organization (by id or external id). "
                "Check the id with 'brg tasks list'; canceled tasks are not started."
            ),
        }
        emit_output(
            payload,
            f"Error: TASK_NOT_FOUND: no open task '{task_id}'. Check the id with 'brg tasks list'.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    if target_task:
        curr_task = target_task
        visited_ancestors: set[str] = set()
        while curr_task:
            parent_ref = curr_task.get("parentTaskId") or curr_task.get("externalParentRef")
            if not parent_ref or str(parent_ref) in visited_ancestors:
                break
            visited_ancestors.add(str(parent_ref))
            parent_task = task_map.get(str(parent_ref))
            if parent_task:
                if str(parent_task.get("status") or "").upper() == "BLOCKED_ON_DECISION":
                    payload = {
                        "ok": False,
                        "blocked": True,
                        "error": "PARENT_TASK_BLOCKED_ON_DECISION",
                        "taskId": task_id,
                        "parentTaskId": parent_task.get("id") or str(parent_ref),
                        "status": "BLOCKED_ON_DECISION",
                        "message": f"Task '{task_id}' cannot be started because ancestor task '{parent_task.get('id') or parent_ref}' is BLOCKED_ON_DECISION. Resolve the open Decision Card before starting.",
                    }
                    emit_output(
                        payload,
                        f"BLOCKED: Ancestor task '{parent_task.get('id') or parent_ref}' has status BLOCKED_ON_DECISION.",
                        force_json=force_json,
                        stdout_stream=stdout_stream,
                    )
                    return EXIT_CONCURRENCY_BLOCK
                curr_task = parent_task
            else:
                break

    if task_status == "BLOCKED_ON_DECISION":
        payload = {
            "ok": False,
            "blocked": True,
            "error": "BLOCKED_ON_DECISION",
            "taskId": task_id,
            "status": task_status,
            "message": f"Task '{task_id}' is currently BLOCKED_ON_DECISION. Resolve the open Decision Card before starting.",
        }
        emit_output(
            payload,
            f"BLOCKED: Task '{task_id}' has status BLOCKED_ON_DECISION.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_CONCURRENCY_BLOCK

    # Decide whether the board should move. Only a task that has not started yet is marked
    # IN_PROGRESS: starting a branch for a finished (DONE or verified) task must not quietly reopen
    # it on everyone's board. --reopen says that is what is wanted.
    reopen = bool(getattr(args, "reopen", False))
    should_patch = False
    if target_task is not None:
        finished = task_status == "DONE" or _task_is_verified(target_task)
        if task_status == "IN_PROGRESS":
            should_patch = False
        elif finished:
            should_patch = reopen
            if not reopen:
                state = "DONE" if task_status == "DONE" else f"verified ({target_task.get('verificationTier')})"
                warnings.append(
                    f"Task {task_id} is {state}; it was not reopened in Bridge. "
                    "Pass --reopen to mark it IN_PROGRESS again."
                )
        else:
            # BACKLOG, TODO or any other not-started status (blocked tasks were refused above, and
            # the default list never returns canceled ones).
            should_patch = True
    elif not warnings:
        warnings.append(
            f"No API key or unbound folder: task {task_id} was not checked or marked IN_PROGRESS in Bridge "
            "(the branch is bound on this machine only)."
        )

    slug = _slugify(getattr(args, "slug", None) or task_title or task_id)
    branch_name = getattr(args, "branch", None) or f"feat/{task_id}-{slug}"
    worktree_path: str | None = None

    # Git first: a git failure then leaves the board untouched and nothing bound on this machine.
    git_dir = config.workspace_root / ".git"
    if git_dir.exists() and not getattr(args, "no_checkout", False):
        if getattr(args, "worktree", False):
            wt_dir = config.workspace_root / ".worktrees" / f"{task_id}-{slug}"
            wt_dir.parent.mkdir(parents=True, exist_ok=True)
            git_err = _run_git_steps(
                config.workspace_root,
                [
                    ["git", "worktree", "add", "-b", branch_name, str(wt_dir)],
                    ["git", "worktree", "add", str(wt_dir), branch_name],
                ],
            )
            if git_err is None:
                worktree_path = str(wt_dir)
                hydrate_worktree_config(config, wt_dir)
        else:
            git_err = _run_git_steps(
                config.workspace_root,
                [
                    ["git", "checkout", "-b", branch_name],
                    ["git", "checkout", branch_name],
                ],
            )
        if git_err is not None:
            emit_output(
                {
                    "ok": False,
                    "error": "GIT_FAILED",
                    "taskId": task_id,
                    "branch": branch_name,
                    "gitError": git_err,
                    "serverStatusUpdated": False,
                    "message": f"git could not switch to '{branch_name}': {git_err}",
                },
                f"Error: git could not switch to '{branch_name}': {git_err}\n"
                f"  Task {task_id} was not marked IN_PROGRESS and the branch was not bound.",
                force_json=force_json,
                stdout_stream=stdout_stream,
            )
            return EXIT_ERROR

    server_status_updated = False
    if should_patch and target_task is not None:
        patch_body: dict[str, Any] = {
            "taskId": str(target_task.get("id") or task_id),
            "status": "IN_PROGRESS",
            "claimAssignee": True,
        }
        if config.user_email:
            patch_body["actorEmail"] = config.user_email
        if config.organization_id:
            patch_body["organizationId"] = config.organization_id
        patch_resp = client.request("PATCH", "/api/v1/tasks", json_body=patch_body)
        if not patch_resp.ok:
            emit_output(
                {**patch_resp.data, "ok": False, "taskId": task_id, "branch": branch_name},
                f"Error marking task {task_id} IN_PROGRESS: "
                f"{format_response_error(patch_resp.data, patch_resp.error)[len('Error: '):]}"
                f" (branch '{branch_name}' was not bound)",
                force_json=force_json,
                stdout_stream=stdout_stream,
            )
            return patch_resp.exit_code or EXIT_ERROR
        server_status_updated = True
        task_status = "IN_PROGRESS"

    bound = bind_branch_state(
        config,
        branch_name,
        task_id=task_id,
        job_id=getattr(args, "job", None),
        title=task_title or slug,
        worktree_path=worktree_path,
    )

    payload = {
        "ok": True,
        "taskId": task_id,
        "branch": branch_name,
        "worktreePath": worktree_path,
        "boundState": bound,
        "statePath": str(config.state_path),
        "serverChecked": server_checked,
        "serverStatusUpdated": server_status_updated,
    }
    if target_task is not None:
        payload["status"] = task_status
    if target_task is not None and server_checked and config.is_authenticated and config.is_work_context and not bool(getattr(args, "no_capsule", False)):
        resolved_tid = str(target_task.get("id") or task_id)
        cap_params: dict[str, Any] = {"taskId": resolved_tid, "compile": "1"}
        if config.organization_id:
            cap_params["organizationId"] = config.organization_id
        cap_resp = client.request("GET", "/api/v1/fleet/capsules", params=cap_params, require_auth=False)
        cap_obj = cap_resp.data.get("capsule") if cap_resp.ok and isinstance(cap_resp.data.get("capsule"), dict) else None
        if isinstance(cap_obj, dict) and (cap_obj.get("id") or cap_obj.get("goalSummary") or cap_obj.get("compiledMarkdown")):
            cap_summary = _extract_capsule_summary(cap_obj, resolved_tid, config.api_url)
            payload["capsule"] = cap_obj
            payload["capsuleSummary"] = cap_summary
    if warnings:
        payload["warnings"] = warnings
    human_lines = [
        f"Started task {task_id} on branch '{branch_name}'"
        + (" (marked IN_PROGRESS in Bridge)" if server_status_updated else ""),
        f"  State Bound : {config.state_path} ({branch_name} -> {task_id})",
    ]
    if worktree_path:
        human_lines.append(f"  Worktree    : {worktree_path}")
    if "capsuleSummary" in payload:
        human_lines.extend(_format_capsule_start_lines(payload["capsuleSummary"]))
    human_lines.extend(f"Warning: {w}" for w in warnings)

    emit_output(payload, human_lines, force_json=force_json, stdout_stream=stdout_stream)
    return EXIT_OK


def handle_tasks_verify(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdin_stream: Any = None,
    stdout_stream: Any = None,
) -> int:
    """Ingest a bounded (<=280 char) verification fact for two-sided task reconciliation."""
    branch = detect_git_branch(cwd=config.workspace_root)
    branch_state = get_branch_state(config, branch=branch)

    raw_task_id = getattr(args, "task_id", None) or branch_state.get("taskId")
    if not raw_task_id:
        emit_output(
            {
                "ok": False,
                "error": "TASK_ID_REQUIRED",
                "message": "Provide a taskId or run on a branch bound via 'bridge tasks start'.",
            },
            "Error: taskId is required.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    raw_statement = resolve_stdin_or_arg(getattr(args, "statement", None), stdin_stream=stdin_stream)
    if not raw_statement:
        emit_output(
            {"ok": False, "error": "STATEMENT_REQUIRED", "message": "Fact statement is required."},
            "Error: Fact statement is required.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    bounded_statement = raw_statement[:280]
    kind = str(getattr(args, "kind", "OUTCOME") or "OUTCOME").strip().upper()
    confidence = int(getattr(args, "confidence", 90) or 90)
    commit_sha = detect_git_commit_sha(cwd=config.workspace_root)
    repo = config.repository or "workspace-repo"

    idempotency_key = compute_idempotency_key(
        org_id=config.organization_id or "",
        repo=repo,
        branch=branch,
        commit_sha=commit_sha,
        tag=f"FACT:{kind}:{raw_task_id}",
        summary=bounded_statement,
    )

    fact_item: dict[str, Any] = {
        "kind": kind,
        "statement": bounded_statement,
        "confidence": confidence,
        "ticketRefs": [str(raw_task_id)],
        "repoRefs": [repo],
        "source": {
            "sourceProvider": "bridge-cli",
            "sourceObjectId": f"verify_{raw_task_id}_{idempotency_key[:12]}",
        },
    }
    body: dict[str, Any] = {
        "facts": [fact_item],
        "idempotencyKey": idempotency_key,
    }
    if config.organization_id:
        body["organizationId"] = config.organization_id

    resp = client.request(
        "POST",
        "/api/v1/ingest/facts",
        json_body=body,
        idempotency_key=idempotency_key,
        spool_on_offline=True,
    )
    out = {
        **resp.data,
        "taskId": raw_task_id,
        "statement": bounded_statement,
        "idempotencyKey": idempotency_key,
    }
    human = (
        f"[SPOOLED] Fact verification queued for {raw_task_id}: {bounded_statement}"
        if resp.spooled
        else f"Verified task {raw_task_id} ({kind}): {bounded_statement}"
        if resp.ok
        else f"Error verifying task {raw_task_id}: {resp.error}"
    )
    emit_output(out, human, force_json=force_json, stdout_stream=stdout_stream)
    return resp.exit_code


def handle_jobs_list(
    args: Any,
    _config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """List dispatched agent jobs from /api/v1/fleet/jobs."""
    params: dict[str, Any] = {}
    if getattr(args, "status", None):
        params["status"] = str(args.status).upper()
    if getattr(args, "task", None):
        params["taskId"] = args.task

    resp = client.request("GET", "/api/v1/fleet/jobs", params=params)
    jobs = resp.data.get("jobs", []) if isinstance(resp.data.get("jobs"), list) else []
    rows = [
        [
            j.get("id", ""),
            j.get("status", ""),
            j.get("taskId", ""),
            j.get("agentHarness", ""),
            ",".join(j.get("claimedGlobs", [])) if isinstance(j.get("claimedGlobs"), list) else "-",
        ]
        for j in jobs
        if isinstance(j, dict)
    ]
    table = (
        format_table(["JOB_ID", "STATUS", "TASK_ID", "HARNESS", "CLAIMED_GLOBS"], rows)
        if resp.ok
        else format_response_error(resp.data, resp.error)
    )
    emit_output(resp.data, table, force_json=force_json, stdout_stream=stdout_stream)
    return resp.exit_code


def _normalize_str_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    return [item.strip() for item in str(raw).split(",") if item.strip()]


def handle_jobs_dispatch(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Create a ContextCapsule (if not provided) and dispatch a queued AgentJob via POST /api/v1/fleet/jobs."""
    branch = detect_git_branch(cwd=config.workspace_root, env=config.env)
    branch_state = get_branch_state(config, branch=branch)
    task_id = str(
        getattr(args, "task_flag", None)
        or getattr(args, "task_id", None)
        or branch_state.get("taskId")
        or ""
    ).strip()
    if not task_id:
        emit_output(
            {
                "ok": False,
                "error": "TASK_ID_REQUIRED",
                "message": "Provide a taskId or run on a branch bound via 'bridge tasks start'.",
            },
            "Error: taskId is required.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    capsule_id = str(getattr(args, "capsule", "") or "").strip()
    goal_summary = str(getattr(args, "goal", "") or f"Execute task {task_id}").strip()
    verify_cmd = str(getattr(args, "verify_cmd", None) or "npm test").strip()
    harness = str(getattr(args, "harness", None) or "claude-code").strip()
    raw_frozen = getattr(args, "frozen_globs", None) or "prisma/migrations/**"
    frozen_globs = _normalize_str_list(raw_frozen)

    if not capsule_id:
        cap_body: dict[str, Any] = {
            "taskId": task_id,
            "goalSummary": goal_summary,
            "frozenGlobs": frozen_globs,
            "verificationCommand": verify_cmd,
        }
        if getattr(args, "markdown", None):
            cap_body["compiledMarkdown"] = str(args.markdown)
        if config.organization_id:
            cap_body["organizationId"] = config.organization_id

        cap_resp = client.request("POST", "/api/v1/fleet/capsules", json_body=cap_body)
        if not cap_resp.ok:
            emit_output(
                cap_resp.data,
                f"Error creating context capsule for task {task_id}: {cap_resp.error}",
                force_json=force_json,
                stdout_stream=stdout_stream,
            )
            return cap_resp.exit_code
        cap_obj = cap_resp.data.get("capsule") if isinstance(cap_resp.data.get("capsule"), dict) else {}
        capsule_id = str(cap_obj.get("id") or cap_resp.data.get("capsuleId") or "").strip()

    dispatch_body: dict[str, Any] = {
        "action": "dispatch",
        "taskId": task_id,
        "contextCapsuleId": capsule_id,
        "agentHarness": harness,
    }
    if config.organization_id:
        dispatch_body["organizationId"] = config.organization_id

    resp = client.request("POST", "/api/v1/fleet/jobs", json_body=dispatch_body)
    job_id = resp.data.get("jobId") or (
        resp.data.get("job", {}).get("id") if isinstance(resp.data.get("job"), dict) else None
    )
    out = {
        **resp.data,
        "taskId": task_id,
        "contextCapsuleId": capsule_id,
        "jobId": job_id,
        "agentHarness": harness,
    }
    human = (
        f"Dispatched job {job_id} for task {task_id} (capsule: {capsule_id}, harness: {harness})."
        if resp.ok
        else f"Error dispatching job for task {task_id}: {resp.error}"
    )
    emit_output(out, human, force_json=force_json, stdout_stream=stdout_stream)
    return resp.exit_code


def handle_jobs_claim(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Atomically claim a queued agent job (/api/v1/fleet/jobs action=claim); exits code 2 on 409 conflict."""
    job_id = str(getattr(args, "job_id", "")).strip()
    if not job_id:
        emit_output(
            {"ok": False, "error": "JOB_ID_REQUIRED"},
            "Error: jobId is required.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    runtime = detect_runtime_context(
        cwd=config.workspace_root,
        env=config.env,
        explicit_agent=getattr(args, "agent", None),
        api_key=config.api_key,
    )
    branch = getattr(args, "branch", None) or detect_git_branch(cwd=config.workspace_root, env=config.env)
    raw_globs = getattr(args, "globs", None) or "src/**"
    globs = _normalize_str_list(raw_globs)

    body: dict[str, Any] = {
        "action": "claim",
        "jobId": job_id,
        "repository": config.repository or runtime["repository"],
        "worktreeBranch": branch,
        "claimedGlobs": globs,
        "agentId": runtime["agentId"],
        "modelName": runtime["modelName"],
    }
    if getattr(args, "ttl", None) is not None:
        body["ttlMinutes"] = int(args.ttl)
    if config.organization_id:
        body["organizationId"] = config.organization_id

    resp = client.request("POST", "/api/v1/fleet/jobs", json_body=body)
    if resp.ok:
        job_obj = resp.data.get("job") if isinstance(resp.data.get("job"), dict) else {}
        task_id = job_obj.get("taskId") or resp.data.get("taskId")
        bind_branch_state(config, branch, task_id=task_id, job_id=job_id)

    human = (
        f"Claimed job {job_id} on branch '{branch}' (globs: {', '.join(globs)})."
        if resp.ok
        else f"CONFLICT / ERROR claiming job {job_id}: {resp.data.get('message') or resp.error}"
    )
    emit_output(resp.data, human, force_json=force_json, stdout_stream=stdout_stream)
    return resp.exit_code


def handle_jobs_complete(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Complete a claimed agent job (/api/v1/fleet/jobs action=complete)."""
    branch = detect_git_branch(cwd=config.workspace_root, env=config.env)
    branch_state = get_branch_state(config, branch=branch)
    job_id = str(getattr(args, "job_id", None) or branch_state.get("jobId") or "").strip()
    if not job_id:
        emit_output(
            {
                "ok": False,
                "error": "JOB_ID_REQUIRED",
                "message": "Provide a jobId or run on a branch with a bound jobId in .bridge/state.json.",
            },
            "Error: jobId is required.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    runtime = detect_runtime_context(cwd=config.workspace_root, env=config.env, api_key=config.api_key)
    files_raw = getattr(args, "files", None)
    files_modified = _normalize_str_list(files_raw)

    body: dict[str, Any] = {
        "action": "complete",
        "jobId": job_id,
        "agentId": runtime["agentId"],
        "receiptSummary": {
            "filesModified": files_modified,
            "verificationPassed": not bool(getattr(args, "failed", False)),
            "notes": getattr(args, "notes", None) or "Completed via bridge CLI",
        },
    }
    # The server's fields are `.optional()`, not `.nullable()`: an absent value is left out, never null.
    commit_sha = getattr(args, "commit", None) or runtime["commitSha"]
    if commit_sha:
        body["commitSha"] = str(commit_sha)
    pr_url = getattr(args, "pr", None)
    if pr_url:
        body["prUrl"] = str(pr_url)
    if config.organization_id:
        body["organizationId"] = config.organization_id

    resp = client.request("POST", "/api/v1/fleet/jobs", json_body=body)
    human = (
        f"Completed job {job_id}."
        if resp.ok
        else f"Error completing job {job_id}: {resp.error}"
    )
    emit_output({**resp.data, "apiUrl": config.api_url}, human, force_json=force_json, stdout_stream=stdout_stream)
    return resp.exit_code


def _infer_capsule_task_kind(cap: dict[str, Any]) -> str:
    raw = str(cap.get("taskKind") or "").strip().lower()
    if raw in ("engineering", "ops"):
        return raw
    md = str(cap.get("compiledMarkdown") or "")
    if "ops" in md.lower() and "task kind" in md.lower():
        if re.search(r"task\s*kind[^\n]*\bops\b", md, re.IGNORECASE):
            return "ops"
    proj = cap.get("project") if isinstance(cap.get("project"), dict) else {}
    if proj.get("repositoryFullName"):
        return "engineering"
    verify = str(cap.get("verificationCommand") or "").strip().lower()
    if any(k in verify for k in ("test", "pytest", "vitest", "tsc", "npm", "cargo", "go ")):
        return "engineering"
    return "ops" if md and "ops" in md.lower() and "engineering" not in md.lower() else "engineering"


def _extract_markdown_bullets(md: str, heading_pattern: str) -> list[str]:
    if not md:
        return []
    lines = md.splitlines()
    in_section = False
    bullets: list[str] = []
    for line in lines:
        stripped = line.strip()
        if re.match(r"^#{1,4}\s+", stripped):
            if in_section:
                break
            if re.search(heading_pattern, stripped, re.IGNORECASE):
                in_section = True
            continue
        if in_section and re.match(r"^[-*•]\s+", stripped):
            bullets.append(re.sub(r"^[-*•]\s+", "", stripped).strip())
        elif in_section and re.match(r"^\d+\.\s+", stripped):
            bullets.append(re.sub(r"^\d+\.\s+", "", stripped).strip())
    return bullets


def _extract_capsule_summary(cap: dict[str, Any], task_id: str, api_url: str) -> dict[str, Any]:
    resolved_tid = str(cap.get("taskId") or task_id).strip()
    version = int(cap.get("version") or 1)
    task_kind = _infer_capsule_task_kind(cap)
    base_url = (api_url or "https://bridge.xray.tech").rstrip("/")
    canonical_url = f"{base_url}/tasks/{resolved_tid}" if resolved_tid else base_url
    md = str(cap.get("compiledMarkdown") or "").strip()

    rules = cap.get("proceduralRules") if isinstance(cap.get("proceduralRules"), dict) else {}
    raw_dod = cap.get("acceptanceCriteria") or rules.get("acceptanceCriteria") or rules.get("definitionOfDone")
    dod = [str(item).strip() for item in raw_dod if str(item).strip()] if isinstance(raw_dod, list) else []
    if not dod:
        dod = _extract_markdown_bullets(md, r"definition\s+of\s+done|acceptance\s+criteria")

    raw_blockers = cap.get("openBlockers") or rules.get("openBlockers") or rules.get("openBlockingDecisions")
    blockers = [str(item).strip() for item in raw_blockers if str(item).strip()] if isinstance(raw_blockers, list) else []
    if not blockers:
        blockers = _extract_markdown_bullets(md, r"open\s+block|blocking\s+decision")

    raw_citations = cap.get("episodicCitations")
    citations = raw_citations if isinstance(raw_citations, list) else []

    frozen = cap.get("frozenGlobs")
    frozen_globs = [str(g) for g in frozen] if isinstance(frozen, list) else []

    return {
        "capsuleId": cap.get("id"),
        "taskId": resolved_tid,
        "version": version,
        "taskKind": task_kind,
        "goalSummary": str(cap.get("goalSummary") or "").strip(),
        "verificationCommand": str(cap.get("verificationCommand") or "").strip(),
        "frozenGlobs": frozen_globs,
        "definitionOfDone": dod,
        "openBlockers": blockers,
        "citationCount": len(citations),
        "citations": citations,
        "canonicalUrl": canonical_url,
    }


def _format_capsule_start_lines(summary: dict[str, Any]) -> list[str]:
    lines = [
        f"  Capsule v{summary.get('version', 1)} [{summary.get('taskKind', 'engineering')}] : {summary.get('canonicalUrl', '')}"
    ]
    if summary.get("goalSummary"):
        lines.append(f"  Goal        : {summary['goalSummary']}")
    if summary.get("verificationCommand"):
        lines.append(f"  Verify Cmd  : {summary['verificationCommand']}")
    if summary.get("frozenGlobs"):
        lines.append(f"  Frozen Globs: {', '.join(summary['frozenGlobs'])}")
    dod = summary.get("definitionOfDone") or []
    if dod:
        lines.append(f"  DoD ({len(dod)})     : {dod[0]}" + (f" (+{len(dod) - 1} more)" if len(dod) > 1 else ""))
    blockers = summary.get("openBlockers") or []
    if blockers:
        lines.append(f"  Blockers    : {len(blockers)} open")
    return lines


def _format_capsule_human(summary: dict[str, Any], compiled_markdown: str, task_id: str) -> str:
    header = f"Capsule v{summary.get('version', 1)} [{summary.get('taskKind', 'engineering')}] · {summary.get('canonicalUrl', '')}"
    if compiled_markdown:
        if summary.get("canonicalUrl") and summary["canonicalUrl"] not in compiled_markdown:
            return f"{header}\n\n{compiled_markdown}"
        return compiled_markdown
    lines = [header]
    if summary.get("goalSummary"):
        lines.append(f"Goal: {summary['goalSummary']}")
    dod = summary.get("definitionOfDone") or []
    if dod:
        lines.append("Definition of Done:")
        lines.extend(f"  - {item}" for item in dod)
    blockers = summary.get("openBlockers") or []
    if blockers:
        lines.append("Open Blockers:")
        lines.extend(f"  - {item}" for item in blockers)
    cits = summary.get("citations") or []
    if cits:
        lines.append(f"Citations ({len(cits)}):")
        for c in cits[:5]:
            if isinstance(c, dict):
                stmt = c.get("statement") or c.get("quote") or c.get("title") or str(c)
                src = c.get("sourceLabel") or c.get("sourceProvider") or ""
                lines.append(f"  - [{src}] {stmt}" if src else f"  - {stmt}")
            else:
                lines.append(f"  - {c}")
    if summary.get("verificationCommand"):
        lines.append(f"Verify: {summary['verificationCommand']}")
    if summary.get("frozenGlobs"):
        lines.append(f"Frozen Globs: {', '.join(summary['frozenGlobs'])}")
    return "\n".join(lines) if len(lines) > 1 else f"Compiled capsule for task {task_id} (v{summary.get('version', 1)})."


def _resolve_capsule_task_ref(
    raw_ref: str,
    config: BridgeConfig,
    client: BridgeClient,
) -> tuple[str, dict[str, Any] | None]:
    """Resolve a task ID, external ID, or search phrase via GET /api/v1/tasks."""
    ref = raw_ref.strip()
    if not ref:
        return "", None
    looks_like_id = " " not in ref and (ref.startswith(("cm", "task_", "t_")) or re.match(r"^[A-Z]+-\d+$", ref))
    if looks_like_id or not (config.is_authenticated and config.is_work_context):
        return ref, None
    resp = client.request("GET", "/api/v1/tasks", require_auth=False)
    tasks = resp.data.get("tasks", []) if resp.ok and isinstance(resp.data.get("tasks"), list) else []
    if not tasks:
        return ref, None
    ref_lower = ref.lower()
    for t in tasks:
        if not isinstance(t, dict):
            continue
        if str(t.get("id") or "").lower() == ref_lower or str(t.get("externalId") or "").lower() == ref_lower:
            return str(t.get("id") or ref), t
    matches = [
        t for t in tasks
        if isinstance(t, dict) and ref_lower in str(t.get("title") or "").lower()
    ]
    if not matches:
        return ref, None
    matches.sort(key=lambda t: str(t.get("status") or "").upper() in ("DONE", "CANCELED"))
    chosen = matches[0]
    return str(chosen.get("id") or ref), chosen


def handle_tasks_capsule(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Compile or fetch a grounded Execution Context Capsule for a task (/api/v1/fleet/capsules)."""
    compile_all = bool(getattr(args, "compile_all", False))
    recompile = bool(getattr(args, "recompile", False))
    prefer_get = bool(getattr(args, "prefer_get", False))
    branch = detect_git_branch(cwd=config.workspace_root, env=config.env)
    branch_state = get_branch_state(config, branch=branch)
    raw_ref = str(getattr(args, "task_id", None) or branch_state.get("taskId") or "").strip()

    if not compile_all and not raw_ref:
        emit_output(
            {
                "ok": False,
                "error": "TASK_ID_REQUIRED",
                "message": "Provide a taskId or search phrase, pass --compile-all, or run on a branch bound via 'brg tasks start'.",
            },
            "Error: taskId is required (or pass --compile-all).",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    matched_task: dict[str, Any] | None = None
    task_id = raw_ref
    if not compile_all and raw_ref:
        task_id, matched_task = _resolve_capsule_task_ref(raw_ref, config, client)

    raw_frozen = getattr(args, "frozen_globs", None)
    verify_cmd = getattr(args, "verify_cmd", None)

    body: dict[str, Any] = {}
    if compile_all:
        body["compileAllOpen"] = True
    else:
        body["taskId"] = task_id

    if raw_frozen:
        body["frozenGlobs"] = _normalize_str_list(raw_frozen)
    if verify_cmd:
        body["verificationCommand"] = str(verify_cmd).strip()
    if config.organization_id:
        body["organizationId"] = config.organization_id

    use_get_first = (
        prefer_get
        and not compile_all
        and not recompile
        and not raw_frozen
        and not verify_cmd
    )

    recompiled = False
    if use_get_first:
        params: dict[str, Any] = {"taskId": task_id, "compile": "1"}
        if config.organization_id:
            params["organizationId"] = config.organization_id
        resp = client.request("GET", "/api/v1/fleet/capsules", params=params)
        if not resp.ok or not isinstance(resp.data.get("capsule"), dict):
            resp = client.request("POST", "/api/v1/fleet/capsules", json_body=body)
            recompiled = bool(resp.ok)
    else:
        resp = client.request("POST", "/api/v1/fleet/capsules", json_body=body)
        recompiled = bool(resp.ok)
        if not resp.ok and task_id and not compile_all and not recompile:
            params = {"taskId": task_id, "compile": "1"}
            if config.organization_id:
                params["organizationId"] = config.organization_id
            resp = client.request("GET", "/api/v1/fleet/capsules", params=params)
            recompiled = False

    if compile_all:
        capsules = resp.data.get("capsules", []) if isinstance(resp.data.get("capsules"), list) else []
        human = (
            f"Compiled {len(capsules)} execution capsule(s) for active workspace tasks."
            if resp.ok
            else f"Error compiling capsules: {resp.error}"
        )
        emit_output(resp.data, human, force_json=force_json, stdout_stream=stdout_stream)
        return resp.exit_code

    cap = resp.data.get("capsule") if isinstance(resp.data.get("capsule"), dict) else {}
    summary = _extract_capsule_summary(cap, task_id, config.api_url)
    compiled_markdown = str(cap.get("compiledMarkdown") or "").strip()
    out_payload = {
        **resp.data,
        "taskId": summary["taskId"] or task_id,
        "taskKind": summary["taskKind"],
        "version": summary["version"],
        "canonicalUrl": summary["canonicalUrl"],
        "recompiled": recompiled,
        "capsuleSummary": summary,
    }
    if matched_task is not None:
        out_payload["matchedTask"] = {
            "id": matched_task.get("id"),
            "title": matched_task.get("title"),
            "status": matched_task.get("status"),
        }
    human = (
        _format_capsule_human(summary, compiled_markdown, task_id)
        if resp.ok
        else f"Error fetching capsule for task {task_id}: {resp.error}"
    )
    emit_output(out_payload, human, force_json=force_json, stdout_stream=stdout_stream)
    return resp.exit_code


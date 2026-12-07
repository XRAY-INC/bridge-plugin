"""Audit PR 13: the CLI and MCP match the server.

Per-call MCP config and identity (CLI-1, CLI-16, CLI-17, CLI-18, CLI-40), unbound task calls
(CLI-3), task project and assignee (CLI-4), no JSON nulls (CLI-5), the --flow shape (CLI-6),
decide check scope (CLI-7), worktree binding (CLI-8), BRIDGE_URL (CLI-9), seam list scope
(CLI-10), list errors (CLI-12), usage-error exit codes (CLI-13), claim failures (CLI-25),
top-level --repo/--url (CLI-26), key-rejection codes (CLI-28), the agent label (CLI-36) and the
CI docs (CLI-38). Every test uses a fake transport; nothing reaches a real Bridge server.
"""

from __future__ import annotations

import base64
import io
import json
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

from bridge_plugin.cli import run_cli
from bridge_plugin import mcp_server
from bridge_plugin.mcp_server import MCP_TOOLS, handle_jsonrpc_message
from bridge_plugin.runtime import (
    EXIT_AUTH_MISSING,
    EXIT_CONCURRENCY_BLOCK,
    EXIT_ERROR,
    EXIT_OK,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def McpSession(**kwargs: Any) -> Any:  # noqa: N802 - stands in for the class until it exists
    return mcp_server.McpSession(**kwargs)


class NonTTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return False


class TTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return True


def make_key(org: str, label: str | None = None) -> str:
    claims: dict[str, Any] = {"organizationId": org}
    if label:
        claims["label"] = label
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"xrkey_v1.{encoded}.signature"


class Recorder:
    """Fake transport: records each request and answers from a routing function."""

    def __init__(self, route: Any = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.route = route

    def __call__(self, req: Any, _timeout: float) -> tuple[int, bytes]:
        parsed = urllib.parse.urlparse(req.full_url)
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        call = {
            "method": req.get_method(),
            "url": req.full_url,
            "host": parsed.netloc,
            "path": parsed.path,
            "params": dict(urllib.parse.parse_qsl(parsed.query)),
            "headers": {k.lower(): v for k, v in req.header_items()},
            "body": body,
        }
        self.calls.append(call)
        if self.route is not None:
            status, payload = self.route(call)
        else:
            status, payload = 200, {"ok": True}
        return status, json.dumps(payload).encode("utf-8")


def bind(folder: Path, org: str, **extra: Any) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    cfg = folder / ".bridge" / "bridge.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"plugin": "bridge", "organizationId": org, **extra}), encoding="utf-8")
    return cfg


def base_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {"BRIDGE_CREDENTIALS_PATH": str(tmp_path / "creds.json")}
    env.update(extra)
    return env


def cli(argv: list[str], cwd: Path, env: dict[str, str], transport: Any = None, tty: bool = False) -> tuple[int, str]:
    out = TTYBuffer() if tty else NonTTYBuffer()
    code = run_cli(argv, cwd=cwd, env=env, stdout_stream=out, transport=transport)
    return code, out.getvalue()


def tool_call(session: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    resp = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        session=session,
    )
    assert resp is not None and "result" in resp, resp
    result = resp["result"]
    data = json.loads(result["content"][0]["text"])
    data["_isError"] = result["isError"]
    return data


def git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(path), check=True)
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), check=True, capture_output=True)


# ---------------------------------------------------------------------------
# CLI-1 / CLI-17: MCP config and identity are resolved per call
# ---------------------------------------------------------------------------


def test_cli1_mcp_tool_cwd_argument_switches_the_bound_org(tmp_path: Path) -> None:
    folder_a, folder_b = tmp_path / "a", tmp_path / "b"
    bind(folder_a, "org_a", repository="acme/a")
    cfg_b = bind(folder_b, "org_b", repository="acme/b")
    rec = Recorder(lambda c: (200, {"ok": True, "decisions": []}))
    session = McpSession(cwd=folder_a, env=base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a")), transport=rec)

    data = tool_call(session, "bridge_decide", {"action": "list", "cwd": str(folder_b)})

    assert rec.calls[-1]["headers"].get("x-organization-id") == "org_b"
    assert data["organizationId"] == "org_b"
    assert Path(data["configPath"]).resolve() == cfg_b.resolve()


def test_cli1_mcp_org_argument_overrides_the_folder(tmp_path: Path) -> None:
    folder_a = tmp_path / "a"
    bind(folder_a, "org_a", repository="acme/a")
    rec = Recorder(lambda c: (200, {"ok": True, "decisions": []}))
    session = McpSession(cwd=folder_a, env=base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a")), transport=rec)

    data = tool_call(session, "bridge_decide", {"action": "list", "org": "org_override"})

    assert rec.calls[-1]["headers"].get("x-organization-id") == "org_override"
    assert data["organizationId"] == "org_override"


def test_cli1_mcp_falls_back_to_claude_project_dir(tmp_path: Path) -> None:
    project = tmp_path / "project"
    bind(project, "org_project", repository="acme/project")
    rec = Recorder(lambda c: (200, {"ok": True, "decisions": []}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_project"), CLAUDE_PROJECT_DIR=str(project))
    session = McpSession(env=env, transport=rec)

    data = tool_call(session, "bridge_decide", {"action": "list"})

    assert data["organizationId"] == "org_project"
    assert rec.calls[-1]["headers"].get("x-organization-id") == "org_project"


def test_cli1_mcp_sees_brg_init_after_the_session_started(tmp_path: Path) -> None:
    folder = tmp_path / "late"
    folder.mkdir()
    rec = Recorder(lambda c: (200, {"ok": True, "decisions": []}))
    session = McpSession(cwd=folder, env=base_env(tmp_path, BRIDGE_API_KEY=make_key("org_late")), transport=rec)

    before = tool_call(session, "bridge_decide", {"action": "list"})
    assert before["error"] == "LOCAL_WORKSPACE_UNBOUND"
    assert rec.calls == []

    bind(folder, "org_late", repository="acme/late")
    after = tool_call(session, "bridge_decide", {"action": "list"})
    assert after.get("error") is None
    assert after["organizationId"] == "org_late"
    assert rec.calls and rec.calls[-1]["headers"].get("x-organization-id") == "org_late"


def test_cli17_mcp_identity_switch_applies_on_the_next_call_and_leaves_gitignore(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    # "bob" is a roster alias: since audit PR 14 (CLI-31) a bare word that the roster does not know
    # is refused rather than turned into <word>@<emailDomain>.
    bind(folder, "org_a", repository="acme/ws", emailDomain="acme.test", teamRoster=[{"handle": "bob", "name": "Bob"}])
    gitignore = folder / ".gitignore"
    gitignore.write_text("node_modules/\n", encoding="utf-8")
    (folder / ".git").mkdir()
    rec = Recorder()
    session = McpSession(cwd=folder, env=base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a")), transport=rec)

    switched = tool_call(session, "bridge_context", {"user": "bob"})
    assert switched["userEmail"] == "bob@acme.test"

    snapshot = tool_call(session, "bridge_context", {})
    assert snapshot["userEmail"] == "bob@acme.test"
    assert gitignore.read_text(encoding="utf-8") == "node_modules/\n"


def test_cli17_cli_session_identity_does_not_edit_gitignore(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/ws")
    gitignore = folder / ".gitignore"
    gitignore.write_text("dist/\n", encoding="utf-8")
    (folder / ".git").mkdir()

    code, _ = cli(["user", "carol@acme.test", "--session"], folder, base_env(tmp_path))

    assert code == EXIT_OK
    assert gitignore.read_text(encoding="utf-8") == "dist/\n"


# ---------------------------------------------------------------------------
# CLI-3: explicit task calls work outside a bound folder when key and org are known
# ---------------------------------------------------------------------------


def write_creds(tmp_path: Path, **data: Any) -> None:
    (tmp_path / "creds.json").write_text(json.dumps(data), encoding="utf-8")


def test_cli3_tasks_list_in_an_unbound_folder_with_bridge_org_id(tmp_path: Path) -> None:
    folder = tmp_path / "scratch"
    folder.mkdir()
    rec = Recorder(lambda c: (200, {"ok": True, "tasks": [{"id": "t1", "title": "One", "status": "TODO"}]}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_env"), BRIDGE_ORG_ID="org_env")

    code, out = cli(["tasks", "list"], folder, env, rec)

    assert code == EXIT_OK, out
    assert rec.calls and rec.calls[-1]["headers"].get("x-organization-id") == "org_env"
    assert json.loads(out)["tasks"][0]["id"] == "t1"


def test_cli3_saved_login_org_does_not_reach_into_an_unbound_folder(tmp_path: Path) -> None:
    folder = tmp_path / "scratch"
    folder.mkdir()
    write_creds(tmp_path, apiKey=make_key("org_saved"), organizationId="org_saved")
    rec = Recorder()

    code, out = cli(["tasks", "list"], folder, base_env(tmp_path), rec)

    assert code == EXIT_AUTH_MISSING
    assert rec.calls == []
    assert "--org" in json.loads(out)["message"]


def test_cli3_tasks_create_in_an_unbound_folder_with_org_flag(tmp_path: Path) -> None:
    folder = tmp_path / "scratch"
    folder.mkdir()
    rec = Recorder(lambda c: (200, {"ok": True, "task": {"id": "t9"}}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_x"))

    code, out = cli(["--org", "org_x", "tasks", "create", "Write the docs"], folder, env, rec)

    assert code == EXIT_OK, out
    assert rec.calls[-1]["method"] == "POST"
    assert rec.calls[-1]["body"]["organizationId"] == "org_x"


def test_cli3_unbound_task_call_without_an_org_says_how_to_pass_one(tmp_path: Path) -> None:
    folder = tmp_path / "scratch"
    folder.mkdir()
    rec = Recorder()
    env = base_env(tmp_path, BRIDGE_API_KEY="xrkey_v1.no_claims")

    code, out = cli(["tasks", "list"], folder, env, rec)

    assert code == EXIT_AUTH_MISSING
    assert rec.calls == []
    assert "--org" in json.loads(out)["message"]


def test_cli3_telemetry_stays_firewalled_in_an_unbound_folder(tmp_path: Path) -> None:
    folder = tmp_path / "scratch"
    folder.mkdir()
    write_creds(tmp_path, apiKey=make_key("org_saved"), organizationId="org_saved")
    rec = Recorder()

    code, _ = cli(["seam", "win", "Did a thing"], folder, base_env(tmp_path), rec)

    assert code == EXIT_AUTH_MISSING
    assert rec.calls == []


# ---------------------------------------------------------------------------
# CLI-4: tasks create files the task under a project and an assignee
# ---------------------------------------------------------------------------


def test_cli4_tasks_create_defaults_project_from_the_bound_config(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web", projectName="Web App")
    rec = Recorder(lambda c: (200, {"ok": True, "task": {"id": "t1"}}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, _ = cli(["tasks", "create", "Fix login"], folder, env, rec)
    assert code == EXIT_OK
    body = rec.calls[-1]["body"]
    assert body["project"] == "Web App"
    assert body["repository"] == "acme/web"
    assert "priority" not in body

    code, _ = cli(["tasks", "create", "Fix logout", "--project", "Mobile"], folder, env, rec)
    assert code == EXIT_OK
    assert rec.calls[-1]["body"]["project"] == "Mobile"


def test_cli4_tasks_create_resolves_assignee_to_a_membership_id(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    (folder / ".bridge" / "roster.json").write_text(
        json.dumps({"roster": [{"membershipId": "mem_alice", "handle": "alice", "name": "Alice", "email": "alice@acme.test"}]}),
        encoding="utf-8",
    )
    rec = Recorder(lambda c: (200, {"ok": True, "task": {"id": "t1"}}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, out = cli(["tasks", "create", "Fix login", "--assignee", "alice"], folder, env, rec)

    assert code == EXIT_OK, out
    assert rec.calls[-1]["body"]["assigneeMembershipId"] == "mem_alice"


def test_cli4_tasks_create_refuses_an_unknown_assignee(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "teamRoster": []}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, out = cli(["tasks", "create", "Fix login", "--assignee", "nobody"], folder, env, rec)

    assert code == EXIT_ERROR
    assert json.loads(out)["error"] == "ASSIGNEE_NOT_FOUND"
    assert not [c for c in rec.calls if c["method"] == "POST"]


# ---------------------------------------------------------------------------
# CLI-5: no JSON null for optional fields
# ---------------------------------------------------------------------------


def _assert_no_nulls(value: Any, path: str = "body") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            assert v is not None, f"{path}.{k} is null"
            _assert_no_nulls(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _assert_no_nulls(v, f"{path}[{i}]")


def test_cli5_jobs_complete_without_pr_or_commit_sends_no_nulls(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder()
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, _ = cli(["jobs", "complete", "job_1"], folder, env, rec)

    assert code == EXIT_OK
    body = rec.calls[-1]["body"]
    assert "prUrl" not in body
    assert "commitSha" not in body
    _assert_no_nulls(body)


def test_cli5_mcp_job_complete_sends_no_nulls(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder()
    session = McpSession(cwd=folder, env=base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a")), transport=rec)

    tool_call(session, "bridge_job", {"action": "complete", "job_id": "job_1"})

    _assert_no_nulls(rec.calls[-1]["body"])


def test_cli5_decide_propose_sends_no_nulls(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "decision": {"id": "d1"}}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, _ = cli(["decide", "propose", "--title", "Pick a DB", "--context", "Two options"], folder, env, rec)

    assert code == EXIT_OK
    _assert_no_nulls(rec.calls[-1]["body"])


# ---------------------------------------------------------------------------
# CLI-6: --flow sends the server's flowSchema {title, mermaidSource}
# ---------------------------------------------------------------------------


def _propose_flow(tmp_path: Path, flow: str) -> dict[str, Any]:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "decision": {"id": "d1"}}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))
    code, out = cli(
        ["decide", "propose", "--title", "Cutover", "--context", "When to cut over", "--flow", flow],
        folder,
        env,
        rec,
    )
    assert code == EXIT_OK, out
    return rec.calls[-1]["body"]


def test_cli6_pipe_flow_becomes_title_and_mermaid_source(tmp_path: Path) -> None:
    body = _propose_flow(tmp_path, "n1:Release Gate:trigger|n2:Production Cutover:impact")
    flows = body["flows"]
    assert len(flows) == 1
    assert set(flows[0]) == {"title", "mermaidSource"}
    src = flows[0]["mermaidSource"]
    assert src.startswith("flowchart")
    assert "Release Gate" in src and "Production Cutover" in src
    assert "n1 --> n2" in src


def test_cli6_json_nodes_and_edges_become_mermaid(tmp_path: Path) -> None:
    flow = json.dumps(
        [
            {
                "title": "Data path",
                "nodes": [{"id": "a", "label": "API"}, {"id": "b", "label": "DB"}],
                "edges": [{"from": "a", "to": "b", "label": "writes"}],
            }
        ]
    )
    body = _propose_flow(tmp_path, flow)
    assert body["flows"][0]["title"] == "Data path"
    assert "a -->|writes| b" in body["flows"][0]["mermaidSource"]


def test_cli6_json_mermaid_flow_passes_through(tmp_path: Path) -> None:
    flow = json.dumps([{"title": "Given", "mermaidSource": "flowchart LR\n  x --> y"}])
    body = _propose_flow(tmp_path, flow)
    assert body["flows"] == [{"title": "Given", "mermaidSource": "flowchart LR\n  x --> y"}]


def test_cli6_flow_help_describes_mermaid() -> None:
    import argparse

    from bridge_plugin.cli import build_parser

    def subparser(parser: argparse.ArgumentParser, name: str) -> argparse.ArgumentParser:
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                return action.choices[name]
        raise KeyError(name)

    propose = subparser(subparser(build_parser(), "decide"), "propose")
    help_text = next(a.help for a in propose._actions if "--flow" in a.option_strings) or ""
    assert "mermaid" in help_text.lower()


# ---------------------------------------------------------------------------
# CLI-7: decide check without a bound task is scoped to this repo/project
# ---------------------------------------------------------------------------


def test_cli7_decide_check_without_task_is_scoped_to_the_repository(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")

    def route(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if call["params"].get("repository") or call["params"].get("project"):
            return 200, {"ok": True, "decisions": []}
        return 200, {"ok": True, "decisions": [{"id": "d_other", "status": "OPEN", "title": "Elsewhere"}]}

    rec = Recorder(route)
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, out = cli(["decide", "check"], folder, env, rec)

    assert code == EXIT_OK, out
    assert rec.calls[-1]["params"].get("repository") == "acme/web"


# ---------------------------------------------------------------------------
# CLI-8: new worktrees carry the binding at the same relative path
# ---------------------------------------------------------------------------


def test_cli8_worktree_create_copies_the_bound_config_to_the_same_path(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    bind(repo, "org_wt", repository="acme/wt")

    code, out = cli(["worktree", "create", "feature-x"], repo, base_env(tmp_path))

    assert code == EXIT_OK, out
    wt = repo / ".worktrees" / "feature-x"
    assert (wt / ".bridge" / "bridge.json").is_file()
    assert not (wt / "bridge.json").exists()


def test_cli8_tasks_start_worktree_copies_the_bound_config(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_repo(repo)
    bind(repo, "org_wt", repository="acme/wt")

    code, out = cli(["tasks", "start", "task_7", "--slug", "thing", "--worktree"], repo, base_env(tmp_path))

    assert code == EXIT_OK, out
    wt = Path(json.loads(out)["worktreePath"])
    assert (wt / ".bridge" / "bridge.json").is_file()
    assert not (wt / "bridge.json").exists()


# ---------------------------------------------------------------------------
# CLI-9: BRIDGE_URL is an alias for BRIDGE_API_URL; writes say where they went
# ---------------------------------------------------------------------------


def test_cli9_bridge_url_env_is_honoured_and_shown_in_write_results(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "seam": {"id": "s1"}}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"), BRIDGE_URL="https://staging.bridge.example.test")

    code, out = cli(["seam", "win", "Shipped it"], folder, env, rec)

    assert code == EXIT_OK, out
    assert rec.calls[-1]["host"] == "staging.bridge.example.test"
    assert json.loads(out)["apiUrl"] == "https://staging.bridge.example.test"


def test_cli9_bridge_api_url_wins_over_bridge_url(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "task": {"id": "t1"}}))
    env = base_env(
        tmp_path,
        BRIDGE_API_KEY=make_key("org_a"),
        BRIDGE_URL="https://alias.example.test",
        BRIDGE_API_URL="https://primary.example.test",
    )

    code, out = cli(["tasks", "create", "Something"], folder, env, rec)

    assert code == EXIT_OK, out
    assert rec.calls[-1]["host"] == "primary.example.test"
    assert json.loads(out)["apiUrl"] == "https://primary.example.test"


# ---------------------------------------------------------------------------
# CLI-10: seam list is org-wide by default; --repo matches like tasks/decide
# ---------------------------------------------------------------------------


def test_cli10_seam_list_is_org_wide_by_default(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "seams": []}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, _ = cli(["seam", "list"], folder, env, rec)

    assert code == EXIT_OK
    assert "repository" not in rec.calls[-1]["params"]


def test_cli10_seam_list_repo_filter_is_case_insensitive_and_suffix(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    seams = [
        {"id": "s1", "tag": "WIN", "repository": "Acme/Web-App", "summary": "one"},
        {"id": "s2", "tag": "WIN", "repository": "acme/api", "summary": "two"},
        {"id": "s3", "tag": "WIN", "repository": "web-app", "summary": "three"},
    ]

    def route(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        want = call["params"].get("repository")
        return 200, {"ok": True, "seams": [s for s in seams if not want or s["repository"] == want]}

    rec = Recorder(route)
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, out = cli(["seam", "list", "--repo", "web-app"], folder, env, rec)

    assert code == EXIT_OK
    assert [s["id"] for s in json.loads(out)["seams"]] == ["s1", "s3"]


# ---------------------------------------------------------------------------
# CLI-12: failed list calls print the error in a terminal
# ---------------------------------------------------------------------------


def test_cli12_failed_list_prints_the_error_not_no_records(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (403, {"ok": False, "error": "FORBIDDEN_SCOPE", "message": "Missing tasks:read"}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    for argv in (["tasks", "list"], ["seam", "list"], ["decide", "list"], ["jobs", "list"]):
        code, out = cli(argv, folder, env, rec, tty=True)
        assert code == EXIT_AUTH_MISSING, argv
        assert "(no records)" not in out, argv
        assert "Error: FORBIDDEN_SCOPE: Missing tasks:read" in out, argv


# ---------------------------------------------------------------------------
# CLI-13: usage errors exit 1 with JSON; exit 2 is for lease and decision blocks only
# ---------------------------------------------------------------------------


def test_cli13_usage_error_exits_1_with_json(tmp_path: Path) -> None:
    code, out = cli(["tasks", "list", "--bogus"], tmp_path, base_env(tmp_path))

    assert code == EXIT_ERROR
    data = json.loads(out)
    assert data["ok"] is False
    assert data["error"] == "USAGE_ERROR"
    assert "--bogus" in data["message"]


def test_cli13_non_block_409_exits_1_and_lease_conflict_exits_2(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    dup = Recorder(lambda c: (409, {"ok": False, "error": "TICKET_KEY_ALREADY_EXISTS", "message": "dup"}))
    code, _ = cli(["tasks", "create", "Dup task"], folder, env, dup)
    assert code == EXIT_ERROR

    lease = Recorder(lambda c: (409, {"ok": False, "error": "LEASE_CONFLICT", "message": "held"}))
    code, _ = cli(["jobs", "claim", "job_1"], folder, env, lease)
    assert code == EXIT_CONCURRENCY_BLOCK


def test_cli13_skill_docs_describe_usage_error_and_stay_identical() -> None:
    skills = REPO_ROOT / "skills"
    assets = REPO_ROOT / "src" / "bridge_plugin" / "assets" / "skills"
    for skill_md in skills.glob("*/SKILL.md"):
        twin = assets / skill_md.parent.name / "SKILL.md"
        assert twin.is_file(), twin
        assert twin.read_bytes() == skill_md.read_bytes(), skill_md
    assert "USAGE_ERROR" in (skills / "bridge" / "SKILL.md").read_text(encoding="utf-8")
    assert "USAGE_ERROR" in (skills / "bridge-cli" / "SKILL.md").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# CLI-16: bridge_seam {user} resolves via roster and email domain, or refuses
# ---------------------------------------------------------------------------


def test_cli16_mcp_seam_user_resolves_through_the_roster(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web", teamRoster={"alice": "alice.smith@acme.test"})
    rec = Recorder(lambda c: (200, {"ok": True, "seam": {"id": "s1"}}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"), BRIDGE_USER_EMAIL="default@acme.test")
    session = McpSession(cwd=folder, env=env, transport=rec)

    tool_call(session, "bridge_seam", {"action": "log", "tag": "win", "summary": "Paired", "user": "alice"})

    assert rec.calls[-1]["body"]["userEmail"] == "alice.smith@acme.test"


def test_cli16_mcp_seam_user_uses_the_email_domain(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web", emailDomain="acme.test")
    rec = Recorder(lambda c: (200, {"ok": True, "seam": {"id": "s1"}}))
    session = McpSession(cwd=folder, env=base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a")), transport=rec)

    tool_call(session, "bridge_seam", {"action": "log", "tag": "win", "summary": "Paired", "user": "dana"})

    assert rec.calls[-1]["body"]["userEmail"] == "dana@acme.test"


def test_cli16_mcp_seam_user_without_an_email_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "teamRoster": []}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"), BRIDGE_USER_EMAIL="default@acme.test")
    session = McpSession(cwd=folder, env=env, transport=rec)

    data = tool_call(session, "bridge_seam", {"action": "log", "tag": "win", "summary": "Paired", "user": "zed"})

    assert data["_isError"] is True
    assert data["error"] == "USER_NOT_RESOLVED"
    assert not [c for c in rec.calls if c["method"] == "POST"]


# ---------------------------------------------------------------------------
# CLI-18: MCP score requires option, criterion and score
# ---------------------------------------------------------------------------


def test_cli18_mcp_score_requires_every_field(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder()
    session = McpSession(cwd=folder, env=base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a")), transport=rec)

    data = tool_call(session, "bridge_decide", {"action": "score", "decision_id": "d1", "option": "0"})

    assert data["_isError"] is True
    assert data["error"] == "MISSING_ARGUMENT"
    assert set(data["missing"]) == {"criterion", "score"}
    assert rec.calls == []


# ---------------------------------------------------------------------------
# CLI-25: a failed remote claim is reported
# ---------------------------------------------------------------------------


def test_cli25_claim_reports_a_server_failure(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (500, {"ok": False, "error": "INTERNAL", "message": "boom"}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, out = cli(["claim", "src/auth/**"], folder, env, rec)

    assert code == EXIT_ERROR
    data = json.loads(out)
    assert data["remote"] is False
    assert data["warning"]


def test_cli25_claim_success_is_remote(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "lease": {"id": "lease_1", "claimedGlobs": ["src/**"]}}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, out = cli(["claim", "src/**"], folder, env, rec)

    assert code == EXIT_OK
    assert json.loads(out)["remote"] is True


# ---------------------------------------------------------------------------
# CLI-26: top-level --repo and --url reach subcommands
# ---------------------------------------------------------------------------


def test_cli26_top_level_repo_reaches_subcommands(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "lease": {"id": "lease_1"}}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, _ = cli(["--repo", "acme/other", "claim", "src/**"], folder, env, rec)

    assert code == EXIT_OK
    assert rec.calls[-1]["body"]["repository"] == "acme/other"


def test_cli26_top_level_url_reaches_init(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    folder.mkdir()

    code, out = cli(
        ["--url", "https://staging.bridge.example.test", "init", "--org", "org_a", "--no-setup"],
        folder,
        base_env(tmp_path),
    )

    assert code == EXIT_OK, out
    written = json.loads((folder / ".bridge" / "bridge.json").read_text(encoding="utf-8"))
    assert written["apiUrl"] == "https://staging.bridge.example.test"


def test_cli26_memory_pin_url_does_not_change_the_api_url(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"), BRIDGE_API_URL="https://api.example.test")

    cli(["memory", "pin", "Runbook", "Body text", "--url", "https://docs.example.test/runbook"], folder, env, rec)

    assert rec.calls and all(c["host"] == "api.example.test" for c in rec.calls)


# ---------------------------------------------------------------------------
# CLI-28: the server's rejection code is shown
# ---------------------------------------------------------------------------


def test_cli28_whoami_verify_shows_cross_tenant_code(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_b", repository="acme/web")
    rec = Recorder(lambda c: (403, {"ok": False, "error": "FORBIDDEN_CROSS_TENANT_ACCESS"}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, out = cli(["auth", "whoami", "--verify"], folder, env, rec)

    assert code == EXIT_AUTH_MISSING
    data = json.loads(out)
    assert data["error"] == "FORBIDDEN_CROSS_TENANT_ACCESS"
    assert "rejected this API key" not in data["message"]
    assert "org_b" in data["message"]


def test_cli28_whoami_verify_invalid_key_still_says_invalid(tmp_path: Path) -> None:
    rec = Recorder(lambda c: (401, {"ok": False, "error": "INVALID_WORKSPACE_API_KEY"}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a"))

    code, out = cli(["auth", "whoami", "--verify"], tmp_path, env, rec)

    assert code == EXIT_AUTH_MISSING
    data = json.loads(out)
    assert data["error"] == "INVALID_WORKSPACE_API_KEY"


def test_cli28_login_shows_cross_tenant_code(tmp_path: Path) -> None:
    rec = Recorder(lambda c: (403, {"ok": False, "error": "FORBIDDEN_CROSS_TENANT_ACCESS"}))

    code, out = cli(["auth", "login", "--api-key", make_key("org_a"), "--org", "org_b"], tmp_path, base_env(tmp_path), rec)

    assert code == EXIT_AUTH_MISSING
    data = json.loads(out)
    assert data["error"] == "FORBIDDEN_CROSS_TENANT_ACCESS"
    assert "rejected this API key" not in data["message"]


# ---------------------------------------------------------------------------
# CLI-36: the agent label comes from the key actually in use
# ---------------------------------------------------------------------------


def test_cli36_agent_label_comes_from_the_key_in_use(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "seam": {"id": "s1"}}))
    env = base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a", label="env-key"))

    code, _ = cli(["--api-key", make_key("org_a", label="flag-key"), "seam", "win", "Did it"], folder, env, rec)

    assert code == EXIT_OK
    assert rec.calls[-1]["body"]["agentId"] == "flag-key"


# ---------------------------------------------------------------------------
# CLI-38 / CLI-9 docs
# ---------------------------------------------------------------------------


def test_cli38_docs_say_ci_needs_an_org_alongside_the_key() -> None:
    text = (REPO_ROOT / "skills" / "bridge-cli" / "SKILL.md").read_text(encoding="utf-8")
    assert "BRIDGE_ORG_ID" in text
    assert "CI" in text
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "BRIDGE_ORG_ID" in readme


def test_cli9_docs_name_bridge_url_as_an_alias() -> None:
    text = (REPO_ROOT / "skills" / "bridge-cli" / "SKILL.md").read_text(encoding="utf-8")
    assert "BRIDGE_API_URL" in text
    assert "BRIDGE_URL" in text


# ---------------------------------------------------------------------------
# CLI-40: schemas declare what handlers read; unknown actions are errors
# ---------------------------------------------------------------------------


def test_cli40_tool_schemas_declare_read_fields() -> None:
    props = {t["name"]: t["inputSchema"]["properties"] for t in MCP_TOOLS}
    for name, fields in props.items():
        assert "cwd" in fields and "org" in fields, name
    for field_name in ("failed", "files", "status"):
        assert field_name in props["bridge_job"], field_name
    for field_name in ("repo", "limit"):
        assert field_name in props["bridge_seam"], field_name
    for field_name in ("email", "name"):
        assert field_name in props["bridge_context"], field_name


def test_cli40_unknown_action_is_an_error(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, "org_a", repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "decisions": []}))
    session = McpSession(cwd=folder, env=base_env(tmp_path, BRIDGE_API_KEY=make_key("org_a")), transport=rec)

    for tool in ("bridge_decide", "bridge_seam", "bridge_scope", "bridge_job"):
        data = tool_call(session, tool, {"action": "show"})
        assert data["_isError"] is True, tool
        assert data["error"] == "UNKNOWN_ACTION", tool
    assert rec.calls == []

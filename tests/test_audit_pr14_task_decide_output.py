"""Audit PR 14: task and decide commands, card links, paging, status filters, honest output.

CLI-19 (`tasks update --reason` is a context note), CLI-22 (`decide propose` prints the card's
link), CLI-29 (one decide-list default; the open-decision fetch asks the server for this
repository), CLI-30 (a command with no subcommand runs its default), CLI-31 (`brg user <word>`
refuses unknown bare words), CLI-32 (`tasks list --status CANCELED`), CLI-33 (`--tier` without
`--proof`, reused tasks), CLI-34 (`tasks start` marks the task IN_PROGRESS and refuses unknown
ids) and CLI-35 (`brg init --project` keeps the git repository name). Every test uses a fake
transport; nothing reaches a real Bridge server.
"""

from __future__ import annotations

import base64
import io
import json
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from bridge_plugin.cli import run_cli
from bridge_plugin.client import BridgeClient
from bridge_plugin.config import get_branch_state, resolve_config
from bridge_plugin.mcp_server import _fetch_open_decisions, handle_jsonrpc_message
from bridge_plugin.runtime import EXIT_ERROR, EXIT_OK


class NonTTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return False


class TTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return True


def make_key(org: str) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps({"organizationId": org}).encode()).decode().rstrip("=")
    return f"xrkey_v1.{encoded}.signature"


class Recorder:
    """Fake transport: records each request and answers from a routing function."""

    def __init__(self, route: Any = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.route = route

    def __call__(self, req: Any, _timeout: float) -> tuple[int, bytes]:
        parsed = urllib.parse.urlparse(req.full_url)
        call = {
            "method": req.get_method(),
            "url": req.full_url,
            "path": parsed.path,
            "params": dict(urllib.parse.parse_qsl(parsed.query)),
            "body": json.loads(req.data.decode("utf-8")) if req.data else None,
        }
        self.calls.append(call)
        status, payload = self.route(call) if self.route is not None else (200, {"ok": True})
        return status, json.dumps(payload).encode("utf-8")


def bind(folder: Path, org: str = "org_a", **extra: Any) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    cfg = folder / ".bridge" / "bridge.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"plugin": "bridge", "organizationId": org, **extra}), encoding="utf-8")
    return cfg


def env_for(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {
        "BRIDGE_API_KEY": make_key("org_a"),
        "BRIDGE_CREDENTIALS_PATH": str(tmp_path / "creds.json"),
    }
    env.update(extra)
    return env


def cli(argv: list[str], cwd: Path, env: dict[str, str], transport: Any = None, tty: bool = False) -> tuple[int, str]:
    out = TTYBuffer() if tty else NonTTYBuffer()
    code = run_cli(argv, cwd=cwd, env=env, stdout_stream=out, transport=transport)
    return code, out.getvalue()


def git_repo(path: Path, remote: str | None = None) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(path), check=True, capture_output=True)
    if remote:
        subprocess.run(["git", "remote", "add", "origin", remote], cwd=str(path), check=True, capture_output=True)


# ---------------------------------------------------------------------------
# CLI-19: `tasks update --reason` writes a context note, not the AI-judge fields
# ---------------------------------------------------------------------------


def test_cli19_update_reason_is_sent_as_a_context_note(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "task": {"id": "t1", "status": "TODO"}}))

    code, out = cli(["tasks", "update", "t1", "--reason", "Waiting on the API owner"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    body = rec.calls[-1]["body"]
    assert rec.calls[-1]["method"] == "PATCH"
    assert body["contextNote"] == {"note": "Waiting on the API owner"}
    assert "aiJudgeReasoning" not in body
    assert "decisionRationale" not in body


def test_cli19_reason_with_blocked_status_also_names_the_block(tmp_path: Path) -> None:
    """The server cascades decisionRationale to child tasks when a task is blocked on a decision."""
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "task": {"id": "t1", "status": "BLOCKED_ON_DECISION"}}))

    code, out = cli(
        ["tasks", "update", "t1", "--status", "BLOCKED_ON_DECISION", "--reason", "Needs the auth call"],
        folder,
        env_for(tmp_path),
        rec,
    )

    assert code == EXIT_OK, out
    body = rec.calls[-1]["body"]
    assert body["contextNote"] == {"note": "Needs the auth call"}
    assert body["decisionRationale"] == "Needs the auth call"
    assert "aiJudgeReasoning" not in body


# ---------------------------------------------------------------------------
# CLI-22: `decide propose` prints a link to the card
# ---------------------------------------------------------------------------


def _propose_route(extra: dict[str, Any]) -> Any:
    def route(_call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 201, {"ok": True, "decisionId": "dec_42", "decision": {"id": "dec_42"}, **extra}

    return route


def test_cli22_propose_builds_the_card_link_from_the_api_url(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web", apiUrl="https://bridge.example.test/")
    rec = Recorder(_propose_route({}))

    code, out = cli(["decide", "propose", "--title", "Pick a cache", "--context", "Redis or memory"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert json.loads(out)["decisionUrl"] == "https://bridge.example.test/decide/dec_42"

    code, human = cli(
        ["decide", "propose", "--title", "Pick a cache", "--context", "Redis or memory"], folder, env_for(tmp_path), rec, tty=True
    )
    assert code == EXIT_OK, human
    assert "https://bridge.example.test/decide/dec_42" in human


def test_cli22_propose_prefers_the_servers_decision_url(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web", apiUrl="https://bridge.example.test")
    rec = Recorder(_propose_route({"decisionUrl": "https://app.example.test/decide/dec_42"}))

    code, out = cli(["decide", "propose", "--title", "Pick a cache", "--context", "Redis or memory"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert json.loads(out)["decisionUrl"] == "https://app.example.test/decide/dec_42"


# ---------------------------------------------------------------------------
# CLI-29: one decide-list default; the open-decision fetch passes `repository`
# ---------------------------------------------------------------------------


def _cards(n: int) -> list[dict[str, Any]]:
    return [{"id": f"d{i}", "status": "OPEN", "title": f"Card {i}", "rankings": []} for i in range(n)]


def test_cli29_one_default_for_cli_mcp_and_the_server() -> None:
    from bridge_plugin.commands import decide
    from bridge_plugin import mcp_server

    # The server's own default page (GET /api/v1/decide `limit` defaults to 50).
    assert decide.DECIDE_LIST_DEFAULT == 50
    assert mcp_server.MCP_DECIDE_LIST_DEFAULT == decide.DECIDE_LIST_DEFAULT


def test_cli29_cli_decide_list_default_asks_for_one_more_than_the_default(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "decisions": _cards(51)}))

    code, out = cli(["decide", "list"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert rec.calls[0]["params"]["limit"] == "51"
    payload = json.loads(out)
    assert len(payload["decisions"]) == 50
    assert payload["truncatedCertain"] is True


def test_cli29_mcp_decide_list_uses_the_same_default(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    env = env_for(tmp_path)
    rec = Recorder(lambda c: (200, {"ok": True, "decisions": _cards(3)}))
    cfg = resolve_config(cwd=folder, env=env)
    client = BridgeClient(cfg, agent_id="claude-code", transport=rec, env=env)

    handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "bridge_decide", "arguments": {"action": "list"}}},
        config=cfg,
        client=client,
    )

    assert rec.calls[-1]["params"]["limit"] == "51"


def test_cli29_open_decisions_ask_the_server_for_this_repository(tmp_path: Path) -> None:
    """The server filters by repository before it pages, so the fetch must pass `repository` and
    trust the server's answer instead of filtering the org's newest page here."""
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    env = env_for(tmp_path)
    # The server already filtered: these are this repository's cards, whatever their fields say.
    rec = Recorder(lambda c: (200, {"ok": True, "decisions": _cards(3)}))
    cfg = resolve_config(cwd=folder, env=env)
    client = BridgeClient(cfg, agent_id="claude-code", transport=rec, env=env)

    resp = _fetch_open_decisions(cfg, client)

    params = rec.calls[0]["params"]
    assert params["repository"] == "acme/web"
    assert params["status"] == "OPEN"
    assert params["limit"] == "51"
    assert [d["id"] for d in resp.data["decisions"]] == ["d0", "d1", "d2"]
    assert "truncated" not in resp.data


def test_cli29_open_decisions_flag_more_only_when_the_server_returns_more(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    env = env_for(tmp_path)
    rec = Recorder(lambda c: (200, {"ok": True, "decisions": _cards(51)}))
    cfg = resolve_config(cwd=folder, env=env)
    client = BridgeClient(cfg, agent_id="claude-code", transport=rec, env=env)

    resp = _fetch_open_decisions(cfg, client)

    assert len(resp.data["decisions"]) == 50
    assert resp.data["count"] == 50
    assert resp.data["truncated"] is True
    assert "for this repository" in resp.data["note"]


# ---------------------------------------------------------------------------
# CLI-30: a command with no subcommand runs its default
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "path"),
    [
        ("tasks", "/api/v1/tasks"),
        ("decide", "/api/v1/decide"),
        ("seam", "/api/v1/fleet/seam"),
        ("jobs", "/api/v1/fleet/jobs"),
    ],
)
def test_cli30_bare_command_runs_list(tmp_path: Path, command: str, path: str) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "tasks": [], "decisions": [], "seams": [], "jobs": []}))

    code, out = cli([command], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert "UNKNOWN_COMMAND" not in out
    assert rec.calls and rec.calls[0]["method"] == "GET"
    assert rec.calls[0]["path"] == path


# ---------------------------------------------------------------------------
# CLI-31: `brg user <word>` refuses bare words that are not roster aliases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("word", ["help", "set", "add", "remove", "switch", "use"])
def test_cli31_user_refuses_a_bare_word_that_is_not_a_teammate(tmp_path: Path, word: str) -> None:
    folder = tmp_path / "ws"
    bind(
        folder,
        repository="acme/web",
        teamRoster=[{"handle": "alice", "name": "Alice Chen", "email": "alice@acme.test"}],
    )
    env = env_for(tmp_path)

    code, out = cli(["user", word], folder, env)

    assert code == EXIT_ERROR, out
    assert json.loads(out)["error"] == "UNKNOWN_TEAMMATE"
    creds = tmp_path / "creds.json"
    saved = json.loads(creds.read_text(encoding="utf-8")) if creds.exists() else {}
    assert word not in json.dumps(saved).lower()
    assert not (folder / ".bridge" / "session_user.json").exists()


def test_cli31_user_refuses_unknown_words_even_with_an_email_domain(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web", emailDomain="acme.test")
    # No cached roster: the server's roster is asked, and it has no "help" either.
    rec = Recorder(lambda c: (200, {"ok": True, "teamRoster": [{"alias": "kate", "email": "kate@acme.test"}]}))

    code, out = cli(["whoami", "help"], folder, env_for(tmp_path), rec)

    assert code == EXIT_ERROR, out
    assert json.loads(out)["error"] == "UNKNOWN_TEAMMATE"


def test_cli31_roster_aliases_and_emails_still_work(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(
        folder,
        repository="acme/web",
        teamRoster=[{"handle": "alice", "name": "Alice Chen", "email": "alice@acme.test"}],
    )
    env = env_for(tmp_path)

    code, out = cli(["user", "alice", "--session"], folder, env)
    assert code == EXIT_OK, out
    assert json.loads(out)["userEmail"] == "alice@acme.test"

    code, out = cli(["user", "carol@acme.test", "--session"], folder, env)
    assert code == EXIT_OK, out
    assert json.loads(out)["userEmail"] == "carol@acme.test"


def test_cli31_alias_found_on_the_server_roster_is_accepted(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(
        lambda c: (200, {"ok": True, "teamRoster": [{"alias": "kate", "email": "kate@acme.test", "name": "Kate"}]})
    )

    code, out = cli(["user", "kate", "--session"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert json.loads(out)["userEmail"] == "kate@acme.test"


# ---------------------------------------------------------------------------
# CLI-32: `tasks list --status CANCELED` asks for archived tasks
# ---------------------------------------------------------------------------


def test_cli32_canceled_filter_sends_include_archived(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(
        lambda c: (
            200,
            {
                "ok": True,
                "tasks": [
                    {"id": "t1", "status": "CANCELED", "title": "Old"},
                    {"id": "t2", "status": "TODO", "title": "Open"},
                ],
            },
        )
    )

    code, out = cli(["tasks", "list", "--status", "canceled"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert rec.calls[0]["params"].get("includeArchived") == "true"
    assert [t["id"] for t in json.loads(out)["tasks"]] == ["t1"]


def test_cli32_other_filters_do_not_ask_for_archived_tasks(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "tasks": []}))

    code, out = cli(["tasks", "list", "--status", "TODO"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert "includeArchived" not in rec.calls[0]["params"]


# ---------------------------------------------------------------------------
# CLI-33: `--tier` without `--proof` warns; a reused task says so
# ---------------------------------------------------------------------------


def test_cli33_tier_without_proof_warns_that_the_server_records_unverified(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "task": {"id": "t9", "verificationTier": "UNVERIFIED"}}))

    code, out = cli(["tasks", "create", "Ship the cache", "--tier", "TIER1_READY"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    warnings = json.loads(out).get("warnings") or []
    assert any("UNVERIFIED" in w and "--proof" in w for w in warnings)

    code, human = cli(["tasks", "create", "Ship the cache", "--tier", "TIER1_READY"], folder, env_for(tmp_path), rec, tty=True)
    assert "UNVERIFIED" in human


def test_cli33_tier_with_proof_has_no_warning(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "task": {"id": "t9"}}))

    code, out = cli(
        ["tasks", "create", "Ship the cache", "--tier", "TIER1_READY", "--proof", "PR 12 merged"], folder, env_for(tmp_path), rec
    )

    assert code == EXIT_OK, out
    assert not json.loads(out).get("warnings")


def test_cli33_a_reused_task_is_not_reported_as_created(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "task": {"id": "t_old", "title": "Ship the cache"}, "deduplicated": True}))

    code, out = cli(["tasks", "create", "Ship the cache"], folder, env_for(tmp_path), rec)
    assert code == EXIT_OK, out
    assert json.loads(out)["reused"] is True

    code, human = cli(["tasks", "create", "Ship the cache"], folder, env_for(tmp_path), rec, tty=True)
    assert "Reused task t_old" in human
    assert "Created task" not in human


def test_cli33_a_new_task_is_reported_as_created(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(lambda c: (200, {"ok": True, "task": {"id": "t_new"}, "deduplicated": False}))

    code, human = cli(["tasks", "create", "Ship the cache"], folder, env_for(tmp_path), rec, tty=True)

    assert code == EXIT_OK, human
    assert "Created task t_new" in human


# ---------------------------------------------------------------------------
# CLI-34: `tasks start` marks the task IN_PROGRESS and refuses unknown ids
# ---------------------------------------------------------------------------


def _tasks_route(tasks: list[dict[str, Any]], patch_status: int = 200) -> Any:
    def route(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if call["method"] == "PATCH":
            if patch_status != 200:
                return patch_status, {"ok": False, "error": "TASK_NOT_FOUND"}
            return 200, {"ok": True, "task": {"id": call["body"]["taskId"], "status": call["body"].get("status")}}
        return 200, {"ok": True, "tasks": tasks}

    return route


def test_cli34_start_patches_the_task_to_in_progress(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(_tasks_route([{"id": "task_1", "externalId": "GH-7", "title": "Add PKCE", "status": "TODO"}]))

    code, out = cli(["tasks", "start", "GH-7", "--no-checkout"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    patches = [c for c in rec.calls if c["method"] == "PATCH"]
    assert len(patches) == 1
    assert patches[0]["path"] == "/api/v1/tasks"
    assert patches[0]["body"]["taskId"] == "task_1"
    assert patches[0]["body"]["status"] == "IN_PROGRESS"
    assert json.loads(out)["status"] == "IN_PROGRESS"


def test_cli34_start_refuses_an_unknown_task(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    env = env_for(tmp_path)
    rec = Recorder(_tasks_route([{"id": "task_1", "title": "Add PKCE", "status": "TODO"}]))

    code, out = cli(["tasks", "start", "task_typo", "--no-checkout"], folder, env, rec)

    assert code == EXIT_ERROR, out
    assert json.loads(out)["error"] == "TASK_NOT_FOUND"
    assert not [c for c in rec.calls if c["method"] == "PATCH"]
    cfg = resolve_config(cwd=folder, env=env)
    assert get_branch_state(cfg, branch="feat/task_typo-task-typo")["taskId"] is None


def test_cli34_start_stops_when_the_server_refuses_the_status_change(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    env = env_for(tmp_path)
    rec = Recorder(_tasks_route([{"id": "task_1", "title": "Add PKCE", "status": "TODO"}], patch_status=404))

    code, out = cli(["tasks", "start", "task_1", "--no-checkout"], folder, env, rec)

    assert code != EXIT_OK, out
    assert json.loads(out)["ok"] is False
    cfg = resolve_config(cwd=folder, env=env)
    assert get_branch_state(cfg, branch="feat/task_1-add-pkce")["taskId"] is None


def test_cli34_start_skips_the_patch_for_a_task_already_in_progress(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(_tasks_route([{"id": "task_1", "title": "Add PKCE", "status": "IN_PROGRESS"}]))

    code, out = cli(["tasks", "start", "task_1", "--no-checkout"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert not [c for c in rec.calls if c["method"] == "PATCH"]


# ---------------------------------------------------------------------------
# CLI-35: `brg init --project P` keeps the git repository name
# ---------------------------------------------------------------------------


def _project_route(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    body = call["body"] or {}
    return 200, {"ok": True, "project": {"id": "proj_1", **body}}


def test_cli35_init_project_keeps_the_git_repository(tmp_path: Path) -> None:
    folder = tmp_path / "web"
    git_repo(folder, remote="git@github.com:acme/web.git")
    rec = Recorder(_project_route)

    code, out = cli(["init", "--org", "org_a", "--project", "Q4 Revenue", "--no-setup"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    payload = json.loads(out)
    assert payload["repository"] == "acme/web"
    assert payload["projectName"] == "Q4 Revenue"
    saved = json.loads((folder / ".bridge" / "bridge.json").read_text(encoding="utf-8"))
    assert saved["repository"] == "acme/web"
    posts = [c for c in rec.calls if c["method"] == "POST" and c["path"] == "/api/v1/projects"]
    assert posts and posts[0]["body"]["repositoryFullName"] == "acme/web"


def test_cli35_reinit_repairs_a_repository_overwritten_by_the_project_name(tmp_path: Path) -> None:
    folder = tmp_path / "web"
    git_repo(folder, remote="https://github.com/acme/web.git")
    bind(folder, repository="Q4 Revenue", projectName="Q4 Revenue")

    code, out = cli(["init", "--org", "org_a", "--project", "Q4 Revenue", "--no-setup"], folder, env_for(tmp_path), Recorder(_project_route))

    assert code == EXIT_OK, out
    assert json.loads(out)["repository"] == "acme/web"


def test_cli35_a_bound_repository_and_an_explicit_repo_still_win(tmp_path: Path) -> None:
    folder = tmp_path / "web"
    git_repo(folder, remote="git@github.com:acme/web.git")
    bind(folder, repository="acme/custom-name")

    code, out = cli(["init", "--org", "org_a", "--project", "Q4 Revenue", "--no-setup"], folder, env_for(tmp_path), Recorder(_project_route))
    assert code == EXIT_OK, out
    assert json.loads(out)["repository"] == "acme/custom-name"

    code, out = cli(
        ["init", "--org", "org_a", "--repo", "acme/explicit", "--project", "Q4 Revenue", "--no-setup"],
        folder,
        env_for(tmp_path),
        Recorder(_project_route),
    )
    assert code == EXIT_OK, out
    assert json.loads(out)["repository"] == "acme/explicit"


def test_cli35_non_git_folder_uses_the_project_name(tmp_path: Path) -> None:
    folder = tmp_path / "Client_Deck"
    folder.mkdir()

    code, out = cli(["init", "--org", "org_a", "--project", "Q4 Revenue", "--no-setup"], folder, env_for(tmp_path), Recorder(_project_route))

    assert code == EXIT_OK, out
    assert json.loads(out)["repository"] == "Q4 Revenue"

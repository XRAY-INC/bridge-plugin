"""Review follow-ups for audit PR 14.

1. `tasks start` does not reopen finished tasks (unless --reopen) and runs git before the PATCH.
2. `brg user <word>` re-fetches a stale roster and keeps the emailDomain fallback.
3. `brg init/link` compares the bound repository with the bound projectName.
4. `tasks start` treats 0, 429 and 5xx as unreachable.
5. The open-decision fetch drops cards from other repositories (older servers).
6. A spooled duplicate create is not "reused".
7. `tasks update --reason` on a blocked task also sends decisionRationale.
8. The context note names its author.
10. The skill doc describes `--status CANCELED` correctly.

Every test uses a fake transport; nothing reaches a real Bridge server.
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

REPO = Path(__file__).resolve().parents[1]


class NonTTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return False


def make_key(org: str) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps({"organizationId": org}).encode()).decode().rstrip("=")
    return f"xrkey_v1.{encoded}.signature"


class Recorder:
    def __init__(self, route: Any = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.route = route

    def __call__(self, req: Any, _timeout: float) -> tuple[int, bytes]:
        parsed = urllib.parse.urlparse(req.full_url)
        call = {
            "method": req.get_method(),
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


def cli(argv: list[str], cwd: Path, env: dict[str, str], transport: Any = None) -> tuple[int, str]:
    out = NonTTYBuffer()
    code = run_cli(argv, cwd=cwd, env=env, stdout_stream=out, transport=transport)
    return code, out.getvalue()


def git_repo(path: Path, remote: str | None = None) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(path), check=True, capture_output=True)
    if remote:
        subprocess.run(["git", "remote", "add", "origin", remote], cwd=str(path), check=True, capture_output=True)


def _tasks_route(tasks: list[dict[str, Any]], get_status: int = 200) -> Any:
    def route(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if call["method"] == "PATCH":
            return 200, {"ok": True, "task": {"id": call["body"]["taskId"], "status": call["body"].get("status")}}
        if get_status != 200:
            return get_status, {"ok": False, "error": f"HTTP_{get_status}"}
        return 200, {"ok": True, "tasks": tasks}

    return route


def _patches(rec: Recorder) -> list[dict[str, Any]]:
    return [c for c in rec.calls if c["method"] == "PATCH"]


# ---------------------------------------------------------------------------
# 1. `tasks start` on finished tasks, and git before the PATCH
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "task",
    [
        {"id": "task_1", "title": "Add PKCE", "status": "DONE"},
        {"id": "task_1", "title": "Add PKCE", "status": "TODO", "verificationTier": "TIER1_READY"},
        {"id": "task_1", "title": "Add PKCE", "status": "TODO", "verificationTier": "TIER0_AUTO"},
    ],
)
def test_start_does_not_reopen_a_finished_task(tmp_path: Path, task: dict[str, Any]) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(_tasks_route([task]))

    code, out = cli(["tasks", "start", "task_1", "--no-checkout"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert not _patches(rec)
    payload = json.loads(out)
    assert payload["serverStatusUpdated"] is False
    assert any("--reopen" in w for w in payload.get("warnings") or [])


def test_start_reopen_forces_the_patch(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(_tasks_route([{"id": "task_1", "title": "Add PKCE", "status": "DONE"}]))

    code, out = cli(["tasks", "start", "task_1", "--no-checkout", "--reopen"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    patches = _patches(rec)
    assert len(patches) == 1 and patches[0]["body"]["status"] == "IN_PROGRESS"
    assert json.loads(out)["status"] == "IN_PROGRESS"


@pytest.mark.parametrize("status", ["BACKLOG", "TODO"])
def test_start_patches_a_not_started_task(tmp_path: Path, status: str) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(_tasks_route([{"id": "task_1", "title": "Add PKCE", "status": status}]))

    code, out = cli(["tasks", "start", "task_1", "--no-checkout"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert len(_patches(rec)) == 1


@pytest.mark.parametrize("worktree", [False, True])
def test_start_git_failure_leaves_server_and_state_untouched(tmp_path: Path, worktree: bool) -> None:
    folder = tmp_path / "ws"
    git_repo(folder)
    bind(folder, repository="acme/web")
    env = env_for(tmp_path)
    rec = Recorder(_tasks_route([{"id": "task_1", "title": "Add PKCE", "status": "TODO"}]))
    bad_branch = "bad..branch name"
    argv = ["tasks", "start", "task_1", "--branch", bad_branch] + (["--worktree"] if worktree else [])

    code, out = cli(argv, folder, env, rec)

    assert code == EXIT_ERROR, out
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["error"] == "GIT_FAILED"
    assert payload.get("gitError")
    assert "Started" not in out
    assert not _patches(rec)
    cfg = resolve_config(cwd=folder, env=env)
    assert get_branch_state(cfg, branch=bad_branch)["taskId"] is None


def test_start_git_success_then_patch(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    git_repo(folder)
    bind(folder, repository="acme/web")
    env = env_for(tmp_path)
    rec = Recorder(_tasks_route([{"id": "task_1", "title": "Add PKCE", "status": "TODO"}]))

    code, out = cli(["tasks", "start", "task_1"], folder, env, rec)

    assert code == EXIT_OK, out
    assert len(_patches(rec)) == 1
    head = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"], cwd=str(folder), capture_output=True, text=True, check=True
    ).stdout.strip()
    assert head == "feat/task_1-add-pkce"


# ---------------------------------------------------------------------------
# 4. Unreachable server in `tasks start`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [429, 500, 502, 504])
def test_start_binds_locally_when_the_server_is_unreachable(tmp_path: Path, status: int) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    env = env_for(tmp_path)
    rec = Recorder(_tasks_route([], get_status=status))

    code, out = cli(["tasks", "start", "task_1", "--no-checkout"], folder, env, rec)

    assert code == EXIT_OK, out
    payload = json.loads(out)
    assert payload["serverChecked"] is False
    assert payload.get("warnings")
    assert not _patches(rec)
    cfg = resolve_config(cwd=folder, env=env)
    assert get_branch_state(cfg, branch="feat/task_1-task-1")["taskId"] == "task_1"


def test_start_binds_locally_when_the_network_fails(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")

    def boom(_req: Any, _timeout: float) -> tuple[int, bytes]:
        raise OSError("connection refused")

    code, out = cli(["tasks", "start", "task_1", "--no-checkout"], folder, env_for(tmp_path), boom)

    assert code == EXIT_OK, out
    assert json.loads(out)["serverChecked"] is False


@pytest.mark.parametrize("status", [401, 403, 404])
def test_start_hard_fails_on_client_errors(tmp_path: Path, status: int) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    env = env_for(tmp_path)
    rec = Recorder(_tasks_route([], get_status=status))

    code, out = cli(["tasks", "start", "task_1", "--no-checkout"], folder, env, rec)

    assert code != EXIT_OK, out
    assert json.loads(out)["ok"] is False
    cfg = resolve_config(cwd=folder, env=env)
    assert get_branch_state(cfg, branch="feat/task_1-task-1")["taskId"] is None


# ---------------------------------------------------------------------------
# 2. `brg user <word>` with a stale roster, and the emailDomain fallback
# ---------------------------------------------------------------------------


def _roster_route(roster: list[dict[str, str]]) -> Any:
    return lambda c: (200, {"ok": True, "teamRoster": roster})


def test_user_refetches_a_stale_roster(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web", teamRoster=[{"handle": "alice", "email": "alice@acme.test"}])
    rec = Recorder(_roster_route([{"alias": "kate", "email": "kate@acme.test", "name": "Kate"}]))

    code, out = cli(["user", "kate", "--session"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert json.loads(out)["userEmail"] == "kate@acme.test"
    assert any(c["path"] == "/api/v1/fleet/context" for c in rec.calls)


def test_user_email_domain_fallback_for_an_unknown_word(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(
        folder,
        repository="acme/web",
        emailDomain="acme.test",
        teamRoster=[{"handle": "alice", "email": "alice@acme.test"}],
    )
    rec = Recorder(_roster_route([{"alias": "alice", "email": "alice@acme.test"}]))

    code, out = cli(["user", "dave", "--session"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert json.loads(out)["userEmail"] == "dave@acme.test"


def test_user_email_domain_fallback_offline(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web", emailDomain="acme.test")

    code, out = cli(["user", "dave", "--session"], folder, {"BRIDGE_CREDENTIALS_PATH": str(tmp_path / "c.json")})

    assert code == EXIT_OK, out
    assert json.loads(out)["userEmail"] == "dave@acme.test"


@pytest.mark.parametrize("word", ["help", "set", "switch"])
def test_user_email_domain_never_expands_command_words(tmp_path: Path, word: str) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web", emailDomain="acme.test")
    rec = Recorder(_roster_route([{"alias": "kate", "email": "kate@acme.test"}]))

    code, out = cli(["user", word], folder, env_for(tmp_path), rec)

    assert code == EXIT_ERROR, out
    assert json.loads(out)["error"] == "UNKNOWN_TEAMMATE"


def test_mcp_context_user_refetches_a_stale_roster(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web", teamRoster=[{"handle": "alice", "email": "alice@acme.test"}])
    env = env_for(tmp_path)
    rec = Recorder(_roster_route([{"alias": "kate", "email": "kate@acme.test", "name": "Kate"}]))
    cfg = resolve_config(cwd=folder, env=env)
    client = BridgeClient(cfg, agent_id="claude-code", transport=rec, env=env)

    reply = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "bridge_context", "arguments": {"user": "kate"}},
        },
        config=cfg,
        client=client,
    )

    text = json.dumps(reply)
    assert "kate@acme.test" in text
    assert "UNKNOWN_TEAMMATE" not in text


def test_mcp_seam_user_refetches_a_stale_roster(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web", teamRoster=[{"handle": "alice", "email": "alice@acme.test"}])
    env = env_for(tmp_path)

    def route(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if call["path"] == "/api/v1/fleet/context":
            return 200, {"ok": True, "teamRoster": [{"alias": "kate", "email": "kate@acme.test"}]}
        return 200, {"ok": True, "seams": []}

    rec = Recorder(route)
    cfg = resolve_config(cwd=folder, env=env)
    client = BridgeClient(cfg, agent_id="claude-code", transport=rec, env=env)

    reply = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "bridge_seam", "arguments": {"action": "list", "user": "kate"}},
        },
        config=cfg,
        client=client,
    )

    assert "USER_NOT_RESOLVED" not in json.dumps(reply)
    assert any(c["path"] == "/api/v1/fleet/context" for c in rec.calls)


# ---------------------------------------------------------------------------
# 3. `_init_repository` compares with the bound projectName
# ---------------------------------------------------------------------------


def _project_route(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    body = call["body"] or {}
    return 200, {"ok": True, "project": {"id": "proj_1", **body}}


def test_link_new_project_outside_git_follows_the_project_name(tmp_path: Path) -> None:
    folder = tmp_path / "Client_Deck"
    folder.mkdir()
    env = env_for(tmp_path)

    code, out = cli(["link", "--org", "org_a", "--project", "Alpha", "--no-setup"], folder, env, Recorder(_project_route))
    assert code == EXIT_OK, out
    assert json.loads(out)["repository"] == "Alpha"

    code, out = cli(["link", "--org", "org_a", "--project", "Beta", "--no-setup"], folder, env, Recorder(_project_route))
    assert code == EXIT_OK, out
    assert json.loads(out)["repository"] == "Beta"


def test_link_inside_git_repairs_a_repository_derived_from_the_old_project(tmp_path: Path) -> None:
    folder = tmp_path / "web"
    git_repo(folder, remote="git@github.com:acme/web.git")
    bind(folder, repository="Alpha", projectName="Alpha")

    code, out = cli(["link", "--org", "org_a", "--project", "Beta", "--no-setup"], folder, env_for(tmp_path), Recorder(_project_route))

    assert code == EXIT_OK, out
    assert json.loads(out)["repository"] == "acme/web"


def test_link_keeps_a_bound_repository_that_is_not_derived(tmp_path: Path) -> None:
    folder = tmp_path / "Client_Deck"
    bind(folder, repository="acme/deck", projectName="Alpha")

    code, out = cli(["link", "--org", "org_a", "--project", "acme/deck", "--no-setup"], folder, env_for(tmp_path), Recorder(_project_route))
    assert code == EXIT_OK, out
    assert json.loads(out)["repository"] == "acme/deck"

    code, out = cli(
        ["link", "--org", "org_a", "--project", "Beta", "--no-setup"],
        folder,
        env_for(tmp_path, BRIDGE_REPO="acme/from-env"),
        Recorder(_project_route),
    )
    assert code == EXIT_OK, out
    assert json.loads(out)["repository"] == "acme/from-env"


# ---------------------------------------------------------------------------
# 5. Context gate: drop cards from other repositories
# ---------------------------------------------------------------------------


def test_open_decisions_drop_other_repositories_and_flag_possible_truncation(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    env = env_for(tmp_path)
    cards = [
        {"id": "d1", "status": "OPEN", "repositoryFullName": "acme/web"},
        {"id": "d2", "status": "OPEN", "repositoryFullName": "acme/other"},
        {"id": "d3", "status": "OPEN", "repositoryFullName": None, "project": None},
        {"id": "d4", "status": "OPEN", "project": {"repositoryFullName": "acme/web"}},
    ]
    rec = Recorder(lambda c: (200, {"ok": True, "decisions": cards}))
    cfg = resolve_config(cwd=folder, env=env)
    client = BridgeClient(cfg, agent_id="claude-code", transport=rec, env=env)

    resp = _fetch_open_decisions(cfg, client)

    assert rec.calls[0]["params"]["repository"] == "acme/web"
    assert [d["id"] for d in resp.data["decisions"]] == ["d1", "d4"]
    assert resp.data["count"] == 2
    assert resp.data["truncated"] is True
    assert resp.data.get("truncatedCertain") is False
    assert "repository" in resp.data["note"]


def test_open_decisions_matching_cards_are_not_flagged(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="web")
    env = env_for(tmp_path)
    cards = [{"id": "d1", "status": "OPEN", "repositoryFullName": "acme/web"}]
    rec = Recorder(lambda c: (200, {"ok": True, "decisions": cards}))
    cfg = resolve_config(cwd=folder, env=env)
    client = BridgeClient(cfg, agent_id="claude-code", transport=rec, env=env)

    resp = _fetch_open_decisions(cfg, client)

    assert [d["id"] for d in resp.data["decisions"]] == ["d1"]
    assert "truncated" not in resp.data


# ---------------------------------------------------------------------------
# 6. Offline duplicate create is not "reused"
# ---------------------------------------------------------------------------


def test_spooled_duplicate_create_is_not_reused(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    env = env_for(tmp_path, BRIDGE_OFFLINE="1")

    cli(["tasks", "create", "Ship the cache"], folder, env, Recorder())
    _code, out = cli(["tasks", "create", "Ship the cache"], folder, env, Recorder())

    payload = json.loads(out)
    assert payload["spooled"] is True
    assert payload["reused"] is False


# ---------------------------------------------------------------------------
# 7 + 8. `tasks update --reason`: blocked rationale and the note's author
# ---------------------------------------------------------------------------


def _update_route(current_status: str) -> Any:
    def route(call: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if call["method"] == "GET":
            return 200, {"ok": True, "tasks": [{"id": "t1", "externalId": "GH-1", "status": current_status}]}
        return 200, {"ok": True, "task": {"id": "t1", "status": current_status}}

    return route


@pytest.mark.parametrize("ref", ["t1", "GH-1"])
def test_reason_on_an_already_blocked_task_updates_the_rationale(tmp_path: Path, ref: str) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(_update_route("BLOCKED_ON_DECISION"))

    code, out = cli(["tasks", "update", ref, "--reason", "Still waiting on legal"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    body = _patches(rec)[-1]["body"]
    assert body["decisionRationale"] == "Still waiting on legal"
    assert body["contextNote"]["note"] == "Still waiting on legal"


def test_reason_on_an_open_task_sends_no_rationale(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(_update_route("TODO"))

    code, out = cli(["tasks", "update", "t1", "--reason", "Note"], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    assert "decisionRationale" not in _patches(rec)[-1]["body"]


def test_empty_reason_never_wipes_the_rationale(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(_update_route("BLOCKED_ON_DECISION"))

    code, out = cli(["tasks", "update", "t1", "--status", "BLOCKED_ON_DECISION", "--reason", ""], folder, env_for(tmp_path), rec)

    assert code == EXIT_OK, out
    body = _patches(rec)[-1]["body"]
    assert "decisionRationale" not in body
    assert "contextNote" not in body


def test_reason_help_says_empty_does_not_clear(capsys: pytest.CaptureFixture[str]) -> None:
    from bridge_plugin.cli import build_parser

    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["tasks", "update", "--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--reason" in help_text
    assert 'An empty --reason ""' in help_text


@pytest.mark.parametrize(
    ("identity", "expected"),
    [
        ({"BRIDGE_USER_NAME": "Kate Lin", "BRIDGE_USER_EMAIL": "kate@acme.test"}, "Kate Lin"),
        # The CLI derives a display name from the email when none is set.
        ({"BRIDGE_USER_EMAIL": "kate@acme.test"}, "Kate"),
    ],
)
def test_context_note_names_its_author(tmp_path: Path, identity: dict[str, str], expected: str) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(_update_route("TODO"))

    code, out = cli(["tasks", "update", "t1", "--reason", "Note"], folder, env_for(tmp_path, **identity), rec)

    assert code == EXIT_OK, out
    assert _patches(rec)[-1]["body"]["contextNote"]["authorName"] == expected


def test_context_note_falls_back_to_the_email(tmp_path: Path) -> None:
    import argparse
    from dataclasses import replace

    from bridge_plugin.commands.tasks import handle_tasks_update

    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    env = env_for(tmp_path)
    rec = Recorder(_update_route("TODO"))
    cfg = replace(resolve_config(cwd=folder, env=env), user_name=None, user_email="kate@acme.test")
    client = BridgeClient(cfg, agent_id="bridge-cli", transport=rec, env=env)
    ns = argparse.Namespace(task_id="t1", status=None, parent_id=None, reason="Note", tier=None)

    code = handle_tasks_update(ns, cfg, client, force_json=True, stdout_stream=NonTTYBuffer())

    assert code == EXIT_OK
    assert _patches(rec)[-1]["body"]["contextNote"]["authorName"] == "kate@acme.test"


# ---------------------------------------------------------------------------
# 10. Skill doc for `--status CANCELED`
# ---------------------------------------------------------------------------


def test_skill_doc_describes_canceled_filter() -> None:
    for path in (
        REPO / "skills" / "bridge-cli" / "SKILL.md",
        REPO / "src" / "bridge_plugin" / "assets" / "skills" / "bridge-cli" / "SKILL.md",
    ):
        text = path.read_text(encoding="utf-8")
        line = next(ln for ln in text.splitlines() if "--status CANCELED" in ln)
        assert "canceled tasks, including archived ones" in line
        assert "canceled/archived" not in line


def test_start_claims_assignee_and_sends_actor_email(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(_tasks_route([{"id": "task_1", "title": "Add PKCE", "status": "TODO"}]))

    code, out = cli(
        ["tasks", "start", "task_1", "--no-checkout"],
        folder,
        env_for(tmp_path, BRIDGE_USER_EMAIL="kate@acme.test"),
        rec,
    )

    assert code == EXIT_OK, out
    patches = _patches(rec)
    assert len(patches) == 1
    assert patches[0]["body"]["claimAssignee"] is True
    assert patches[0]["body"]["actorEmail"] == "kate@acme.test"


def test_update_sends_actor_email(tmp_path: Path) -> None:
    folder = tmp_path / "ws"
    bind(folder, repository="acme/web")
    rec = Recorder(_update_route("TODO"))

    code, out = cli(
        ["tasks", "update", "t1", "--status", "DONE"],
        folder,
        env_for(tmp_path, BRIDGE_USER_EMAIL="kate@acme.test"),
        rec,
    )

    assert code == EXIT_OK, out
    patches = _patches(rec)
    assert len(patches) == 1
    assert patches[0]["body"]["actorEmail"] == "kate@acme.test"

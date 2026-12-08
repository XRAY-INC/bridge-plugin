"""Follow-ups from the adversarial review of PR #5 (user command words, decide list paging, decide show)."""

from __future__ import annotations

import io
import json
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from bridge_plugin import config as config_module
from bridge_plugin.cli import run_cli
from bridge_plugin.client import BridgeClient
from bridge_plugin.config import resolve_config
from bridge_plugin.mcp_server import _fetch_open_decisions, handle_jsonrpc_message


class NonTTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return False


def _bind(tmp_path: Path, **extra: Any) -> dict[str, str]:
    (tmp_path / ".bridge.json").write_text(
        json.dumps(
            {
                "plugin": "bridge",
                "organizationId": "org_northstar",
                "apiUrl": "https://bridge.xray.tech",
                "repository": "northstar/web-app",
                **extra,
            }
        ),
        encoding="utf-8",
    )
    return {
        "BRIDGE_API_KEY": "xrkey_v1.review_followups_key",
        "BRIDGE_CREDENTIALS_PATH": str(tmp_path / "creds.json"),
    }


def _write_creds(tmp_path: Path, **identity: str) -> None:
    (tmp_path / "creds.json").write_text(json.dumps(identity), encoding="utf-8")


def _saved(tmp_path: Path) -> dict[str, Any]:
    path = tmp_path / "creds.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {k: data.get(k) for k in ("userAlias", "userName", "userEmail")}


def _ok(_req: Any, _timeout: float) -> tuple[int, bytes]:
    return 200, json.dumps({"ok": True, "people": []}).encode("utf-8")


@pytest.fixture(autouse=True)
def _reset_warning() -> None:
    config_module._warned_reserved_identity = False


# --- An identity already saved as a command word -------------------------------------------------


@pytest.mark.parametrize("word", ["list", "List", "clear", "logout", "me"])
def test_saved_command_word_is_not_used_as_identity(
    tmp_path: Path, word: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Machines that ran `brg user list` before PR #5 still have "list" saved: stop acting as it."""
    env = _bind(tmp_path)
    _write_creds(tmp_path, userAlias=word, userName=word.title())
    cfg = resolve_config(cwd=tmp_path, env=env)
    assert cfg.user_alias is None
    assert cfg.user_name is None
    assert cfg.user_email is None
    assert cfg.user_source == "none"
    err = capsys.readouterr().err
    assert f"ignoring teammate identity '{word.lower()}'" in err
    assert "brg user --clear" in err


def test_warning_is_printed_once_per_process(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env = _bind(tmp_path)
    _write_creds(tmp_path, userAlias="list")
    resolve_config(cwd=tmp_path, env=env)
    resolve_config(cwd=tmp_path, env=env)
    assert capsys.readouterr().err.count("ignoring teammate identity") == 1


def test_command_word_that_is_a_real_roster_alias_is_kept(tmp_path: Path) -> None:
    """A shared mailbox really called "team" is a teammate, not the roster command."""
    env = _bind(tmp_path, teamRoster={"team": {"email": "team@northstar.com", "name": "Team Inbox"}})
    _write_creds(tmp_path, userAlias="team")
    cfg = resolve_config(cwd=tmp_path, env=env)
    assert cfg.user_email == "team@northstar.com"
    assert cfg.user_source == "credentials"


def test_command_word_with_an_explicit_email_is_kept(tmp_path: Path) -> None:
    env = _bind(tmp_path)
    _write_creds(tmp_path, userAlias="none", userEmail="bob@northstar.com")
    cfg = resolve_config(cwd=tmp_path, env=env)
    assert cfg.user_email == "bob@northstar.com"


def test_command_word_with_a_derived_email_is_not_kept(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Before PR #5, `brg user list` in a workspace with an emailDomain saved "list" AND the
    derived list@northstar.com. The email is not "someone else", so the pair is ignored too."""
    env = _bind(tmp_path, emailDomain="northstar.com")
    _write_creds(tmp_path, userAlias="list", userEmail="list@northstar.com", userName="List")
    cfg = resolve_config(cwd=tmp_path, env=env)
    assert (cfg.user_alias, cfg.user_email, cfg.user_source) == (None, None, "none")
    assert "ignoring teammate identity 'list'" in capsys.readouterr().err


# --- `brg user <word>` ----------------------------------------------------------------------------


def test_user_word_with_email_sets_that_identity(tmp_path: Path) -> None:
    """`brg user none --email bob@…` names a person; it must not clear the identity."""
    env = _bind(tmp_path)
    code = run_cli(
        ["user", "none", "--email", "bob@northstar.com", "--json"],
        cwd=tmp_path,
        env=env,
        stdout_stream=NonTTYBuffer(),
        transport=_ok,
    )
    assert code == 0
    assert _saved(tmp_path).get("userEmail") == "bob@northstar.com"


@pytest.mark.parametrize(
    "argv",
    [
        ["user", "team", "--name", "Team Inbox"],
        ["user", "list", "--email", "list@northstar.com"],
        ["whoami", "me", "--name", "Me"],
    ],
)
def test_user_refuses_a_command_word_that_the_next_command_would_ignore(tmp_path: Path, argv: list[str]) -> None:
    """Save time and resolve time share one rule: nothing is saved that the next command drops."""
    env = _bind(tmp_path)
    out = NonTTYBuffer()
    code = run_cli([*argv, "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=_ok)
    assert code == 1
    assert json.loads(out.getvalue())["error"] == "RESERVED_USER_WORD"
    assert not any(_saved(tmp_path).values())


@pytest.mark.parametrize("word", ["clear", "logout", "me", "show"])
def test_user_command_words_never_wait_on_the_network(tmp_path: Path, word: str) -> None:
    """`brg user clear` offline used to wait out a 10 s roster fetch before clearing."""
    env = _bind(tmp_path)
    seen: list[str] = []

    def offline(req: Any, _timeout: float) -> tuple[int, bytes]:
        seen.append(req.full_url)
        raise OSError("network unreachable")

    code = run_cli(["user", word, "--json"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=offline)
    assert code == 0
    assert seen == []


def test_user_list_fetches_the_roster_once(tmp_path: Path) -> None:
    env = _bind(tmp_path)
    seen: list[str] = []

    def transport(req: Any, _timeout: float) -> tuple[int, bytes]:
        seen.append(req.full_url)
        return 200, json.dumps({"ok": True, "teamRoster": [{"alias": "kate", "email": "kate@northstar.com"}]}).encode()

    out = NonTTYBuffer()
    assert run_cli(["user", "list", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=transport) == 0
    assert sum("/api/v1/fleet/context" in u for u in seen) == 1
    assert json.loads(out.getvalue())["count"] == 1


def test_user_team_selects_a_roster_teammate_called_team(tmp_path: Path) -> None:
    env = _bind(tmp_path, teamRoster={"team": {"email": "team@northstar.com", "name": "Team Inbox"}})
    out = NonTTYBuffer()
    code = run_cli(["user", "team", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=_ok)
    assert code == 0
    assert "roster" not in json.loads(out.getvalue())
    assert _saved(tmp_path).get("userEmail") == "team@northstar.com"


def test_user_team_without_such_teammate_lists_the_roster(tmp_path: Path) -> None:
    env = _bind(tmp_path)
    out = NonTTYBuffer()
    code = run_cli(["user", "team", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=_ok)
    assert code == 0
    assert "roster" in json.loads(out.getvalue())
    assert not any(_saved(tmp_path).values())


def test_user_logout_clears_identity_and_says_the_key_is_kept(tmp_path: Path) -> None:
    env = _bind(tmp_path)
    run_cli(["user", "alice@northstar.com", "--json"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=_ok)
    out = NonTTYBuffer()
    code = run_cli(["user", "logout", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=_ok)
    assert code == 0
    payload = json.loads(out.getvalue())
    assert payload["apiKeyKept"] is True
    assert not any(_saved(tmp_path).values())


def test_user_clear_word_does_not_claim_a_kept_key(tmp_path: Path) -> None:
    env = _bind(tmp_path)
    out = NonTTYBuffer()
    run_cli(["user", "clear", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=_ok)
    assert "apiKeyKept" not in json.loads(out.getvalue())


# --- `brg decide list` paging -----------------------------------------------------------------------


def _decisions(n: int) -> list[dict[str, Any]]:
    return [
        {"id": f"dec_{i}", "title": f"Decision {i}", "status": "DECIDED", "urgency": "STANDARD", "rankings": []}
        for i in range(n)
    ]


def _list_transport(n_returned: int, seen: list[str]) -> Any:
    def transport(req: Any, _timeout: float) -> tuple[int, bytes]:
        seen.append(req.full_url)
        return 200, json.dumps({"ok": True, "count": n_returned, "decisions": _decisions(n_returned)}).encode("utf-8")

    return transport


def test_exactly_limit_results_is_not_flagged(tmp_path: Path) -> None:
    """Five cards and --limit 5 is the whole list: the old check called it cut off."""
    env = _bind(tmp_path)
    seen: list[str] = []
    out = NonTTYBuffer()
    code = run_cli(
        ["decide", "list", "--limit", "5", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=_list_transport(5, seen)
    )
    assert code == 0
    assert "limit=6" in seen[0]
    payload = json.loads(out.getvalue())
    assert "truncated" not in payload
    assert len(payload["decisions"]) == 5


def test_one_more_than_limit_is_trimmed_and_flagged_certain(tmp_path: Path) -> None:
    env = _bind(tmp_path)
    seen: list[str] = []
    out = NonTTYBuffer()
    run_cli(["decide", "list", "--limit", "5", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=_list_transport(6, seen))
    payload = json.loads(out.getvalue())
    assert len(payload["decisions"]) == 5
    assert payload["count"] == 5
    assert payload["truncated"] is True
    assert payload["truncatedCertain"] is True
    assert "older ones exist" in payload["note"]


def test_full_page_at_server_cap_is_flagged_uncertain(tmp_path: Path) -> None:
    env = _bind(tmp_path)
    seen: list[str] = []
    out = NonTTYBuffer()
    # Audit PR 14 (CLI-29): the default is 50; the cap is reached with --limit 100.
    run_cli(["decide", "list", "--limit", "100", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=_list_transport(100, seen))
    assert "limit=100" in seen[0]
    payload = json.loads(out.getvalue())
    assert payload["truncated"] is True
    assert payload["truncatedCertain"] is False
    assert "older ones may exist" in payload["note"]


def test_limit_above_cap_is_clamped(tmp_path: Path) -> None:
    env = _bind(tmp_path)
    seen: list[str] = []
    run_cli(["decide", "list", "--limit", "500", "--json"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=_list_transport(3, seen))
    assert "limit=100" in seen[0]


@pytest.mark.parametrize("bad", ["0", "-3"])
def test_non_positive_limit_is_an_error(tmp_path: Path, bad: str) -> None:
    env = _bind(tmp_path)
    seen: list[str] = []
    out = NonTTYBuffer()
    code = run_cli(["decide", "list", "--limit", bad, "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=_list_transport(3, seen))
    assert code == 1
    assert json.loads(out.getvalue())["error"] == "INVALID_LIMIT"
    assert seen == []


# --- `brg decide show` ------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 500])
def test_show_reports_request_failures_instead_of_not_found(tmp_path: Path, status: int) -> None:
    env = _bind(tmp_path)

    def transport(_req: Any, _timeout: float) -> tuple[int, bytes]:
        return status, json.dumps({"ok": False, "error": "BOOM"}).encode("utf-8")

    out = NonTTYBuffer()
    code = run_cli(["decide", "show", "dec_real", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=transport)
    assert code != 0
    assert "DECISION_NOT_FOUND" not in out.getvalue()


def test_show_not_found_names_the_workspace_and_does_not_assert_deletion(tmp_path: Path) -> None:
    env = _bind(tmp_path)

    def transport(_req: Any, _timeout: float) -> tuple[int, bytes]:
        return 200, json.dumps({"ok": True, "decisions": []}).encode("utf-8")

    out = NonTTYBuffer()
    code = run_cli(["decide", "show", "dec_missing", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=transport)
    assert code == 1
    payload = json.loads(out.getvalue())
    assert payload["error"] == "DECISION_NOT_FOUND"
    assert payload["organizationId"] == "org_northstar"


# --- MCP ------------------------------------------------------------------------------------------


def _mcp(tmp_path: Path, transport: Any) -> tuple[Any, BridgeClient]:
    env = {**_bind(tmp_path), "BRIDGE_ORG_ID": "org_northstar"}
    cfg = resolve_config(cwd=tmp_path, env=env)
    return cfg, BridgeClient(cfg, agent_id="claude-code", transport=transport, env=env)


def test_mcp_decide_list_defaults_to_50_and_says_when_more_exist(tmp_path: Path) -> None:
    """Audit PR 14 (CLI-29): one default everywhere, the server's 50 (it was 25 here and 100 in the
    CLI). It asks for 51 so "more exist" is a fact."""
    seen: list[str] = []
    cfg, client = _mcp(tmp_path, _list_transport(51, seen))
    res = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "bridge_decide", "arguments": {"action": "list"}}},
        config=cfg,
        client=client,
    )
    assert any("limit=51" in url for url in seen)
    payload = json.loads(res["result"]["content"][0]["text"])
    assert len(payload["decisions"]) == 50
    assert payload["truncatedCertain"] is True


def test_mcp_decide_list_takes_limit_and_status_and_rejects_zero(tmp_path: Path) -> None:
    seen: list[str] = []
    cfg, client = _mcp(tmp_path, _list_transport(3, seen))
    handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "bridge_decide", "arguments": {"action": "list", "limit": 3, "status": "open"}},
        },
        config=cfg,
        client=client,
    )
    assert "limit=4" in seen[-1] and "status=OPEN" in seen[-1]

    res = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "bridge_decide", "arguments": {"action": "list", "limit": 0}},
        },
        config=cfg,
        client=client,
    )
    assert json.loads(res["result"]["content"][0]["text"])["error"] == "INVALID_LIMIT"

    tools = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, config=cfg, client=client)
    decide = next(t for t in tools["result"]["tools"] if t["name"] == "bridge_decide")
    assert decide["inputSchema"]["properties"]["limit"] == {"type": "integer", "minimum": 1, "maximum": 100}
    assert decide["inputSchema"]["properties"]["status"] == {"type": "string"}


def _open_cards(n_other: int, mine: list[dict[str, Any]]) -> list[dict[str, Any]]:
    other = [
        {"id": f"other_{i}", "status": "OPEN", "repositoryFullName": "northstar/api", "rankings": []}
        for i in range(n_other)
    ]
    return mine + other


def _server_filtered_transport(mine: list[dict[str, Any]], n_other: int, seen: list[str]) -> Any:
    """Fakes GET /api/v1/decide on origin/main: `repository` is applied before the page is taken."""

    def transport(req: Any, _timeout: float) -> tuple[int, bytes]:
        seen.append(req.full_url)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(req.full_url).query))
        cards = mine if query.get("repository") else _open_cards(n_other, mine)
        cards = cards[: int(query.get("limit", "50"))]
        return 200, json.dumps({"ok": True, "count": len(cards), "decisions": cards}).encode("utf-8")

    return transport


def test_open_decisions_ask_the_server_for_this_repository(tmp_path: Path) -> None:
    """Audit PR 14 (CLI-29): the server now filters by repository before paging, so the fetch passes
    `repository` instead of filtering the org's newest page here. 300 open cards elsewhere in the
    org no longer hide this repo's older ones."""
    seen: list[str] = []
    mine = [
        {"id": "own_project", "status": "OPEN", "repositoryFullName": "northstar/web-app", "rankings": []},
        {"id": "via_task", "status": "OPEN", "project": {"repositoryFullName": "NorthStar/Web-App"}, "rankings": []},
    ]
    cfg, client = _mcp(tmp_path, _server_filtered_transport(mine, 300, seen))
    resp = _fetch_open_decisions(cfg, client)
    assert "repository=northstar%2Fweb-app" in seen[0]
    assert "limit=51" in seen[0] and "status=OPEN" in seen[0]
    assert [d["id"] for d in resp.data["decisions"]] == ["own_project", "via_task"]
    assert "truncated" not in resp.data


def test_open_decisions_flag_more_when_the_repository_has_more_than_a_page(tmp_path: Path) -> None:
    seen: list[str] = []
    mine = [{"id": f"own_{i}", "status": "OPEN", "rankings": []} for i in range(60)]
    cfg, client = _mcp(tmp_path, _server_filtered_transport(mine, 0, seen))
    resp = _fetch_open_decisions(cfg, client)
    assert len(resp.data["decisions"]) == 50
    assert resp.data["truncated"] is True
    assert "for this repository" in resp.data["note"]


def test_mcp_user_switch_can_resolve_a_teammate_from_the_server_roster(tmp_path: Path) -> None:
    """The MCP path passed no client, so a roster alias could never be fetched from the server."""

    def transport(req: Any, _timeout: float) -> tuple[int, bytes]:
        if "/api/v1/fleet/context" in req.full_url:
            return 200, json.dumps(
                {"ok": True, "teamRoster": [{"alias": "kate", "email": "kate@northstar.com", "name": "Kate"}]}
            ).encode("utf-8")
        return 200, json.dumps({"ok": True}).encode("utf-8")

    cfg, client = _mcp(tmp_path, transport)
    res = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "bridge_context", "arguments": {"user": "kate", "session": False}},
        },
        config=cfg,
        client=client,
    )
    payload = json.loads(res["result"]["content"][0]["text"])
    assert "kate@northstar.com" in json.dumps(payload)

"""`brg user list` must not save "list" as your identity; `brg decide list` must say when it is cut off."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from bridge_plugin.cli import run_cli


class NonTTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return False


def _env(tmp_path: Path) -> dict[str, str]:
    (tmp_path / ".bridge.json").write_text(
        json.dumps(
            {
                "plugin": "bridge",
                "organizationId": "org_northstar",
                "apiUrl": "https://bridge.xray.tech",
                "repository": "northstar/web-app",
            }
        ),
        encoding="utf-8",
    )
    return {
        "BRIDGE_API_KEY": "xrkey_v1.user_words_test_key",
        "BRIDGE_CREDENTIALS_PATH": str(tmp_path / "creds.json"),
    }


def _saved_identity(tmp_path: Path) -> dict[str, Any]:
    path = tmp_path / "creds.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {k: data.get(k) for k in ("userAlias", "userName", "userEmail")}


def _no_network(_req: Any, _timeout: float) -> tuple[int, bytes]:
    return 200, json.dumps({"ok": True, "people": []}).encode("utf-8")


@pytest.mark.parametrize("word", ["list", "ls", "roster", "LIST"])
def test_user_list_words_show_roster_and_save_nothing(tmp_path: Path, word: str) -> None:
    env = _env(tmp_path)
    out = NonTTYBuffer()
    code = run_cli(["user", word, "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=_no_network)
    assert code == 0
    payload = json.loads(out.getvalue())
    assert "roster" in payload
    assert not any(_saved_identity(tmp_path).values())


def test_user_clear_word_clears_identity(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run_cli(["user", "alice@acme.com", "--json"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=_no_network)
    assert _saved_identity(tmp_path).get("userEmail") == "alice@acme.com"

    code = run_cli(["user", "clear", "--json"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=_no_network)
    assert code == 0
    assert not any(_saved_identity(tmp_path).values())


def test_real_alias_still_saves(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run_cli(["user", "alice@acme.com", "--json"], cwd=tmp_path, env=env, stdout_stream=NonTTYBuffer(), transport=_no_network)
    assert _saved_identity(tmp_path).get("userEmail") == "alice@acme.com"


def _decisions(n: int) -> list[dict[str, Any]]:
    return [
        {"id": f"dec_{i}", "title": f"Decision {i}", "status": "DECIDED", "urgency": "STANDARD", "rankings": []}
        for i in range(n)
    ]


def test_decide_list_at_server_max_flags_a_full_page(tmp_path: Path) -> None:
    # Audit PR 14 (CLI-29): the default is now 50, the server's own; --limit 100 is the cap.
    env = _env(tmp_path)
    seen: list[str] = []

    def transport(req: Any, _timeout: float) -> tuple[int, bytes]:
        seen.append(req.full_url)
        return 200, json.dumps({"ok": True, "decisions": _decisions(100)}).encode("utf-8")

    out = NonTTYBuffer()
    code = run_cli(["decide", "list", "--limit", "100", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=transport)
    assert code == 0
    assert "limit=100" in seen[0]
    payload = json.loads(out.getvalue())
    assert payload["truncated"] is True
    assert "older ones may exist" in payload["note"]


def test_decide_list_short_page_is_not_flagged(tmp_path: Path) -> None:
    env = _env(tmp_path)

    def transport(_req: Any, _timeout: float) -> tuple[int, bytes]:
        return 200, json.dumps({"ok": True, "decisions": _decisions(49)}).encode("utf-8")

    out = NonTTYBuffer()
    run_cli(["decide", "list", "--json"], cwd=tmp_path, env=env, stdout_stream=out, transport=transport)
    assert "truncated" not in json.loads(out.getvalue())

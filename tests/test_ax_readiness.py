"""Agent AX discoverability & MCP protocol readiness tests."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any

from bridge_plugin.commands.auth import (
    handle_auth_login,
    handle_auth_whoami,
    handle_init,
    handle_status,
)
from bridge_plugin.commands.decide import _parse_caveats_input
from bridge_plugin.commands.tasks import (
    handle_jobs_claim,
    handle_jobs_complete,
    handle_jobs_dispatch,
    handle_tasks_capsule,
)
from bridge_plugin.client import BridgeClient
from bridge_plugin.config import resolve_config
from bridge_plugin.mcp_server import (
    MCP_TOOLS,
    SUPPORTED_MCP_PROTOCOL_VERSIONS,
    handle_jsonrpc_message,
)
from bridge_plugin.runtime import EXIT_AUTH_MISSING, EXIT_ERROR


class _NonTTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return False


def _assert_schema_types(node: Any, path: str) -> None:
    if isinstance(node, dict):
        assert isinstance(node.get("type"), str) and node["type"], f"Missing explicit 'type' at {path}"
        if node["type"] == "array" and "items" in node:
            _assert_schema_types(node["items"], f"{path}[]")
        if "properties" in node and isinstance(node["properties"], dict):
            for prop_name, prop_schema in node["properties"].items():
                _assert_schema_types(prop_schema, f"{path}.{prop_name}")


def test_mcp_tool_properties_have_explicit_types() -> None:
    """Every property (recursively) across every tool in MCP_TOOLS must declare an explicit JSON Schema type."""
    for tool in MCP_TOOLS:
        schema = tool["inputSchema"]
        _assert_schema_types(schema, tool["name"])


def test_mcp_tools_have_exact_expected_annotations() -> None:
    """Every tool in MCP_TOOLS must declare exact expected (readOnlyHint, destructiveHint, idempotentHint) hints."""
    expected: dict[str, tuple[bool, bool, bool]] = {
        "bridge_context": (False, False, True),
        "bridge_context_pull": (True, False, True),
        "bridge_brief_latest": (True, False, True),
        "bridge_seam": (False, True, False),
        "bridge_decide": (False, True, False),
        "bridge_scope": (False, True, False),
        "bridge_job": (False, True, False),
        "bridge_fact": (False, False, False),
    }
    assert {t["name"] for t in MCP_TOOLS} == set(expected)
    for tool in MCP_TOOLS:
        annotations = tool.get("annotations")
        assert isinstance(annotations, dict), f"Missing annotations on {tool['name']}"
        actual = (
            annotations.get("readOnlyHint"),
            annotations.get("destructiveHint"),
            annotations.get("idempotentHint"),
        )
        assert actual == expected[tool["name"]], (
            f"Unexpected annotations on {tool['name']}: got {actual}, expected {expected[tool['name']]}"
        )
        assert annotations.get("openWorldHint") is True


def test_mcp_tool_descriptions_contain_no_steering_phrases() -> None:
    """Tool descriptions must stay factual without steering directives."""
    forbidden = ("ask user before", "always call", "you must")
    for tool in MCP_TOOLS:
        desc = tool["description"].lower()
        for phrase in forbidden:
            assert phrase not in desc, f"Steering phrase {phrase!r} found in {tool['name']} description"


def test_mcp_initialize_negotiates_supported_protocol_versions(tmp_path: Path) -> None:
    """initialize negotiates client protocolVersion when supported, otherwise defaults to latest."""
    cfg = resolve_config(cwd=tmp_path, env={"BRIDGE_CREDENTIALS_PATH": str(tmp_path / "creds.json")})
    client = BridgeClient(cfg, agent_id="test", env=cfg.env)

    assert SUPPORTED_MCP_PROTOCOL_VERSIONS == ("2025-06-18", "2025-03-26", "2024-11-05")
    for ver in SUPPORTED_MCP_PROTOCOL_VERSIONS:
        resp = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": ver}},
            config=cfg,
            client=client,
        )
        assert resp is not None
        assert resp["result"]["protocolVersion"] == ver

    fallback = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}},
        config=cfg,
        client=client,
    )
    assert fallback is not None
    assert fallback["result"]["protocolVersion"] == "2025-06-18"

    empty = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {}},
        config=cfg,
        client=client,
    )
    assert empty is not None
    assert empty["result"]["protocolVersion"] == "2025-06-18"


def test_auth_login_error_messages_guide_signup_and_key_format(tmp_path: Path) -> None:
    """Missing and malformed keys exit 3 and include signup URL + exact xrkey_v1 key format."""
    env = {"BRIDGE_CREDENTIALS_PATH": str(tmp_path / "creds.json")}
    cfg = resolve_config(cwd=tmp_path, env=env)
    client = BridgeClient(cfg, agent_id="test", env=env)

    for raw_key, expected_code in (
        (None, "API_KEY_REQUIRED"),
        ("not-a-bridge-key", "INVALID_API_KEY"),
        ("xrkey_v1.<payload>.<signature>", "INVALID_API_KEY"),
        ("xrkey_v1.onlyone", "INVALID_API_KEY"),
    ):
        calls: list[Any] = []

        def _transport(req: Any, _timeout: float) -> tuple[int, bytes]:
            calls.append(req)
            return 200, b"{}"

        local_client = BridgeClient(cfg, agent_id="test", env=env, transport=_transport)
        out = _NonTTYBuffer()
        ns = argparse.Namespace(api_key=raw_key, url=None, org=None, email=None)
        code = handle_auth_login(ns, cfg, local_client, force_json=True, stdout_stream=out)
        assert code == EXIT_AUTH_MISSING
        payload = json.loads(out.getvalue())
        assert payload["ok"] is False
        assert payload["error"] == expected_code
        assert "https://bridge.xray.tech/signup" in payload["message"]
        assert "xrkey_v1.<payload>.<signature>" in payload["message"]
        assert calls == []
        assert not (tmp_path / "creds.json").exists()


def test_auth_login_offline_rejects_undecodable_key(tmp_path: Path) -> None:
    """Offline login with an undecodable key payload fails with UNVERIFIED_OFFLINE (exit 3) and saves nothing."""
    creds_path = tmp_path / "creds.json"
    env = {"BRIDGE_CREDENTIALS_PATH": str(creds_path)}
    cfg = resolve_config(cwd=tmp_path, env=env)

    def offline(_req: Any, _timeout: float) -> tuple[int, bytes]:
        raise ConnectionError("offline")

    client = BridgeClient(cfg, agent_id="test", env=env, transport=offline)
    out = _NonTTYBuffer()
    ns = argparse.Namespace(api_key="xrkey_v1.notjson.sig", url=None, org=None, email=None)
    code = handle_auth_login(ns, cfg, client, force_json=True, stdout_stream=out)
    assert code == EXIT_AUTH_MISSING
    payload = json.loads(out.getvalue())
    assert payload["ok"] is False
    assert payload["authenticated"] is False
    assert payload["verified"] is False
    assert payload["error"] == "UNVERIFIED_OFFLINE"
    assert "https://bridge.xray.tech/signup" in payload["message"]
    assert "xrkey_v1.<payload>.<signature>" in payload["message"]
    assert not creds_path.exists()


def test_exit_3_errors_include_signup_and_key_format_hint(tmp_path: Path) -> None:
    """whoami, init, status, and client AUTH_OR_CONFIG_MISSING all include signup URL and key format."""
    env = {"BRIDGE_CREDENTIALS_PATH": str(tmp_path / "creds.json")}
    cfg = resolve_config(cwd=tmp_path, env=env)
    client = BridgeClient(cfg, agent_id="test", env=env)

    whoami_out = _NonTTYBuffer()
    assert handle_auth_whoami(argparse.Namespace(verify=False), cfg, client, force_json=True, stdout_stream=whoami_out) == EXIT_AUTH_MISSING
    whoami_msg = json.loads(whoami_out.getvalue())["message"]
    assert "https://bridge.xray.tech/signup" in whoami_msg
    assert "xrkey_v1.<payload>.<signature>" in whoami_msg

    init_out = _NonTTYBuffer()
    assert handle_init(argparse.Namespace(org=None), cfg, client, force_json=True, stdout_stream=init_out) == EXIT_ERROR
    init_msg = json.loads(init_out.getvalue())["message"]
    assert "https://bridge.xray.tech/signup" in init_msg
    assert "xrkey_v1.<payload>.<signature>" in init_msg

    status_out = _NonTTYBuffer()
    assert handle_status(argparse.Namespace(), cfg, client, force_json=True, stdout_stream=status_out) == EXIT_AUTH_MISSING
    status_msg = json.loads(status_out.getvalue())["message"]
    assert "https://bridge.xray.tech/signup" in status_msg
    assert "xrkey_v1.<payload>.<signature>" in status_msg

    client_resp = client.request("GET", "/api/v1/fleet/api-keys", require_auth=True, allow_unbound=True)
    assert client_resp.exit_code == EXIT_AUTH_MISSING
    assert client_resp.error == "AUTH_OR_CONFIG_MISSING"
    assert "https://bridge.xray.tech/signup" in client_resp.data["message"]
    assert "xrkey_v1.<payload>.<signature>" in client_resp.data["message"]


def test_jobs_normalize_array_globs_and_files(tmp_path: Path) -> None:
    """Array globs/files are preserved as clean string lists rather than stringified Python repr."""
    (tmp_path / ".bridge.json").write_text(
        json.dumps({"plugin": "bridge", "organizationId": "org_a", "apiUrl": "https://bridge.test", "repository": "acme/api"}),
        encoding="utf-8",
    )
    env = {"BRIDGE_API_KEY": "xrkey_v1.payload.sig", "BRIDGE_CREDENTIALS_PATH": str(tmp_path / "creds.json")}
    cfg = resolve_config(cwd=tmp_path, env=env)
    captured: list[tuple[str, dict[str, Any]]] = []

    def transport(req: Any, _timeout: float) -> tuple[int, bytes]:
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        captured.append((req.full_url, body))
        return 200, json.dumps({"ok": True, "capsule": {"id": "cap_1"}, "job": {"id": "job_1", "taskId": "task_1"}}).encode("utf-8")

    client = BridgeClient(cfg, agent_id="test", env=env, transport=transport)

    handle_jobs_dispatch(
        argparse.Namespace(
            task_flag="task_1",
            task_id="task_1",
            capsule="",
            goal="Ship auth",
            verify_cmd="pytest",
            harness="claude-code",
            frozen_globs=["src/auth/*", "prisma/**"],
            markdown=None,
        ),
        cfg,
        client,
        force_json=True,
        stdout_stream=_NonTTYBuffer(),
    )
    assert captured[0][1]["frozenGlobs"] == ["src/auth/*", "prisma/**"]

    handle_jobs_claim(
        argparse.Namespace(job_id="job_1", agent="codex", branch="feat/auth", globs=["src/auth/*"], ttl=30),
        cfg,
        client,
        force_json=True,
        stdout_stream=_NonTTYBuffer(),
    )
    assert captured[2][1]["claimedGlobs"] == ["src/auth/*"]

    handle_jobs_complete(
        argparse.Namespace(job_id="job_1", files=["src/auth/login.py", "tests/test_login.py"], failed=False, notes="done", commit="abc123", pr=None),
        cfg,
        client,
        force_json=True,
        stdout_stream=_NonTTYBuffer(),
    )
    assert captured[3][1]["receiptSummary"]["filesModified"] == ["src/auth/login.py", "tests/test_login.py"]

    handle_tasks_capsule(
        argparse.Namespace(compile_all=False, task_id="task_1", frozen_globs=["migrations/**"], verify_cmd="pytest"),
        cfg,
        client,
        force_json=True,
        stdout_stream=_NonTTYBuffer(),
    )
    assert captured[4][1]["frozenGlobs"] == ["migrations/**"]


def test_parse_caveats_list_does_not_split_pipes() -> None:
    """List caveats keep pipe characters intact instead of splitting each item on '|'."""
    assert _parse_caveats_input(["p95|p99 may regress", "second"]) == [
        "p95|p99 may regress",
        "second",
    ]
    assert _parse_caveats_input(["  [not json]  ", "second|third"]) == [
        "[not json]",
        "second|third",
    ]
    assert _parse_caveats_input("a|b") == ["a", "b"]


def test_skills_and_bundled_assets_are_byte_for_byte_identical() -> None:
    """skills/ and src/bridge_plugin/assets/skills/ must stay identical."""
    repo_root = Path(__file__).resolve().parents[1]
    skills_dir = repo_root / "skills"
    assets_dir = repo_root / "src" / "bridge_plugin" / "assets" / "skills"

    skill_files = sorted(p.relative_to(skills_dir) for p in skills_dir.rglob("*") if p.is_file())
    asset_files = sorted(p.relative_to(assets_dir) for p in assets_dir.rglob("*") if p.is_file())
    assert skill_files == asset_files
    for rel in skill_files:
        assert (skills_dir / rel).read_bytes() == (assets_dir / rel).read_bytes(), (
            f"Drift between skills/{rel} and assets/skills/{rel}"
        )

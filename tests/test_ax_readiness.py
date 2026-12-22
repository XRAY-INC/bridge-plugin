"""Agent AX discoverability & MCP protocol readiness tests."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any

from bridge_plugin.commands.auth import handle_auth_login
from bridge_plugin.client import BridgeClient
from bridge_plugin.config import resolve_config
from bridge_plugin.mcp_server import (
    MCP_TOOLS,
    SUPPORTED_MCP_PROTOCOL_VERSIONS,
    handle_jsonrpc_message,
)
from bridge_plugin.runtime import EXIT_AUTH_MISSING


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


def test_mcp_tools_have_boolean_annotations() -> None:
    """Every tool in MCP_TOOLS must declare boolean MCP annotation hints."""
    required_hints = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
    for tool in MCP_TOOLS:
        annotations = tool.get("annotations")
        assert isinstance(annotations, dict), f"Missing annotations on {tool['name']}"
        for hint in required_hints:
            assert isinstance(annotations.get(hint), bool), (
                f"Annotation {hint!r} on {tool['name']} must be bool, got {annotations.get(hint)!r}"
            )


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

    for raw_key, expected_code in ((None, "API_KEY_REQUIRED"), ("not-a-bridge-key", "INVALID_API_KEY")):
        out = _NonTTYBuffer()
        ns = argparse.Namespace(api_key=raw_key, url=None, org=None, email=None)
        code = handle_auth_login(ns, cfg, client, force_json=True, stdout_stream=out)
        assert code == EXIT_AUTH_MISSING
        payload = json.loads(out.getvalue())
        assert payload["ok"] is False
        assert payload["error"] == expected_code
        assert "https://bridge.xray.tech/signup" in payload["message"]
        assert "xrkey_v1.<payload>.<signature>" in payload["message"]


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

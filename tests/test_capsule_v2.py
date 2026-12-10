"""Tests for Bridge Plugin Capsule v2 support (issue #2): brg capsule, tasks start auto-surface, and MCP parity."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

from bridge_plugin.cli import run_cli
from bridge_plugin.client import BridgeClient
from bridge_plugin.config import resolve_config
from bridge_plugin.mcp_server import MCP_TOOLS, handle_jsonrpc_message
from bridge_plugin.runtime import EXIT_OK


class NonTTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return False


def _setup_repo(tmp_path: Path) -> tuple[dict[str, str], BridgeClient]:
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
    env = {
        "BRIDGE_API_KEY": "xrkey_v1.capsule_test_key",
        "BRIDGE_CREDENTIALS_PATH": str(tmp_path / "creds.json"),
    }
    cfg = resolve_config(cwd=tmp_path, env=env)
    return env, BridgeClient(cfg, agent_id="claude-code", env=env)


def test_brg_capsule_get_recompile_and_search(tmp_path: Path) -> None:
    env, _ = _setup_repo(tmp_path)
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def transport(req: Any, _timeout: float) -> tuple[int, bytes]:
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        calls.append((req.get_method(), req.full_url, body))
        if "/api/v1/tasks" in req.full_url and req.get_method() == "GET":
            return 200, json.dumps(
                {
                    "ok": True,
                    "tasks": [
                        {"id": "task_done", "title": "Rotate signing keys", "status": "DONE"},
                        {"id": "task_202", "title": "Harden Webhook HMAC verification", "status": "TODO"},
                    ],
                }
            ).encode("utf-8")
        if "/api/v1/fleet/capsules" in req.full_url and req.get_method() == "GET":
            return 200, json.dumps(
                {
                    "ok": True,
                    "capsule": {
                        "id": "cap_v2_202",
                        "taskId": "task_202",
                        "version": 2,
                        "taskKind": "engineering",
                        "goalSummary": "Verify HMAC signatures before parsing webhook payloads.",
                        "verificationCommand": "npm test",
                        "frozenGlobs": ["prisma/migrations/**"],
                        "episodicCitations": [{"statement": "PR #163 spec", "sourceProvider": "github"}],
                        "proceduralRules": {"acceptanceCriteria": ["Reject invalid HMAC with 401"]},
                        "compiledMarkdown": "# Capsule v2\n## Definition of Done\n- Reject invalid HMAC with 401",
                    },
                }
            ).encode("utf-8")
        if "/api/v1/fleet/capsules" in req.full_url and req.get_method() == "POST":
            return 201, json.dumps(
                {
                    "ok": True,
                    "capsule": {
                        "id": "cap_v2_recompiled",
                        "taskId": body.get("taskId"),
                        "version": 3,
                        "taskKind": "ops",
                        "goalSummary": "Recompiled goal",
                        "compiledMarkdown": "# Capsule v3",
                    },
                }
            ).encode("utf-8")
        return 200, json.dumps({"ok": True}).encode("utf-8")

    # 1. Default GET by taskId
    out_get = NonTTYBuffer()
    code_get = run_cli(["capsule", "task_202", "--json"], cwd=tmp_path, env=env, stdout_stream=out_get, transport=transport)
    assert code_get == EXIT_OK
    data_get = json.loads(out_get.getvalue())
    assert data_get["version"] == 2
    assert data_get["taskKind"] == "engineering"
    assert data_get["canonicalUrl"] == "https://bridge.xray.tech/tasks/task_202"
    assert data_get["recompiled"] is False
    assert calls[0][0] == "GET" and "taskId=task_202" in calls[0][1] and "compile=1" in calls[0][1]

    # 2. Search phrase resolution -> prefers open task
    calls.clear()
    out_search = NonTTYBuffer()
    code_search = run_cli(["capsule", "webhook hmac", "--json"], cwd=tmp_path, env=env, stdout_stream=out_search, transport=transport)
    assert code_search == EXIT_OK
    data_search = json.loads(out_search.getvalue())
    assert data_search["taskId"] == "task_202"
    assert data_search["matchedTask"]["id"] == "task_202"
    assert calls[0][0] == "GET" and "/api/v1/tasks" in calls[0][1]
    assert calls[1][0] == "GET" and "taskId=task_202" in calls[1][1]

    # 3. --recompile triggers POST /api/v1/fleet/capsules
    calls.clear()
    out_re = NonTTYBuffer()
    code_re = run_cli(["capsule", "task_202", "--recompile", "--json"], cwd=tmp_path, env=env, stdout_stream=out_re, transport=transport)
    assert code_re == EXIT_OK
    data_re = json.loads(out_re.getvalue())
    assert data_re["recompiled"] is True
    assert data_re["version"] == 3
    assert data_re["taskKind"] == "ops"
    assert calls[0][0] == "POST" and calls[0][2]["taskId"] == "task_202"


def test_tasks_start_surfaces_capsule_v2_and_respects_no_capsule(tmp_path: Path) -> None:
    env, _ = _setup_repo(tmp_path)
    capsule_fetches: list[str] = []

    def transport(req: Any, _timeout: float) -> tuple[int, bytes]:
        if "/api/v1/tasks" in req.full_url and req.get_method() == "GET":
            return 200, json.dumps(
                {"ok": True, "tasks": [{"id": "task_310", "title": "Wire Capsule UI", "status": "TODO"}]}
            ).encode("utf-8")
        if "/api/v1/tasks" in req.full_url and req.get_method() == "PATCH":
            return 200, json.dumps({"ok": True, "task": {"id": "task_310", "status": "IN_PROGRESS"}}).encode("utf-8")
        if "/api/v1/fleet/capsules" in req.full_url and req.get_method() == "GET":
            capsule_fetches.append(req.full_url)
            return 200, json.dumps(
                {
                    "ok": True,
                    "capsule": {
                        "id": "cap_310",
                        "taskId": "task_310",
                        "version": 2,
                        "goalSummary": "Display Capsule v2 checklist on task start.",
                        "verificationCommand": "npx vitest run",
                        "frozenGlobs": ["prisma/migrations/**"],
                        "compiledMarkdown": "# Capsule v2\n## Definition of Done\n- Render DoD checklist",
                    },
                }
            ).encode("utf-8")
        return 200, json.dumps({"ok": True}).encode("utf-8")

    out_start = NonTTYBuffer()
    code = run_cli(["tasks", "start", "task_310", "--no-checkout"], cwd=tmp_path, env=env, stdout_stream=out_start, transport=transport)
    assert code == EXIT_OK
    data = json.loads(out_start.getvalue())
    assert len(capsule_fetches) == 1
    assert data["capsule"]["id"] == "cap_310"
    assert data["capsuleSummary"]["version"] == 2
    assert data["capsuleSummary"]["canonicalUrl"] == "https://bridge.xray.tech/tasks/task_310"

    capsule_fetches.clear()
    out_skip = NonTTYBuffer()
    code_skip = run_cli(
        ["tasks", "start", "task_310", "--no-checkout", "--no-capsule"],
        cwd=tmp_path,
        env=env,
        stdout_stream=out_skip,
        transport=transport,
    )
    assert code_skip == EXIT_OK
    assert len(capsule_fetches) == 0
    assert "capsule" not in json.loads(out_skip.getvalue())


def test_mcp_bridge_job_capsule_recompile_and_search(tmp_path: Path) -> None:
    env, _ = _setup_repo(tmp_path)
    cfg = resolve_config(cwd=tmp_path, env=env)
    methods: list[str] = []

    def transport(req: Any, _timeout: float) -> tuple[int, bytes]:
        methods.append(f"{req.get_method()} {req.full_url}")
        if "/api/v1/fleet/capsules" in req.full_url and req.get_method() == "POST":
            body = json.loads(req.data.decode("utf-8"))
            return 201, json.dumps(
                {"ok": True, "capsule": {"id": "cap_mcp", "taskId": body["taskId"], "version": 2}}
            ).encode("utf-8")
        return 200, json.dumps(
            {"ok": True, "capsule": {"id": "cap_mcp", "taskId": "task_400", "version": 2}}
        ).encode("utf-8")

    client = BridgeClient(cfg, agent_id="claude-code", transport=transport, env=env)

    # Default GET via bridge_job capsule
    res_get = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "bridge_job", "arguments": {"action": "capsule", "task_id": "task_400"}}},
        config=cfg,
        client=client,
    )
    assert res_get is not None and res_get["result"]["isError"] is False
    assert methods[0].startswith("GET ")

    # recompile=True triggers POST
    methods.clear()
    res_post = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "bridge_job", "arguments": {"action": "capsule", "task_id": "task_400", "recompile": True}}},
        config=cfg,
        client=client,
    )
    assert res_post is not None and res_post["result"]["isError"] is False
    assert methods[0].startswith("POST ")
    serialized = json.dumps(MCP_TOOLS, separators=(",", ":"))
    assert len(serialized) // 4 < 1300

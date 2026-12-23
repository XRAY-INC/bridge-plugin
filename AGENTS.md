# AGENTS.md — `bridge-plugin`

`bridge-plugin` provides the zero-dependency `bridge` / `brg` CLI, the `bridge-mcp` stdio MCP server, and universal Agent Skills (`skills/*/SKILL.md`) for **[Bridge](https://bridge.xray.tech)** — shared team context layer, terminal decision gate, and seam write-back for Claude Code, Cursor, Codex, Windsurf, and Antigravity.

## Key URLs

- **Free Workspace Signup:** https://bridge.xray.tech/signup *(30-day free trial, no credit card)*
- **Documentation:** https://bridge.xray.tech/docs
- **API Docs:** https://bridge.xray.tech/docs/api
- **OpenAPI Spec:** https://bridge.xray.tech/openapi.json
- **Remote MCP Endpoint:** https://bridge.xray.tech/mcp

## Authentication

Generate an API key (`xrkey_v1.<payload>.<signature>`) in **Settings → API Keys**, then authenticate:

```bash
export BRIDGE_API_KEY="xrkey_v1.<payload>.<signature>"
bridge auth login --api-key "$BRIDGE_API_KEY"
bridge init
bridge seam win "Smoke test seam" --json
```

Verify active auth and workspace binding with `bridge auth whoami --verify` and `bridge status --json`.

### MCP Client Configuration

- **Local stdio:**
  ```bash
  claude mcp add bridge -- bridge-mcp
  ```
- **Remote Streamable HTTP (`https://bridge.xray.tech/mcp`):**
  ```json
  {
    "mcpServers": {
      "bridge": {
        "url": "https://bridge.xray.tech/mcp",
        "headers": {
          "Authorization": "Bearer ${BRIDGE_API_KEY}"
        }
      }
    }
  }
  ```

## Semantic Exit Codes (`0-4`)

When run non-interactively (non-TTY pipe or `--json`), `bridge` / `brg` emits deterministic JSON on `stdout`:

| Code | Constant | Meaning |
| :--- | :--- | :--- |
| `0` | `EXIT_OK` | Success |
| `1` | `EXIT_ERROR` | API, validation, or usage error (`USAGE_ERROR` emits JSON on `stdout`) |
| `2` | `EXIT_CONCURRENCY_BLOCK` | `LEASE_CONFLICT` or `BLOCKED_ON_DECISION` only |
| `3` | `EXIT_AUTH_MISSING` | Missing/invalid API key or unbound folder |
| `4` | `EXIT_OFFLINE_SPOOLED` | Mutation safely queued to `.bridge/spool.jsonl` |

## Local Development & Verification

- **Run tests:** `uv run pytest`
- **Skill mirror invariant:** Every edit under `skills/*/SKILL.md` must be mirrored byte-for-byte into `src/bridge_plugin/assets/skills/*/SKILL.md`:
  ```bash
  diff -rq skills src/bridge_plugin/assets/skills
  ```
- **MCP tool schema invariant:** Every tool property in `src/bridge_plugin/mcp_server.py` must declare an explicit JSON Schema `type`, include boolean MCP `annotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`), and stay under the `1600`-token estimated schema budget.

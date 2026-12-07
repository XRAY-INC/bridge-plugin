---
description: Inspect Bridge repository binding, branch task state, local scope claims, and the offline spool
---

`bridge status` reads local state only; it makes no request to Bridge. It shows:
1. Repository configuration (`.bridge/bridge.json` or `.bridge.json`) and whether a key is configured (verify the key with `bridge auth whoami --verify`).
2. Current Git branch binding (`.bridge/state.json` -> `taskId`, `jobId`).
3. Local file scope claims (`.bridge/claims.json`; teammates' leases are in `bridge claims`).
4. Writes queued in the offline spool (`.bridge/spool.jsonl`).

For open 1-Click Decisions and scratchpad notes from the server, read MCP resource `bridge://context` or run `brg decide list` and `brg scratchpad read`.

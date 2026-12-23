---
name: bridge-api
description: Guide for scripts, CI pipelines, and integrations calling https://bridge.xray.tech/api/v1/* directly with xrkey_v1 API tokens.
---

# Bridge HTTP API Skill (`https://bridge.xray.tech/api/v1/*`)

Use this skill when writing scripts, webhooks, CI/CD steps, or custom integrations that call the **Bridge REST API** directly over HTTPS using `xrkey_v1` API keys.

---

## 1. Authentication & Standard Request Headers

Create a free workspace at **[https://bridge.xray.tech/signup](https://bridge.xray.tech/signup)** *(30-day free trial, no credit card)* and generate an API key in **Settings → API Keys**.

- **API Reference:** [https://bridge.xray.tech/docs/api](https://bridge.xray.tech/docs/api)
- **OpenAPI Spec:** [https://bridge.xray.tech/openapi.json](https://bridge.xray.tech/openapi.json)

Every `xrkey_v1` token (`xrkey_v1.<payload>.<signature>`) is cryptographically bound to an `organizationId` and a set of scopes (`fleet:read`, `fleet:write`, `tasks:sync`, `decide:read`, `decide:write`, `briefs:read`).

Include these headers on requests (`x-organization-id` is optional for org-bound `xrkey_v1` keys; `x-idempotency-key` is recommended for mutations `POST`/`PATCH`/`DELETE` only, not `GET`):

```http
Authorization: Bearer xrkey_v1.<payload>.<signature>
Content-Type: application/json
Accept: application/json
# Optional for org-bound xrkey_v1 keys:
x-organization-id: <org_id>
# Recommended on mutations (POST/PATCH/DELETE) only:
x-idempotency-key: <deterministic-sha256-hex>
```

> **Note:** `x-api-key` is also accepted as an alias for `Authorization: Bearer <token>`.

---

## 2. Core Endpoints Reference

### 2.0 Service Version & Key Verification
- **`GET /api/v1/version`** — Returns API version and CLI compatibility metadata.
- **`GET /api/v1/fleet/api-keys`** — Verifies the active `xrkey_v1.<payload>.<signature>` token and returns workspace key metadata.

```bash
curl -sS "https://bridge.xray.tech/api/v1/version" \
  -H "Authorization: Bearer $BRIDGE_API_KEY"
```

### 2.1 Distilled 7-Day Organizational Context
- **`GET /api/v1/fleet/context?days=7&team=<slug>&repository=<owner/name>`**
  Returns a single JSON payload containing:
  - `alignment`: `{ status: "GREEN" | "YELLOW" | "RED", badge: "🟢 Green" | "🟡 Yellow" | "🔴 Red", reasons: string[] }`
  - `customInstructions`: `{ enabled: boolean, markdown: string, reloadPolicy: "every_session" | "hourly", contentHash: string | null, updatedAt: string | null, updatedBy: string | null }`
  - `tasks`, `activeTasks`, `recentlyVerifiedTasks`: Each task includes `speakerName`, 1-2 sentence verbatim `speakerQuote`, `citations` (`FactSource[]`), `railClassification` (`"SPOKEN_CLAIM_RAIL_2"` with `treatAsDone: false` vs. `"VERIFIED_PROOF_RAIL_3_5"` with `treatAsDone: true`), and `verificationTier`.
  - `decisions`, `pendingDecisions`, `resolvedDecisions`: Each decision includes `winningOption`, weighted `criteria`, `options`, `rankings`, and `doNotViolate` (`true` when `status === "DECIDED"`).
  - `activeLeases`: Unexpired `FleetLease` file locks (`claimedGlobs`, `agentId`, `worktreeBranch`, `expiresAt`).
  - `seams` & `seamsByTag`: Recent 7-day `FleetSeam`s grouped by `win`, `decision`, `friction`, and `handoff`.
  - `orgBrief`, `teamBrief`, `corrections`: Latest `ORG` (`DAILY_BRIEF` / `ACCOMPLISHMENT_DIGEST`) and `TEAM` (`TEAM_ROLLUP`) Morning Briefs plus active 72-hour `Correction`s (`hoursRemaining`, `authorName`, `targetFactStatement`).

```bash
curl -sS "https://bridge.xray.tech/api/v1/fleet/context?days=7&team=platform-eng" \
  -H "Authorization: Bearer $BRIDGE_API_KEY"
```

### 2.2 Scoped Morning Briefs & 72-Hour Corrections
- **`GET /api/v1/briefs?team=<slug>&kind=DAILY_BRIEF`**
  Returns `{ ok: true, orgBrief, teamBrief, briefs, corrections }`.
- **`POST /api/v1/briefs/generate`**
  Body: `{ "kind": "DAILY_BRIEF" | "ACCOMPLISHMENT_DIGEST" | "TEAM_ROLLUP", "format": "TEXT" | "AUDIO", "membershipId": "<optional>" }`.
- **`GET | POST | PATCH /api/v1/briefs/corrections`**
  - `POST`: `{ "targetFactId": "<factId>", "targetBriefId": "<briefId>", "body": "1-sentence correction" }`
  - `PATCH`: `{ "action": "APPROVE" | "REJECT" | "PROMOTE", "correctionId": "<id>" }`

### 2.3 Tasks & Two-Sided Fact Verification
- **`GET /api/v1/tasks`** — List workspace tasks and verification states.
- **`POST /api/v1/tasks`** — Create or stage a task (`title`, `description`, `externalSource`, `externalId`, `verificationTier`, `verificationProof`).
- **`PATCH /api/v1/tasks`** — Update one task by `taskId`. Every other field is optional:
  - Ownership and wording: `assigneeMembershipId`, `title` (≤240), `nextAction` (≤500), `contextNote` (one `{ note }`, ≤5,000 chars) or `contextNotes` (an array).
  - Filing: `projectId`, `project`, `projectName`, `projectSlug`, `repositoryFullName`, `repository`, `teamId`. Use these to move a task between projects or teams.
  - Hierarchy: `parentTaskId`, `externalParentRef` (each ≤80).
  - State: `status` (`BACKLOG` | `TODO` | `IN_PROGRESS` | `BLOCKED_ON_DECISION` | `DONE` | `CANCELED`), `archived`, `verificationTier` (`UNVERIFIED` | `TIER1_READY` | `TIER2_CANDIDATE` | `TIER0_AUTO`), `clearCorruptedEvidence`.
  - Judge fields (written by Bridge's AI judge; don't use them for notes): `decisionRationale`, `aiJudgeReasoning`.
  - `organizationId` when the key can reach more than one workspace.
  - `priority` and `description` can't be changed with PATCH.
- **`POST /api/v1/ingest/facts`** — Ingest bounded (`<=280` char) facts for two-sided task reconciliation:
  ```json
  {
    "facts": [
      {
        "kind": "OUTCOME",
        "statement": "Verified SAML 2.0 staging handler in vitest suite (GH-418)",
        "confidence": 95,
        "ticketRefs": ["GH-418"],
        "repoRefs": ["northstar/web-app"],
        "source": {
          "sourceProvider": "agent_session",
          "sourceObjectId": "commit:8f4a21c"
        }
      }
    ]
  }
  ```

### 2.4 1-Click Decisions (`Decide`)
- **`GET /api/v1/decide?status=OPEN`** — List decisions with weighted criteria, `deliveryMode` (`"BLOCKING"` | `"ADVISORY"`), AI confidence (`aiConfidence`, `aiConfidenceReason`), `caveats`, `additionalInfo`, and computed option rankings.
- **`POST /api/v1/decide/escalate`** — Create, update (`action: "UPDATE"`), or annotate (`action: "ANNOTATE"`) a 1-Click Decision Card (`to` / `recipients` resolves teammate handles/names/emails, mints 72h 1-Click Magic Links, and sends rich Decision Card emails + Slack notifications):
  ```json
  {
    "title": "Cache Invalidation Strategy",
    "contextSummary": "Need sub-50ms reads across regional workers",
    "urgency": "HIGH",
    "mode": "ADVISORY",
    "to": ["alice", "bob"],
    "blockedTaskId": "task_104",
    "confidence": 82,
    "confidenceReason": "Strong fit based on last month's ticket volume.",
    "caveats": ["Assumes weekend cutoff works for enterprise buyers"],
    "additionalInfo": "Legal already cleared standard terms.",
    "options": [
      { "label": "Redis PubSub", "summary": "Low latency push", "isRecommended": true, "confidence": 84, "caveats": ["Adds managed Redis cost"] },
      { "label": "Postgres LISTEN/NOTIFY", "summary": "Zero extra infra" }
    ],
    "criteria": [
      { "name": "Latency", "weight": 9 },
      { "name": "Operational Simplicity", "weight": 8 }
    ]
  }
  ```
  - **Append caveats & AI metadata later:** `POST /api/v1/decide/escalate` with `{ "action": "ANNOTATE", "decisionId": "<id>", "confidence": 75, "confidenceReason": "...", "caveats": ["New risk"], "appendCaveats": true, "additionalInfo": "Extra context", "appendAdditionalInfo": true }`.
- **`PATCH /api/v1/decide/<id>`** — Partially update AI `confidence`, `confidenceReason`, `caveats` (`appendCaveats: true`), `additionalInfo` (`appendAdditionalInfo: true`), or `optionAnnotations` on an existing decision without resending all options.
- **`POST /api/v1/decide/guest-vote`** — Zero-login 1-Click Magic Link vote endpoint (`token`, `optionId` or `customOption: { label, summary }`, `score`, `rationale`). Auto-resolves the Decision (`status: "DECIDED"`) and unblocks waiting tasks when an `APPROVER` stakeholder votes.
- **`POST /api/v1/decide/<id>/score`** — Score options against criteria. Body: `{ "score": { "optionId", "criterionId", "score": 1-10, "rationale" } }`, `{ "scores": [ ... ] }`, or `{ "criteriaWeights": [ { "criterionId", "weight": 1-10 } ] }`. It does not resolve a decision.
- **Resolve a decision:** `POST /api/v1/decide/escalate` with `{ "action": "ENDORSE", "decisionId": "<id>", "chosenOptionId": "<optionId>", "rationale": "..." }` (or `customOption: { label, summary }` instead of `chosenOptionId`).

### 2.5 Interstitial Seams, Projects, Scope Leases & Scratchpad
- **`GET | POST | PATCH | DELETE /api/v1/fleet/seam`**
  - `POST`: `{ "tag": "WIN" | "DECISION" | "FRICTION" | "HANDOFF", "summary": "...", "repository": "owner/name", "project": "Optional Project", "createdAt": "2026-10-15", "historical": true, "gitBranch": "main", "commitSha": "...", "taskId": "..." }` (15-minute sliding deduplication window for live seams).
  - `PATCH`: `{ "id": "<seamId>", "summary": "<optional>", "project": "<projectNameOrSlug>", "bindRepositoryToProject": true, "createdAt": "2026-10-15", "historical": true }`.

```bash
curl -sS -X POST "https://bridge.xray.tech/api/v1/fleet/seam" \
  -H "Authorization: Bearer $BRIDGE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"tag":"WIN","summary":"Verified OAuth 2.1 PKCE flow","repository":"owner/name"}'
```
- **`GET | POST | PATCH /api/v1/projects`**
  - `GET`: List workspace projects with `repositoryFullName`, `clientName`, `description`, `seamCount`, and `taskCount`.
  - `POST` (upsert) / `PATCH`: `{ "name": "Project Name", "repositoryFullName": "owner/repo-or-slug", "clientName": "Acme Corp", "description": "..." }`.
- **`GET | POST | DELETE /api/v1/fleet/leases`**
  - `POST` (`action: "claim"`): `{ "repository": "owner/name", "worktreeBranch": "feat/x", "claimedGlobs": ["src/auth/*"], "agentId": "claude-code", "ttlMinutes": 30 }`. Returns `409 LEASE_CONFLICT` if another agent holds an overlapping glob.
  - `POST` (`action: "release"`) or `DELETE`: `{ "repository": "owner/name", "agentId": "claude-code", "all": true }`.
- **`GET | POST /api/v1/fleet/scratchpad`** — Read or upsert shared working-memory notes (`repository`, `topic`, `bodyMarkdown`).

### 2.6 Organization Custom Instructions
- **`GET /api/v1/settings/custom-instructions`** — Read the organization's shared agent custom instructions (`enabled`, `markdown`, `reloadPolicy`, `contentHash`, `updatedAt`, `updatedBy`, `canEdit`). Requires `fleet:read` (or active workspace session).
- **`PUT /api/v1/settings/custom-instructions`** — Create or update shared custom instructions (up to `16,000` characters). Requires `OWNER`/`ADMIN` session role or an API key with `fleet:write` scope:
  ```json
  {
    "markdown": "## Engineering Standards\n- Require zero-downtime migrations and Vitest coverage on every API route.",
    "enabled": true,
    "reloadPolicy": "every_session"
  }
  ```
- **`DELETE /api/v1/settings/custom-instructions`** — Clear organization custom instructions.

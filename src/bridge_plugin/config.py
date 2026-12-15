"""Configuration, credentials, branch-to-task state (.bridge/state.json), and local claims."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .runtime import (
    DEFAULT_API_URL,
    _run_git,
    detect_git_branch,
    detect_git_repo_slug,
    detect_git_root,
)

CANONICAL_PROJECT_CONFIG_RELPATH = ".bridge/bridge.json"

PROJECT_CONFIG_FILENAMES = (
    ".bridge/bridge.json",
    ".bridge/config.json",
    ".bridge.json",
    ".workspace-project.json",
)

SUPPORTED_API_KEY_ENVS = (
    "BRIDGE_API_KEY",
    "WORKSPACE_API_KEY",
)

def normalize_team_roster(raw_roster: Any) -> dict[str, dict[str, str]]:
    """Normalize a workspace or server teamRoster (list or dict) into {alias_lower: {alias, name, email}}."""
    roster_map: dict[str, dict[str, str]] = {}
    if isinstance(raw_roster, dict):
        for key, val in raw_roster.items():
            alias_key = str(key).strip().lower()
            if not alias_key:
                continue
            if isinstance(val, str):
                email = val.strip() if "@" in val else ""
                name = val.strip() if "@" not in val else alias_key.replace(".", " ").replace("-", " ").title()
                roster_map[alias_key] = {"alias": alias_key, "name": name, "email": email}
            elif isinstance(val, dict):
                email = str(val.get("email") or "").strip()
                alias = str(val.get("alias") or val.get("handle") or alias_key).strip().lower()
                name = str(val.get("name") or alias.replace(".", " ").replace("-", " ").title()).strip()
                entry = {"alias": alias, "name": name, "email": email}
                membership_id = str(val.get("membershipId") or "").strip()
                if membership_id:
                    entry["membershipId"] = membership_id
                roster_map[alias_key] = entry
                roster_map[alias] = entry
                if email and "@" in email:
                    local_part = email.split("@", 1)[0].strip().lower()
                    if local_part:
                        roster_map.setdefault(local_part, entry)
    elif isinstance(raw_roster, list):
        for item in raw_roster:
            if not isinstance(item, dict):
                continue
            email = str(item.get("email") or "").strip()
            local_part = email.split("@", 1)[0].strip().lower() if "@" in email else ""
            alias = str(item.get("alias") or item.get("handle") or local_part or "").strip().lower()
            if not alias:
                continue
            name = str(item.get("name") or alias.replace(".", " ").replace("-", " ").title()).strip()
            entry = {"alias": alias, "name": name, "email": email}
            membership_id = str(item.get("membershipId") or "").strip()
            if membership_id:
                entry["membershipId"] = membership_id
            roster_map[alias] = entry
            if local_part:
                roster_map.setdefault(local_part, entry)
    return roster_map


def load_cached_roster(workspace_root: Path) -> dict[str, dict[str, str]]:
    """Load cached organization teamRoster from .bridge/roster.json if present."""
    path = workspace_root / ".bridge" / "roster.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "roster" in data:
            return normalize_team_roster(data["roster"])
        return normalize_team_roster(data)
    except Exception:
        return {}


def save_cached_roster(workspace_root: Path, raw_roster: Any) -> Path:
    """Persist organization teamRoster into .bridge/roster.json for fast offline alias lookup."""
    bridge_dir = workspace_root / ".bridge"
    bridge_dir.mkdir(parents=True, exist_ok=True)
    path = bridge_dir / "roster.json"
    normalized = normalize_team_roster(raw_roster)
    payload = {
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "roster": list(normalized.values()),
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


# Words people type after `brg user` / `brg whoami` as if they were subcommands. Before PR #5,
# `brg user list` saved "list" as the teammate identity, and every later seam, claim and decision
# was sent as a teammate called "List". They are never an identity unless the roster has that alias.
USER_ROSTER_WORDS = frozenset({"list", "ls", "roster", "team", "all"})
USER_CLEAR_WORDS = frozenset({"clear", "reset", "unset", "none", "logout"})
USER_SHOW_WORDS = frozenset({"show", "me", "current", "status"})
RESERVED_USER_WORDS = USER_ROSTER_WORDS | USER_CLEAR_WORDS | USER_SHOW_WORDS

_warned_reserved_identity = False


def is_reserved_user_word(value: str | None, roster: Mapping[str, Any] | None = None) -> bool:
    """True for a subcommand-like word that is not also a real roster alias."""
    word = (value or "").strip().lower()
    return bool(word) and word in RESERVED_USER_WORDS and word not in (roster or {})


def reserved_identity_is_kept(
    value: str | None,
    email: str | None,
    roster: Mapping[str, Any] | None = None,
) -> bool:
    """May `value` be used (or saved) as a teammate identity?

    The one rule for both `brg user <word>` (save time) and every later command (resolve time):
    - not a command word, or a roster alias of that name: yes
    - a command word with an email whose mailbox is a different word (`brg user none
      --email bob@acme.com`): yes, the email says who is meant
    - a command word with no email, with only a display name, or with an email whose mailbox is
      the word itself: no. Before PR #5, `brg user list` in a workspace with an `emailDomain`
      saved `list` *and* the derived `list@acme.com`; that pair must not survive either.
    """
    if not is_reserved_user_word(value, roster):
        return True
    word = (value or "").strip().lower()
    mailbox = (email or "").strip().lower().split("@", 1)[0]
    return bool(mailbox) and mailbox != word


def _warn_reserved_identity(word: str, source: str) -> None:
    global _warned_reserved_identity
    if _warned_reserved_identity:
        return
    _warned_reserved_identity = True
    sys.stderr.write(
        f"bridge: ignoring teammate identity '{word}' from {source}: it is a command word, not a "
        "teammate. Run 'brg user --clear', then 'brg user <alias-or-email>'.\n"
    )


def resolve_user_identity(
    raw_identifier: str | None,
    *,
    explicit_email: str | None = None,
    explicit_name: str | None = None,
    roster: Mapping[str, dict[str, str]] | None = None,
    email_domain: str | None = None,
) -> dict[str, str | None]:
    """Resolve a teammate alias or email into {alias, name, email} using workspace/org roster or emailDomain."""
    ident = (raw_identifier or "").strip()
    email = (explicit_email or "").strip() or None
    name = (explicit_name or "").strip() or None
    alias: str | None = None
    roster_lookup = roster or {}
    domain = (email_domain or "").strip().lstrip("@") or None

    if ident:
        lower = ident.lower()
        if lower in roster_lookup:
            entry = roster_lookup[lower]
            alias = entry.get("alias") or lower
            email = email or entry.get("email") or (f"{alias}@{domain}" if domain else None)
            name = name or entry.get("name")
        elif "@" in ident:
            email = email or ident
            local_part = ident.split("@", 1)[0].strip().lower()
            if local_part in roster_lookup:
                entry = roster_lookup[local_part]
                alias = entry.get("alias") or local_part
                name = name or entry.get("name")
            else:
                alias = local_part
                name = name or local_part.replace(".", " ").replace("-", " ").title()
        else:
            alias = lower
            if not email and domain:
                email = f"{lower}@{domain}"
            name = name or ident.replace(".", " ").replace("-", " ").title()
    elif email:
        local_part = email.split("@", 1)[0].strip().lower()
        if local_part in roster_lookup:
            entry = roster_lookup[local_part]
            alias = entry.get("alias") or local_part
            name = name or entry.get("name")
        else:
            alias = local_part
            name = name or local_part.replace(".", " ").replace("-", " ").title()

    return {
        "alias": alias,
        "name": name,
        "email": email,
    }


def decode_api_key_claims(api_key: str | None) -> dict[str, Any]:
    """Reads the workspace a key was issued for. Only the server can say whether the key is valid."""
    parts = (api_key or "").strip().split(".")
    if len(parts) < 2 or parts[0] != "xrkey_v1":
        return {}
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, TypeError):
        return {}
    return claims if isinstance(claims, dict) else {}


VALID_POST_GUARD_MODES: tuple[str, ...] = ("warn", "quarantine", "audit-only")


@dataclass
class PostGuardConfig:
    """Configuration for PostToolUse / PreInvocation inbound prompt-injection guard."""

    enabled: bool = True
    mode: str = "warn"
    seam_on_critical: bool = False
    escalate_on_afk_critical: bool = True
    max_scan_bytes: int = 262_144
    allow_paths: list[str] = field(default_factory=list)
    allow_patterns: list[str] = field(default_factory=list)
    policy_source: str = "default"


@dataclass
class BridgeConfig:
    """Resolved Bridge configuration for the active workspace and user."""

    organization_id: str | None = None
    api_url: str = DEFAULT_API_URL
    repository: str | None = None
    project_name: str | None = None
    client_name: str | None = None
    api_key: str | None = None
    user_email: str | None = None
    user_name: str | None = None
    user_alias: str | None = None
    user_source: str = "none"
    email_domain: str | None = None
    team_roster: dict[str, dict[str, str]] = field(default_factory=dict)
    agency_organization_id: str | None = None
    agency_api_key: str | None = None
    is_internal_target: bool = False
    work_bound: bool = False
    disabled: bool = False
    disabled_source: str | None = None
    snapshots_enabled: bool = True
    snapshots_disabled_source: str | None = None
    post_guard: PostGuardConfig = field(default_factory=PostGuardConfig)
    config_is_opt_out_only: bool = False
    config_path: Path | None = None
    credentials_path: Path = field(default_factory=lambda: Path.home() / ".config" / "bridge" / "credentials.json")
    workspace_root: Path = field(default_factory=Path.cwd)
    auth_source: str = "none"
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)

    def for_agency(self) -> BridgeConfig:
        """Return a BridgeConfig scoped to the upstream Agency / Home workspace."""
        target_org = self.agency_organization_id or self.organization_id
        target_key = self.agency_api_key or self.api_key
        return BridgeConfig(
            organization_id=target_org,
            api_url=self.api_url,
            repository=self.repository,
            project_name=self.project_name,
            client_name=self.client_name,
            api_key=target_key,
            user_email=self.user_email,
            user_name=self.user_name,
            user_alias=self.user_alias,
            user_source=self.user_source,
            email_domain=self.email_domain,
            team_roster=dict(self.team_roster),
            agency_organization_id=self.agency_organization_id,
            agency_api_key=self.agency_api_key,
            is_internal_target=True,
            work_bound=self.work_bound,
            disabled=self.disabled,
            disabled_source=self.disabled_source,
            snapshots_enabled=self.snapshots_enabled,
            snapshots_disabled_source=self.snapshots_disabled_source,
            post_guard=self.post_guard,
            config_is_opt_out_only=self.config_is_opt_out_only,
            config_path=self.config_path,
            credentials_path=self.credentials_path,
            workspace_root=self.workspace_root,
            auth_source=self.auth_source,
            env=self.env,
        )

    @property
    def is_work_context(self) -> bool:
        """Return True ONLY when this directory is explicitly bound to a Bridge workspace.

        Global ~/.config/bridge/credentials.json or global API keys NEVER turn an unbound
        personal/local folder into a WORK context.
        """
        if self.disabled:
            return False
        if self.work_bound:
            return True
        if self.config_path is not None and self.config_path.is_file() and not self.config_is_opt_out_only:
            return True
        if self.project_name or self.client_name:
            return True
        for key in ("BRIDGE_ORG_ID", "WORKSPACE_ORG_ID", "BRIDGE_PROJECT", "BRIDGE_CLIENT"):
            if self.env.get(key, "").strip():
                return True
        return False

    @property
    def is_authenticated(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    @property
    def is_bound(self) -> bool:
        return bool(self.organization_id and self.organization_id.strip())

    @property
    def key_hint(self) -> str | None:
        if not self.api_key:
            return None
        k = self.api_key.strip()
        if len(k) <= 16:
            return f"{k[:4]}..."
        return f"{k[:14]}...{k[-4:]}"

    @property
    def key_label(self) -> str | None:
        label = decode_api_key_claims(self.api_key).get("label")
        if isinstance(label, str) and label.strip():
            return label.strip()
        return None

    @property
    def bridge_dir(self) -> Path:
        return self.workspace_root / ".bridge"

    @property
    def state_path(self) -> Path:
        return self.bridge_dir / "state.json"

    @property
    def spool_path(self) -> Path:
        return self.bridge_dir / "spool.jsonl"

    @property
    def claims_path(self) -> Path:
        return self.bridge_dir / "claims.json"

    @property
    def session_user_path(self) -> Path:
        return self.bridge_dir / "session_user.json"

    @property
    def frozen_path(self) -> Path:
        return self.bridge_dir / "frozen.json"

    @property
    def org_post_guard_path(self) -> Path:
        return self.bridge_dir / "org_post_guard.json"

    @property
    def git_dir(self) -> Path | None:
        return resolve_git_dirs(self.workspace_root)[0]

    @property
    def git_common_dir(self) -> Path | None:
        return resolve_git_dirs(self.workspace_root)[1]

    @property
    def cache_dir(self) -> Path:
        return get_cache_dir(env=self.env)

    @property
    def snapshots_dir(self) -> Path:
        gd = self.git_dir
        if gd is not None:
            return gd / "bridge"
        ws_hash = hashlib.sha256(str(self.workspace_root.resolve()).encode("utf-8")).hexdigest()[:16]
        return self.cache_dir / "snapshots" / ws_hash

    @property
    def snapshots_path(self) -> Path:
        return self.snapshots_dir / "snapshots.json"

    @property
    def legacy_snapshots_path(self) -> Path:
        return self.bridge_dir / "snapshots.json"

    @property
    def legacy_snapshots_dir(self) -> Path:
        return self.bridge_dir / "snapshots"

    @property
    def org_instructions_json_path(self) -> Path:
        return self.bridge_dir / "org_instructions.json"

    @property
    def org_instructions_md_path(self) -> Path:
        return self.bridge_dir / "org_instructions.md"

    @property
    def guard_audit_path(self) -> Path:
        return self.bridge_dir / "guard-audit.jsonl"

    @property
    def post_guard_state_path(self) -> Path:
        return self.bridge_dir / "post_guard_state.json"


def resolve_git_dirs(workspace_root: Path) -> tuple[Path | None, Path | None]:
    """Return (git_dir, git_common_dir) for workspace_root, or (None, None) outside Git repos."""
    if not workspace_root.exists():
        return (None, None)

    dot_git = workspace_root / ".git"
    if dot_git.is_dir():
        gd = dot_git.resolve()
        return (gd, gd)
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if text.lower().startswith("gitdir:"):
                raw_gd = text.split(":", 1)[1].strip()
                gd_path = Path(raw_gd)
                gd = (gd_path if gd_path.is_absolute() else (workspace_root / gd_path)).resolve()
                if gd.is_dir():
                    common_file = gd / "commondir"
                    common_dir = gd
                    if common_file.is_file():
                        rel_common = common_file.read_text(encoding="utf-8", errors="replace").strip()
                        if rel_common:
                            cm_path = Path(rel_common)
                            candidate = (cm_path if cm_path.is_absolute() else (gd / cm_path)).resolve()
                            if candidate.is_dir():
                                common_dir = candidate
                    return (gd, common_dir)
        except Exception:
            pass

    raw_gd = _run_git(["rev-parse", "--git-dir"], cwd=workspace_root)
    if not raw_gd:
        return (None, None)
    gd_path = Path(raw_gd)
    gd = (gd_path if gd_path.is_absolute() else (workspace_root / gd_path)).resolve()
    if not gd.is_dir():
        return (None, None)

    raw_common = _run_git(["rev-parse", "--git-common-dir"], cwd=workspace_root)
    common_dir = gd
    if raw_common:
        cm_path = Path(raw_common)
        candidate = (cm_path if cm_path.is_absolute() else (workspace_root / cm_path)).resolve()
        if candidate.is_dir():
            common_dir = candidate
    return (gd, common_dir)


def get_cache_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return Bridge's local cache directory (~/.cache/bridge or test/XDG override)."""
    environ = env if env is not None else os.environ
    override = environ.get("BRIDGE_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    cred_override = environ.get("BRIDGE_CREDENTIALS_PATH", "").strip()
    if cred_override:
        return Path(cred_override).resolve().parent / ".bridge-cache"
    xdg = environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".cache")
    return base / "bridge"


def get_credentials_path(env: Mapping[str, str] | None = None) -> Path:
    """Return path to ~/.config/bridge/credentials.json (or BRIDGE_CREDENTIALS_PATH override)."""
    environ = env if env is not None else os.environ
    override = environ.get("BRIDGE_CREDENTIALS_PATH", "").strip()
    if override:
        return Path(override)
    xdg = environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return base / "bridge" / "credentials.json"


def compute_api_key_fingerprint(api_key: str | None) -> str:
    """Return a short non-reversible SHA-256 fingerprint for matching local auth health to a key."""
    cleaned = str(api_key or "").strip()
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def get_auth_health_path(env: Mapping[str, str] | None = None) -> Path:
    """Return path to auth_health.json stored alongside credentials.json."""
    return get_credentials_path(env=env).parent / "auth_health.json"


def load_auth_health(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Load persisted CLI API key auth health from auth_health.json."""
    path = get_auth_health_path(env=env)
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def save_auth_health(
    status: str,
    key_fingerprint: str,
    *,
    status_code: int | None = None,
    error: str | None = None,
    message: str | None = None,
    checked_at_epoch: float | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Persist CLI API key auth health locally so status-bar hooks can nag on disconnects."""
    if not key_fingerprint:
        return None
    path = get_auth_health_path(env=env)
    now_epoch = float(time.time() if checked_at_epoch is None else checked_at_epoch)
    payload: dict[str, Any] = {
        "status": status,
        "keyFingerprint": key_fingerprint,
        "checkedAtEpoch": now_epoch,
        "checkedAt": datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat(),
    }
    if status_code is not None:
        payload["statusCode"] = int(status_code)
    if error:
        payload["error"] = str(error)
    if message:
        payload["message"] = str(message)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        return path
    except Exception:
        return None


def load_user_credentials(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Load credentials from ~/.config/bridge/credentials.json."""
    cred_path = get_credentials_path(env=env)
    if not cred_path.is_file():
        return {}
    try:
        return json.loads(cred_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_user_credentials(
    *,
    api_key: str,
    api_url: str = DEFAULT_API_URL,
    organization_id: str | None = None,
    user_email: str | None = None,
    agency_organization_id: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Save user credentials to ~/.config/bridge/credentials.json with 0600 permissions and multi-workspace keyring."""
    cred_path = get_credentials_path(env=env)
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_user_credentials(env=env)
    workspaces: dict[str, Any] = (
        dict(existing["workspaces"])
        if isinstance(existing.get("workspaces"), dict)
        else {}
    )

    cleaned_key = api_key.strip()
    cleaned_url = (api_url or DEFAULT_API_URL).rstrip("/")
    resolved_org = (
        (organization_id or "").strip()
        or str(decode_api_key_claims(cleaned_key).get("organizationId") or "").strip()
        or None
    )
    now_iso = datetime.now(timezone.utc).isoformat()

    if resolved_org:
        ws_entry: dict[str, Any] = {
            "apiKey": cleaned_key,
            "apiUrl": cleaned_url,
            "organizationId": resolved_org,
            "updatedAt": now_iso,
        }
        if user_email:
            ws_entry["userEmail"] = user_email.strip()
        workspaces[resolved_org] = ws_entry

    payload: dict[str, Any] = {
        **existing,
        "apiKey": cleaned_key,
        "apiUrl": cleaned_url,
        "updatedAt": now_iso,
        "workspaces": workspaces,
    }
    if resolved_org:
        payload["organizationId"] = resolved_org
    if user_email:
        payload["userEmail"] = user_email.strip()
    if agency_organization_id:
        payload["agencyOrganizationId"] = agency_organization_id.strip()

    cred_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(cred_path, 0o600)
    except Exception:
        pass
    return cred_path


def clear_user_credentials(env: Mapping[str, str] | None = None) -> bool:
    """Delete ~/.config/bridge/credentials.json if present."""
    cred_path = get_credentials_path(env=env)
    if cred_path.is_file():
        cred_path.unlink()
        return True
    return False


def save_user_identity_credentials(
    *,
    user_email: str | None = None,
    user_name: str | None = None,
    user_alias: str | None = None,
    clear: bool = False,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Save or clear teammate identity (userEmail, userName, userAlias) in ~/.config/bridge/credentials.json."""
    cred_path = get_credentials_path(env=env)
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_user_credentials(env=env)
    now_iso = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {**existing, "updatedAt": now_iso}
    if clear:
        payload.pop("userEmail", None)
        payload.pop("userName", None)
        payload.pop("userAlias", None)
    else:
        if user_email is not None:
            payload["userEmail"] = user_email.strip()
        if user_name is not None:
            payload["userName"] = user_name.strip()
        if user_alias is not None:
            payload["userAlias"] = user_alias.strip()
    cred_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(cred_path, 0o600)
    except Exception:
        pass
    return cred_path


def _session_user_candidates(workspace_root: Path) -> list[Path]:
    """Where a session identity may live: the repo's git dir first, then .bridge/."""
    paths: list[Path] = []
    git_dir, _ = resolve_git_dirs(workspace_root)
    if git_dir is not None:
        paths.append(git_dir / "bridge" / "session_user.json")
    paths.append(workspace_root / ".bridge" / "session_user.json")
    return paths


def session_user_write_path(workspace_root: Path) -> Path:
    """Where `brg user --session` writes, so a teammate's email is never committed.

    `.bridge/session_user.json` only when git already ignores it (or the folder is not a git
    repo); otherwise the repo's git dir (`.git/bridge/`), which git never commits. Identity calls
    never edit .gitignore.
    """
    bridge_path = workspace_root / ".bridge" / "session_user.json"
    git_dir, _ = resolve_git_dirs(workspace_root)
    if git_dir is None:
        return bridge_path
    ignored = _run_git(["check-ignore", "-q", ".bridge/session_user.json"], cwd=workspace_root)
    if ignored is not None:
        return bridge_path
    return git_dir / "bridge" / "session_user.json"


def load_session_user(workspace_root: Path) -> dict[str, Any]:
    """Load session-scoped teammate identity (git dir, else .bridge/session_user.json)."""
    for path in _session_user_candidates(workspace_root):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def save_session_user(
    workspace_root: Path,
    *,
    user_email: str | None = None,
    user_name: str | None = None,
    user_alias: str | None = None,
    clear: bool = False,
) -> Path:
    """Save or clear session-scoped teammate identity (see session_user_write_path)."""
    if clear:
        removed = workspace_root / ".bridge" / "session_user.json"
        for candidate in _session_user_candidates(workspace_root):
            if candidate.is_file():
                candidate.unlink()
                removed = candidate
        return removed
    path = session_user_write_path(workspace_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "userEmail": (user_email or "").strip() or None,
        "userName": (user_name or "").strip() or None,
        "userAlias": (user_alias or "").strip() or None,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    # A stale .bridge/ copy would be shadowed anyway; remove it so nothing is left to commit.
    for candidate in _session_user_candidates(workspace_root):
        if candidate != path and candidate.is_file():
            try:
                candidate.unlink()
            except OSError:
                pass
    return path


OPT_OUT_ONLY_KEYS = frozenset({"disabled", "enabled", "snapshots", "savepoints", "autoSavepoint", "postGuard"})


def _parse_bool_flag(raw: Any) -> bool | None:
    """Parse boolean or common truthy/falsy string flags, returning None when unset/unrecognized."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return bool(raw)
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in ("1", "true", "yes", "on", "enabled"):
            return True
        if cleaned in ("0", "false", "no", "off", "disabled"):
            return False
    return None


def _normalize_resolved_path(path_value: str | Path) -> str:
    """Return canonical resolved string path for consistent path matching and storage."""
    return str(Path(path_value).expanduser().resolve())


def _match_most_specific_path(targets: Sequence[Path], candidates: Sequence[Any]) -> str | None:
    """Return the longest candidate path matching any target (exact or ancestor), or None."""
    resolved_targets: list[Path] = []
    for t in targets:
        try:
            resolved_targets.append(t.resolve())
        except OSError:
            continue
    if not resolved_targets or not candidates:
        return None

    best_match: str | None = None
    best_len = -1
    for raw in candidates:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            cand = Path(raw.strip()).expanduser().resolve()
        except OSError:
            continue
        cand_str = str(cand)
        for tgt in resolved_targets:
            if tgt == cand or cand in tgt.parents:
                if len(cand_str) > best_len:
                    best_len = len(cand_str)
                    best_match = cand_str
                break
    return best_match


def _find_nobridge_marker(work_dir: Path, workspace_root: Path) -> Path | None:
    """Walk from work_dir up to workspace_root looking for a .nobridge marker file."""
    try:
        cur = work_dir.resolve()
        ws = workspace_root.resolve()
    except OSError:
        return None
    try:
        home_dir = Path.home().resolve()
    except OSError:
        home_dir = None

    for directory in (cur, *cur.parents):
        if directory != cur and home_dir is not None and directory == home_dir:
            break
        marker = directory / ".nobridge"
        if marker.is_file():
            return marker
        if directory == ws:
            break
    return None


def save_disabled_path(
    target_path: Path,
    *,
    disable: bool,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Add or remove target_path in credentials.json disabledPaths without touching the repo."""
    cred_path = get_credentials_path(env=env)
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_user_credentials(env=env)
    resolved_str = _normalize_resolved_path(target_path)

    raw_paths = existing.get("disabledPaths") if isinstance(existing.get("disabledPaths"), list) else []
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_paths:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            norm = _normalize_resolved_path(item)
        except OSError:
            norm = item.strip()
        if norm not in seen:
            seen.add(norm)
            normalized.append(norm)

    if disable:
        if resolved_str not in seen:
            normalized.append(resolved_str)
    else:
        normalized = [p for p in normalized if p != resolved_str]

    payload: dict[str, Any] = {
        **existing,
        "disabledPaths": normalized,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
    }
    cred_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(cred_path, 0o600)
    except Exception:
        pass
    return {
        "ok": True,
        "path": str(cred_path),
        "targetPath": resolved_str,
        "disabled": disable,
        "disabledPaths": normalized,
    }


def save_snapshots_config(
    *,
    global_enabled: bool | None = None,
    target_path: Path | None = None,
    path_enabled: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Persist global or per-path snapshot settings into credentials.json."""
    cred_path = get_credentials_path(env=env)
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_user_credentials(env=env)

    raw_snaps = existing.get("snapshots")
    if isinstance(raw_snaps, bool):
        snaps_cfg: dict[str, Any] = {
            "enabled": raw_snaps,
            "disabledPaths": [],
            "enabledPaths": [],
        }
    elif isinstance(raw_snaps, dict):
        snaps_cfg = {
            "enabled": bool(raw_snaps.get("enabled", True)),
            "disabledPaths": list(raw_snaps.get("disabledPaths") or []) if isinstance(raw_snaps.get("disabledPaths"), list) else [],
            "enabledPaths": list(raw_snaps.get("enabledPaths") or []) if isinstance(raw_snaps.get("enabledPaths"), list) else [],
        }
    else:
        snaps_cfg = {
            "enabled": True,
            "disabledPaths": [],
            "enabledPaths": [],
        }

    def _dedup_paths(items: Sequence[Any]) -> list[str]:
        out: list[str] = []
        seen_set: set[str] = set()
        for entry in items:
            if not isinstance(entry, str) or not entry.strip():
                continue
            try:
                norm = _normalize_resolved_path(entry)
            except OSError:
                norm = entry.strip()
            if norm not in seen_set:
                seen_set.add(norm)
                out.append(norm)
        return out

    disabled_paths = _dedup_paths(snaps_cfg["disabledPaths"])
    enabled_paths = _dedup_paths(snaps_cfg["enabledPaths"])
    eff_enabled = bool(snaps_cfg["enabled"]) if global_enabled is None else bool(global_enabled)

    resolved_target: str | None = None
    if target_path is not None and path_enabled is not None:
        resolved_target = _normalize_resolved_path(target_path)
        if path_enabled is False:
            if resolved_target not in disabled_paths:
                disabled_paths.append(resolved_target)
            enabled_paths = [p for p in enabled_paths if p != resolved_target]
        else:
            disabled_paths = [p for p in disabled_paths if p != resolved_target]
            if not eff_enabled:
                if resolved_target not in enabled_paths:
                    enabled_paths.append(resolved_target)
            else:
                enabled_paths = [p for p in enabled_paths if p != resolved_target]

    new_snaps = {
        "enabled": eff_enabled,
        "disabledPaths": disabled_paths,
        "enabledPaths": enabled_paths,
    }
    payload: dict[str, Any] = {
        **existing,
        "snapshots": new_snaps,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
    }
    cred_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(cred_path, 0o600)
    except Exception:
        pass
    return {
        "ok": True,
        "path": str(cred_path),
        "targetPath": resolved_target,
        "snapshots": new_snaps,
    }


def update_project_config_fields(
    workspace_root: Path,
    updates: Mapping[str, Any],
    *,
    existing_config_path: Path | None = None,
) -> Path:
    """Merge updates into existing project config (if inside workspace_root) or .bridge/bridge.json."""
    target_path = workspace_root / CANONICAL_PROJECT_CONFIG_RELPATH
    if existing_config_path is not None and existing_config_path.is_file():
        try:
            ws_res = workspace_root.resolve()
            cfg_res = existing_config_path.resolve()
            if cfg_res == ws_res or ws_res in cfg_res.parents:
                target_path = existing_config_path
        except OSError:
            pass

    existing_data: dict[str, Any] = {}
    if target_path.is_file():
        try:
            loaded = json.loads(target_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_data = loaded
        except Exception:
            existing_data = {}

    merged = dict(existing_data)
    for k, v in updates.items():
        if v is None:
            merged.pop(k, None)
        else:
            merged[k] = v

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return target_path


def hydrate_worktree_config(config: "BridgeConfig", worktree_path: Path) -> Path | None:
    """Copy the bound project config into a new linked worktree at the same relative path.

    Discovery stops at the worktree's own `.git`, so the copy must sit where
    `find_project_config_file` looks (`.bridge/bridge.json`, not `<wt>/bridge.json`). A config the
    worktree already has (committed) is left alone.
    """
    src = config.config_path
    if src is None or not src.is_file() or not worktree_path.is_dir():
        return None
    try:
        rel = src.resolve().relative_to(config.workspace_root.resolve())
    except ValueError:
        rel = Path(CANONICAL_PROJECT_CONFIG_RELPATH)
    if str(rel) not in PROJECT_CONFIG_FILENAMES:
        rel = Path(CANONICAL_PROJECT_CONFIG_RELPATH)
    dst = worktree_path / rel
    if dst.exists():
        return dst
    dst.parent.mkdir(parents=True, exist_ok=True)
    from .runtime import copy_file_safe

    copy_file_safe(src, dst)
    return dst


def find_project_config_file(start_dir: Path | None = None) -> Path | None:
    """Walk up from start_dir to locate .bridge.json or .workspace-project.json.

    Never treat a stray config file directly inside the user's $HOME directory (or filesystem root)
    as a project binding when working inside a child subdirectory, so unbound personal folders stay LOCAL.
    """
    current = (start_dir or Path.cwd()).resolve()
    try:
        home_dir = Path.home().resolve()
    except Exception:
        home_dir = None

    for directory in (current, *current.parents):
        if directory != current and home_dir is not None and directory == home_dir:
            break
        for filename in PROJECT_CONFIG_FILENAMES:
            candidate = directory / filename
            if candidate.is_file():
                return candidate
        if (directory / ".git").exists():
            break
    return None


def resolve_config(
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    *,
    explicit_org: str | None = None,
    explicit_agency_org: str | None = None,
    explicit_url: str | None = None,
    explicit_repo: str | None = None,
    explicit_api_key: str | None = None,
    explicit_user: str | None = None,
) -> BridgeConfig:
    """Resolve Bridge configuration across CLI flags, env vars, .bridge.json, and user credentials."""
    environ = env if env is not None else os.environ
    work_dir = (cwd or Path.cwd()).resolve()
    git_root = detect_git_root(cwd=work_dir)
    workspace_root = git_root or work_dir

    cfg_file = find_project_config_file(start_dir=work_dir)
    file_data: dict[str, Any] = {}
    if cfg_file and cfg_file.is_file():
        workspace_root = cfg_file.parent.parent if cfg_file.parent.name == ".bridge" else cfg_file.parent
        try:
            loaded_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded_cfg, dict):
                file_data = loaded_cfg
        except Exception:
            file_data = {}

    config_is_opt_out_only = bool(
        cfg_file is not None
        and cfg_file.is_file()
        and file_data
        and set(file_data.keys()).issubset(OPT_OUT_ONLY_KEYS)
    )

    creds = load_user_credentials(env=environ)
    cred_path = get_credentials_path(env=environ)
    workspaces_keyring = creds.get("workspaces") if isinstance(creds.get("workspaces"), dict) else {}

    # Resolve per-project / environment disable state
    disabled: bool | None = None
    disabled_source: str | None = None

    for env_key in ("BRIDGE_DISABLED", "BRIDGE_DISABLE"):
        parsed_env = _parse_bool_flag(environ.get(env_key))
        if parsed_env is not None:
            disabled = parsed_env
            disabled_source = "env" if parsed_env else None
            break

    if disabled is None and file_data:
        if "disabled" in file_data:
            parsed_proj = _parse_bool_flag(file_data.get("disabled"))
            if parsed_proj is not None:
                disabled = parsed_proj
                disabled_source = "project" if parsed_proj else None
        elif "enabled" in file_data:
            parsed_proj = _parse_bool_flag(file_data.get("enabled"))
            if parsed_proj is not None:
                disabled = not parsed_proj
                disabled_source = "project" if disabled else None

    if disabled is None:
        if _find_nobridge_marker(work_dir, workspace_root) is not None:
            disabled = True
            disabled_source = "marker"

    if disabled is None:
        raw_disabled_paths = creds.get("disabledPaths") if isinstance(creds.get("disabledPaths"), list) else []
        if _match_most_specific_path([workspace_root, work_dir], raw_disabled_paths) is not None:
            disabled = True
            disabled_source = "credentials"

    is_disabled = bool(disabled)

    # Resolve snapshot / savepoint enablement
    snapshots_enabled: bool | None = None
    snapshots_disabled_source: str | None = None

    if is_disabled:
        snapshots_enabled = False
        snapshots_disabled_source = "disabled"

    if snapshots_enabled is None:
        for env_key in ("BRIDGE_SNAPSHOTS", "BRIDGE_SAVEPOINTS", "BRIDGE_AUTO_SAVEPOINT"):
            parsed_env = _parse_bool_flag(environ.get(env_key))
            if parsed_env is not None:
                snapshots_enabled = parsed_env
                snapshots_disabled_source = None if parsed_env else "env"
                break

    if snapshots_enabled is None:
        for env_key in ("BRIDGE_NO_SNAPSHOTS", "BRIDGE_NO_SAVEPOINTS"):
            if _parse_bool_flag(environ.get(env_key)) is True:
                snapshots_enabled = False
                snapshots_disabled_source = "env"
                break

    if snapshots_enabled is None and str(environ.get("BRIDGE_MAX_SNAPSHOTS", "") or "").strip() == "0":
        snapshots_enabled = False
        snapshots_disabled_source = "env:BRIDGE_MAX_SNAPSHOTS=0"

    if snapshots_enabled is None and file_data:
        for proj_key in ("snapshots", "savepoints", "autoSavepoint"):
            if proj_key not in file_data:
                continue
            val = file_data.get(proj_key)
            if isinstance(val, dict) and "enabled" in val:
                parsed_snap = _parse_bool_flag(val.get("enabled"))
            else:
                parsed_snap = _parse_bool_flag(val)
            if parsed_snap is not None:
                snapshots_enabled = parsed_snap
                snapshots_disabled_source = None if parsed_snap else "project"
                break

    if snapshots_enabled is None:
        creds_snaps = creds.get("snapshots")
        if isinstance(creds_snaps, bool):
            snapshots_enabled = creds_snaps
            snapshots_disabled_source = None if creds_snaps else "credentials:global"
        elif isinstance(creds_snaps, dict):
            dis_list = creds_snaps.get("disabledPaths") if isinstance(creds_snaps.get("disabledPaths"), list) else []
            ena_list = creds_snaps.get("enabledPaths") if isinstance(creds_snaps.get("enabledPaths"), list) else []
            dis_match = _match_most_specific_path([workspace_root, work_dir], dis_list)
            ena_match = _match_most_specific_path([workspace_root, work_dir], ena_list)
            if dis_match is not None or ena_match is not None:
                dis_len = len(dis_match) if dis_match is not None else -1
                ena_len = len(ena_match) if ena_match is not None else -1
                if dis_len >= ena_len:
                    snapshots_enabled = False
                    snapshots_disabled_source = "credentials:path"
                else:
                    snapshots_enabled = True
                    snapshots_disabled_source = None
            elif "enabled" in creds_snaps:
                parsed_global = _parse_bool_flag(creds_snaps.get("enabled"))
                if parsed_global is not None:
                    snapshots_enabled = parsed_global
                    snapshots_disabled_source = None if parsed_global else "credentials:global"

    if snapshots_enabled is None:
        snapshots_enabled = True
        snapshots_disabled_source = None

    # Determine whether this directory is explicitly bound to a Bridge WORK context.
    # Unbound personal/local directories MUST stay LOCAL even if ~/.config/bridge/credentials.json exists.
    work_bound = bool(
        (cfg_file is not None and cfg_file.is_file() and not config_is_opt_out_only)
        or (explicit_org and str(explicit_org).strip())
        or (explicit_agency_org and str(explicit_agency_org).strip())
        or any(
            environ.get(k, "").strip()
            for k in ("BRIDGE_ORG_ID", "WORKSPACE_ORG_ID", "BRIDGE_PROJECT", "BRIDGE_CLIENT")
        )
    )

    # Resolve PostToolUse inbound guard configuration with strict precedence:
    #   defaults < org policy (.bridge/org_post_guard.json, work_bound only) < repo .bridge.json < env overrides
    pg_enabled = True
    pg_mode = "warn"
    pg_seam_on_critical = False
    pg_escalate_on_afk_critical = True
    pg_max_scan_bytes = 262_144
    pg_allow_paths: list[str] = []
    pg_allow_patterns: list[str] = []
    pg_policy_source = "default"

    def _merge_unique_str_list(base: list[str], additions: Any) -> list[str]:
        if not isinstance(additions, list):
            return base
        seen = set(base)
        merged = list(base)
        for item in additions:
            if isinstance(item, str):
                cleaned = item.strip()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    merged.append(cleaned)
        return merged

    cached_org_pg = load_cached_org_post_guard_policy(workspace_root) if work_bound else None
    if isinstance(cached_org_pg, dict):
        pg_policy_source = "org"
        if "enabled" in cached_org_pg:
            parsed_org_en = _parse_bool_flag(cached_org_pg.get("enabled"))
            if parsed_org_en is not None:
                pg_enabled = parsed_org_en
        raw_org_mode = str(cached_org_pg.get("mode") or "").strip().lower()
        if raw_org_mode in VALID_POST_GUARD_MODES:
            pg_mode = raw_org_mode
        if "seamOnCritical" in cached_org_pg:
            parsed_org_seam = _parse_bool_flag(cached_org_pg.get("seamOnCritical"))
            if parsed_org_seam is not None:
                pg_seam_on_critical = parsed_org_seam
        if "escalateOnAfkCritical" in cached_org_pg:
            parsed_org_esc = _parse_bool_flag(cached_org_pg.get("escalateOnAfkCritical"))
            if parsed_org_esc is not None:
                pg_escalate_on_afk_critical = parsed_org_esc
        raw_org_max = cached_org_pg.get("maxScanBytes")
        if isinstance(raw_org_max, (int, float)) and not isinstance(raw_org_max, bool):
            pg_max_scan_bytes = max(1024, min(4_194_304, int(raw_org_max)))
        pg_allow_paths = _merge_unique_str_list(pg_allow_paths, cached_org_pg.get("allowPaths"))
        pg_allow_patterns = _merge_unique_str_list(pg_allow_patterns, cached_org_pg.get("allowPatterns"))

    raw_pg = file_data.get("postGuard") if file_data else None
    if isinstance(raw_pg, bool):
        pg_enabled = raw_pg
        pg_policy_source = "project"
    elif isinstance(raw_pg, dict):
        pg_policy_source = "project"
        if "enabled" in raw_pg:
            parsed_pg = _parse_bool_flag(raw_pg.get("enabled"))
            if parsed_pg is not None:
                pg_enabled = parsed_pg
        raw_pg_mode = str(raw_pg.get("mode") or "").strip().lower()
        if raw_pg_mode in VALID_POST_GUARD_MODES:
            pg_mode = raw_pg_mode
        if "seamOnCritical" in raw_pg:
            parsed_seam = _parse_bool_flag(raw_pg.get("seamOnCritical"))
            if parsed_seam is not None:
                pg_seam_on_critical = parsed_seam
        if "escalateOnAfkCritical" in raw_pg:
            parsed_esc = _parse_bool_flag(raw_pg.get("escalateOnAfkCritical"))
            if parsed_esc is not None:
                pg_escalate_on_afk_critical = parsed_esc
        raw_max_bytes = raw_pg.get("maxScanBytes")
        if isinstance(raw_max_bytes, (int, float)) and not isinstance(raw_max_bytes, bool):
            pg_max_scan_bytes = max(1024, min(4_194_304, int(raw_max_bytes)))
        pg_allow_paths = _merge_unique_str_list(pg_allow_paths, raw_pg.get("allowPaths"))
        pg_allow_patterns = _merge_unique_str_list(pg_allow_patterns, raw_pg.get("allowPatterns"))

    env_pg = _parse_bool_flag(environ.get("BRIDGE_POST_GUARD"))
    if env_pg is not None:
        pg_enabled = env_pg
        pg_policy_source = "env"
    env_pg_mode = str(environ.get("BRIDGE_POST_GUARD_MODE") or "").strip().lower()
    if env_pg_mode in VALID_POST_GUARD_MODES:
        pg_mode = env_pg_mode
        pg_policy_source = "env"
    env_pg_esc = _parse_bool_flag(environ.get("BRIDGE_POST_GUARD_ESCALATE_AFK"))
    if env_pg_esc is not None:
        pg_escalate_on_afk_critical = env_pg_esc
        pg_policy_source = "env"
    if is_disabled:
        pg_enabled = False

    post_guard_cfg = PostGuardConfig(
        enabled=pg_enabled,
        mode=pg_mode,
        seam_on_critical=pg_seam_on_critical,
        escalate_on_afk_critical=pg_escalate_on_afk_critical,
        max_scan_bytes=pg_max_scan_bytes,
        allow_paths=pg_allow_paths,
        allow_patterns=pg_allow_patterns,
        policy_source=pg_policy_source,
    )

    # 1. Resolve Organization ID & Agency Organization ID (only inherit credentials org when work_bound)
    org_id = (
        explicit_org
        or environ.get("BRIDGE_ORG_ID")
        or environ.get("WORKSPACE_ORG_ID")
        or file_data.get("organizationId")
        or file_data.get("orgId")
        or (creds.get("organizationId") if work_bound else None)
        or None
    )
    if isinstance(org_id, str):
        org_id = org_id.strip() or None

    agency_org_id = (
        explicit_agency_org
        or environ.get("BRIDGE_AGENCY_ORG_ID")
        or file_data.get("agencyOrganizationId")
        or file_data.get("upstreamOrganizationId")
        or (creds.get("agencyOrganizationId") if work_bound else None)
        or None
    )
    if isinstance(agency_org_id, str):
        agency_org_id = agency_org_id.strip() or None
    if agency_org_id and agency_org_id == org_id:
        agency_org_id = None

    # 2. Resolve API Key & Auth Source (checking workspace keyring for matching org_id)
    api_key: str | None = None
    auth_source = "none"

    if explicit_api_key and explicit_api_key.strip():
        api_key = explicit_api_key.strip()
        auth_source = "flag"
    else:
        for env_name in SUPPORTED_API_KEY_ENVS:
            val = environ.get(env_name, "").strip()
            if val:
                api_key = val
                auth_source = f"env:{env_name}"
                break
        if not api_key and isinstance(file_data.get("apiKey"), str) and file_data["apiKey"].strip():
            api_key = file_data["apiKey"].strip()
            cfg_label = (
                f".bridge/{cfg_file.name}"
                if cfg_file and cfg_file.parent.name == ".bridge"
                else (cfg_file.name if cfg_file else CANONICAL_PROJECT_CONFIG_RELPATH)
            )
            auth_source = f"file:{cfg_label}"
        if (
            not api_key
            and org_id
            and isinstance(workspaces_keyring.get(org_id), dict)
            and isinstance(workspaces_keyring[org_id].get("apiKey"), str)
            and workspaces_keyring[org_id]["apiKey"].strip()
        ):
            api_key = workspaces_keyring[org_id]["apiKey"].strip()
            auth_source = f"credentials:{org_id}"
        if not api_key and isinstance(creds.get("apiKey"), str) and creds["apiKey"].strip():
            api_key = creds["apiKey"].strip()
            auth_source = "credentials"

    # 3. Resolve Agency API Key (for dual-homed Client + Agency workspaces)
    agency_api_key: str | None = (
        environ.get("BRIDGE_AGENCY_API_KEY", "").strip()
        or (file_data.get("agencyApiKey", "").strip() if isinstance(file_data.get("agencyApiKey"), str) else "")
        or None
    )
    if (
        not agency_api_key
        and agency_org_id
        and isinstance(workspaces_keyring.get(agency_org_id), dict)
        and isinstance(workspaces_keyring[agency_org_id].get("apiKey"), str)
    ):
        agency_api_key = workspaces_keyring[agency_org_id]["apiKey"].strip() or None
    if not agency_api_key:
        agency_api_key = api_key

    # 4. Resolve API URL
    api_url = (
        explicit_url
        or environ.get("BRIDGE_API_URL")
        or environ.get("BRIDGE_URL")
        or environ.get("WORKSPACE_API_URL")
        or file_data.get("apiUrl")
        or creds.get("apiUrl")
        or DEFAULT_API_URL
    )
    api_url = str(api_url).strip().rstrip("/") or DEFAULT_API_URL

    # 5. Resolve Project / Client Name (for non-Git client folders or bound projects) & Repository Slug
    project_name = (
        environ.get("BRIDGE_PROJECT")
        or file_data.get("projectName")
        or file_data.get("project")
        or None
    )
    if isinstance(project_name, str):
        project_name = project_name.strip() or None

    client_name = (
        environ.get("BRIDGE_CLIENT")
        or file_data.get("clientName")
        or file_data.get("client")
        or None
    )
    if isinstance(client_name, str):
        client_name = client_name.strip() or None

    repo = (
        explicit_repo
        or environ.get("BRIDGE_REPO")
        or file_data.get("repository")
        or file_data.get("repo")
        or project_name
        or detect_git_repo_slug(cwd=workspace_root, env=environ)
    )

    # 6. Resolve Workspace Roster & Email Domain (cached server roster -> credentials -> .bridge.json)
    combined_roster: dict[str, dict[str, str]] = {}
    combined_roster.update(load_cached_roster(workspace_root))
    if creds.get("teamRoster") or creds.get("roster"):
        combined_roster.update(normalize_team_roster(creds.get("teamRoster") or creds.get("roster")))
    if file_data.get("teamRoster") or file_data.get("roster"):
        combined_roster.update(normalize_team_roster(file_data.get("teamRoster") or file_data.get("roster")))

    email_domain = (
        environ.get("BRIDGE_EMAIL_DOMAIN")
        or file_data.get("emailDomain")
        or creds.get("emailDomain")
        or None
    )
    if isinstance(email_domain, str):
        email_domain = email_domain.strip().lstrip("@") or None

    # 7. Resolve Teammate Identity (flag -> env -> session -> project config -> global credentials)
    session_user = load_session_user(workspace_root)
    user_source = "none"
    raw_user_ident: str | None = None
    raw_user_email: str | None = None
    raw_user_name: str | None = None

    if explicit_user and explicit_user.strip():
        raw_user_ident = explicit_user.strip()
        user_source = "flag"
    elif environ.get("BRIDGE_USER") or environ.get("BRIDGE_USER_EMAIL"):
        raw_user_ident = (
            environ.get("BRIDGE_USER")
            or environ.get("BRIDGE_USER_EMAIL")
            or ""
        ).strip()
        raw_user_email = (environ.get("BRIDGE_USER_EMAIL") or "").strip() or None
        raw_user_name = (environ.get("BRIDGE_USER_NAME") or "").strip() or None
        user_source = "env"
    elif session_user.get("userEmail") or session_user.get("userAlias"):
        raw_user_ident = str(session_user.get("userAlias") or session_user.get("userEmail") or "").strip()
        raw_user_email = str(session_user.get("userEmail") or "").strip() or None
        raw_user_name = str(session_user.get("userName") or "").strip() or None
        user_source = "session"
    elif file_data.get("userEmail") or file_data.get("userAlias") or file_data.get("user"):
        raw_user_ident = str(
            file_data.get("userAlias") or file_data.get("user") or file_data.get("userEmail") or ""
        ).strip()
        raw_user_email = str(file_data.get("userEmail") or "").strip() or None
        raw_user_name = str(file_data.get("userName") or "").strip() or None
        user_source = "project"
    elif creds.get("userEmail") or creds.get("userAlias"):
        raw_user_ident = str(creds.get("userAlias") or creds.get("userEmail") or "").strip()
        raw_user_email = str(creds.get("userEmail") or "").strip() or None
        raw_user_name = str(creds.get("userName") or "").strip() or None
        user_source = "credentials"

    # A command word saved as an identity (see RESERVED_USER_WORDS) is no identity at all, unless
    # the roster really has a teammate by that alias or an email names someone else
    # (reserved_identity_is_kept, the same rule `brg user` applies when saving).
    if not reserved_identity_is_kept(raw_user_ident, raw_user_email, combined_roster):
        _warn_reserved_identity(str(raw_user_ident).strip().lower(), user_source)
        raw_user_ident = None
        raw_user_email = None
        raw_user_name = None
        user_source = "none"

    resolved_identity = resolve_user_identity(
        raw_user_ident,
        explicit_email=raw_user_email,
        explicit_name=raw_user_name,
        roster=combined_roster,
        email_domain=email_domain,
    )

    return BridgeConfig(
        organization_id=org_id,
        api_url=api_url,
        repository=repo,
        project_name=project_name,
        client_name=client_name,
        api_key=api_key,
        user_email=resolved_identity["email"],
        user_name=resolved_identity["name"],
        user_alias=resolved_identity["alias"],
        user_source=user_source,
        email_domain=email_domain,
        team_roster=combined_roster,
        agency_organization_id=agency_org_id,
        agency_api_key=agency_api_key,
        work_bound=work_bound,
        disabled=is_disabled,
        disabled_source=disabled_source,
        snapshots_enabled=bool(snapshots_enabled),
        snapshots_disabled_source=snapshots_disabled_source,
        post_guard=post_guard_cfg,
        config_is_opt_out_only=config_is_opt_out_only,
        config_path=cfg_file,
        credentials_path=cred_path,
        workspace_root=workspace_root,
        auth_source=auth_source,
        env=environ,
    )


def write_project_config(
    target_dir: Path,
    *,
    organization_id: str,
    repository: str,
    api_url: str = DEFAULT_API_URL,
    agency_organization_id: str | None = None,
    project_name: str | None = None,
    client_name: str | None = None,
    filename: str = CANONICAL_PROJECT_CONFIG_RELPATH,
) -> Path:
    """Write .bridge/bridge.json in the workspace (preserving custom fields and migrating untracked root .bridge.json)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / filename
    path.parent.mkdir(parents=True, exist_ok=True)

    existing_data: dict[str, Any] = {}
    legacy_root_cfg = target_dir / ".bridge.json"
    for candidate in (legacy_root_cfg, path):
        if candidate.is_file():
            try:
                loaded = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing_data.update(loaded)
            except Exception:
                pass

    payload: dict[str, Any] = {
        **existing_data,
        "plugin": "bridge",
        "organizationId": organization_id.strip(),
        "apiUrl": api_url.strip().rstrip("/"),
        "repository": repository.strip(),
        "apiKeyEnv": "BRIDGE_API_KEY",
        "fallbackApiKeyEnv": "WORKSPACE_API_KEY",
        "supportedEnvVars": list(SUPPORTED_API_KEY_ENVS),
    }
    if agency_organization_id and agency_organization_id.strip():
        payload["agencyOrganizationId"] = agency_organization_id.strip()
    if project_name and project_name.strip():
        payload["projectName"] = project_name.strip()
        payload["project"] = project_name.strip()
    if client_name and client_name.strip():
        payload["clientName"] = client_name.strip()
        payload["client"] = client_name.strip()
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    # If migrating to .bridge/bridge.json and an untracked legacy root .bridge.json exists, clean it up automatically
    if path != legacy_root_cfg and legacy_root_cfg.is_file():
        tracked = _run_git(["ls-files", "--error-unmatch", ".bridge.json"], cwd=target_dir)
        if not tracked:
            try:
                legacy_root_cfg.unlink()
            except Exception:
                pass

    return path


# ---------------------------------------------------------------------------
# Branch-to-Task State (.bridge/state.json)
# ---------------------------------------------------------------------------


def load_branch_state_map(config: BridgeConfig) -> dict[str, Any]:
    """Load .bridge/state.json containing branch -> { taskId, jobId, title, ... }."""
    if not config.state_path.is_file():
        return {"branches": {}, "lastSeamId": None}
    try:
        data = json.loads(config.state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"branches": {}, "lastSeamId": None}
        data.setdefault("branches", {})
        return data
    except Exception:
        return {"branches": {}, "lastSeamId": None}


def save_branch_state_map(config: BridgeConfig, state_data: dict[str, Any]) -> Path:
    """Persist .bridge/state.json."""
    config.bridge_dir.mkdir(parents=True, exist_ok=True)
    config.state_path.write_text(json.dumps(state_data, indent=2) + "\n", encoding="utf-8")
    return config.state_path


def bind_branch_state(
    config: BridgeConfig,
    branch: str,
    *,
    task_id: str | None = None,
    job_id: str | None = None,
    title: str | None = None,
    worktree_path: str | None = None,
) -> dict[str, Any]:
    """Bind a Git branch to a taskId and/or jobId inside .bridge/state.json."""
    state = load_branch_state_map(config)
    branches = state.setdefault("branches", {})
    existing = branches.get(branch, {}) if isinstance(branches.get(branch), dict) else {}
    entry = {
        "branch": branch,
        "taskId": task_id if task_id is not None else existing.get("taskId"),
        "jobId": job_id if job_id is not None else existing.get("jobId"),
        "title": title if title is not None else existing.get("title"),
        "worktreePath": worktree_path if worktree_path is not None else existing.get("worktreePath"),
        "boundAt": datetime.now(timezone.utc).isoformat(),
    }
    branches[branch] = entry
    state["activeBranch"] = branch
    save_branch_state_map(config, state)
    return entry


def get_branch_state(config: BridgeConfig, branch: str | None = None) -> dict[str, Any]:
    """Retrieve the bound { taskId, jobId, title } for the specified or current Git branch."""
    resolved_branch = branch or detect_git_branch(cwd=config.workspace_root, env=config.env)
    state = load_branch_state_map(config)
    branches = state.get("branches", {})
    if isinstance(branches, dict) and isinstance(branches.get(resolved_branch), dict):
        return dict(branches[resolved_branch])
    return {"branch": resolved_branch, "taskId": None, "jobId": None, "title": None}


def record_last_seam_id(config: BridgeConfig, seam_id: str) -> None:
    """Store the most recently created seam ID in .bridge/state.json for 'bridge seam edit/retract last'."""
    state = load_branch_state_map(config)
    state["lastSeamId"] = seam_id
    save_branch_state_map(config, state)


def get_last_seam_id(config: BridgeConfig) -> str | None:
    """Return the most recently created seam ID from .bridge/state.json."""
    state = load_branch_state_map(config)
    val = state.get("lastSeamId")
    return str(val) if val else None


# ---------------------------------------------------------------------------
# Local Scope Claims Cache (.bridge/claims.json)
# ---------------------------------------------------------------------------


def load_local_claims(config: BridgeConfig) -> list[dict[str, Any]]:
    """Return non-expired local scope claims from .bridge/claims.json."""
    if not config.claims_path.is_file():
        return []
    try:
        raw = json.loads(config.claims_path.read_text(encoding="utf-8"))
        claims = raw.get("claims", []) if isinstance(raw, dict) else []
        now = time.time()
        active: list[dict[str, Any]] = []
        for item in claims:
            if not isinstance(item, dict):
                continue
            if item.get("releasedAt"):
                continue
            exp_epoch = item.get("expiresAtEpoch")
            if isinstance(exp_epoch, (int, float)) and exp_epoch <= now:
                continue
            active.append(item)
        return active
    except Exception:
        return []


def save_local_claims(config: BridgeConfig, claims: list[dict[str, Any]]) -> Path:
    """Write active local claims to .bridge/claims.json."""
    config.bridge_dir.mkdir(parents=True, exist_ok=True)
    config.claims_path.write_text(
        json.dumps({"claims": claims}, indent=2) + "\n",
        encoding="utf-8",
    )
    return config.claims_path


# ---------------------------------------------------------------------------
# Organization Custom Instructions Cache (.bridge/org_instructions.json & .md)
# ---------------------------------------------------------------------------


def load_cached_custom_instructions(workspace_root: Path) -> dict[str, Any] | None:
    """Load cached organization custom instructions from .bridge/org_instructions.json if present."""
    path = workspace_root / ".bridge" / "org_instructions.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_cached_custom_instructions(workspace_root: Path, custom_instructions: Any) -> Path | None:
    """Persist organization custom instructions into .bridge/org_instructions.json and .bridge/org_instructions.md."""
    bridge_dir = workspace_root / ".bridge"
    json_path = bridge_dir / "org_instructions.json"
    md_path = bridge_dir / "org_instructions.md"

    if custom_instructions is None:
        return None
    if not isinstance(custom_instructions, dict):
        return None

    markdown = str(custom_instructions.get("markdown") or "").strip()
    enabled = bool(custom_instructions.get("enabled", bool(markdown))) and bool(markdown)
    bridge_dir.mkdir(parents=True, exist_ok=True)

    payload: dict[str, Any] = {
        "organizationId": custom_instructions.get("organizationId"),
        "enabled": enabled,
        "markdown": markdown if enabled else "",
        "version": int(custom_instructions.get("version") or 0),
        "reloadPolicy": str(custom_instructions.get("reloadPolicy") or "every_session"),
        "updatedAt": custom_instructions.get("updatedAt"),
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "fetchedAtEpoch": time.time(),
    }
    json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if enabled and markdown:
        md_path.write_text(markdown + "\n", encoding="utf-8")
        return md_path

    if md_path.is_file():
        try:
            md_path.unlink()
        except Exception:
            pass
    return json_path


# ---------------------------------------------------------------------------
# Organization PostGuard Policy Cache (.bridge/org_post_guard.json)
# ---------------------------------------------------------------------------


def load_cached_org_post_guard_policy(workspace_root: Path) -> dict[str, Any] | None:
    """Load cached organization PostGuard policy from .bridge/org_post_guard.json if present."""
    path = workspace_root / ".bridge" / "org_post_guard.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_cached_org_post_guard_policy(workspace_root: Path, policy: Any) -> Path | None:
    """Persist organization PostGuard policy into .bridge/org_post_guard.json."""
    if not isinstance(policy, dict):
        return None
    bridge_dir = workspace_root / ".bridge"
    path = bridge_dir / "org_post_guard.json"
    bridge_dir.mkdir(parents=True, exist_ok=True)

    raw_mode = str(policy.get("mode") or "warn").strip().lower()
    mode = raw_mode if raw_mode in VALID_POST_GUARD_MODES else "warn"
    raw_max_bytes = policy.get("maxScanBytes")
    max_scan_bytes = (
        max(1024, min(4_194_304, int(raw_max_bytes)))
        if isinstance(raw_max_bytes, (int, float)) and not isinstance(raw_max_bytes, bool)
        else 262_144
    )
    allow_paths = [
        str(p).strip()
        for p in (policy.get("allowPaths") or [])
        if isinstance(p, str) and p.strip()
    ]
    allow_patterns = [
        str(p).strip()
        for p in (policy.get("allowPatterns") or [])
        if isinstance(p, str) and p.strip()
    ]

    payload: dict[str, Any] = {
        "organizationId": policy.get("organizationId"),
        "enabled": bool(policy.get("enabled", True)),
        "mode": mode,
        "seamOnCritical": bool(policy.get("seamOnCritical", False)),
        "escalateOnAfkCritical": bool(policy.get("escalateOnAfkCritical", True)),
        "maxScanBytes": max_scan_bytes,
        "allowPaths": allow_paths,
        "allowPatterns": allow_patterns,
        "version": int(policy.get("version") or 0),
        "updatedAt": policy.get("updatedAt"),
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "fetchedAtEpoch": time.time(),
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path

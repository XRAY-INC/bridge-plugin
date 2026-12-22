"""Authentication (login/whoami/logout), repository init (.bridge.json), status, and multi-harness setup."""

from __future__ import annotations

import json
import time
import re
import os
import shutil
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

from ..client import BridgeClient
from ..config import (
    RESERVED_USER_WORDS,
    USER_CLEAR_WORDS,
    USER_ROSTER_WORDS,
    is_reserved_user_word,
    reserved_identity_is_kept,
    BridgeConfig,
    clear_user_credentials,
    compute_api_key_fingerprint,
    decode_api_key_claims,
    get_branch_state,
    load_local_claims,
    load_user_credentials,
    normalize_team_roster,
    resolve_config,
    resolve_user_identity,
    save_auth_health,
    save_cached_roster,
    save_session_user,
    save_user_credentials,
    save_user_identity_credentials,
    write_project_config,
)
from ..runtime import (
    DEFAULT_API_URL,
    EXIT_AUTH_MISSING,
    EXIT_ERROR,
    EXIT_OK,
    SIGNUP_AND_KEY_HINT,
    detect_git_branch,
    detect_git_repo_slug,
    detect_git_root,
    detect_runtime_context,
    emit_output,
    format_table,
    resolve_stdin_or_arg,
)
from .statusbar import format_status_bar_line


def handle_auth_login(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdin_stream: Any = None,
    stdout_stream: Any = None,
) -> int:
    """Authenticate with Bridge and persist credentials in ~/.config/bridge/credentials.json."""
    raw_key = getattr(args, "api_key", None)
    if raw_key == "-":
        api_key = resolve_stdin_or_arg("-", stdin_stream=stdin_stream)
    elif raw_key:
        api_key = str(raw_key).strip()
    else:
        api_key = (config.api_key or "").strip()

    if not api_key:
        msg = f"Provide an API key with --api-key or BRIDGE_API_KEY. {SIGNUP_AND_KEY_HINT}"
        emit_output(
            {
                "ok": False,
                "error": "API_KEY_REQUIRED",
                "message": msg,
            },
            f"Error: {msg}",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_AUTH_MISSING

    key_parts = api_key.split(".")
    if (
        not api_key.startswith("xrkey_v1.")
        or "<" in api_key
        or ">" in api_key
        or len(key_parts) != 3
        or not all(part.strip() for part in key_parts)
    ):
        msg = f"That is not a valid Bridge API key. {SIGNUP_AND_KEY_HINT}"
        emit_output(
            {
                "ok": False,
                "error": "INVALID_API_KEY",
                "message": msg,
            },
            f"Error: {msg}",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_AUTH_MISSING

    api_url = (getattr(args, "url", None) or config.api_url or DEFAULT_API_URL).strip()
    org_id = (
        getattr(args, "org", None)
        or decode_api_key_claims(api_key).get("organizationId")
        or config.organization_id
    )
    user_email = getattr(args, "email", None) or config.user_email

    # A key Bridge rejects is never saved. Being offline is not a rejection, so that case still saves.
    verify_client = BridgeClient(
        replace(config, api_key=api_key, api_url=api_url, organization_id=org_id, work_bound=True),
        agent_id=client.agent_id,
        timeout=client.timeout,
        transport=client._transport,
        env=client._env,
    )
    check = verify_client.request("GET", "/api/v1/fleet/api-keys", require_auth=False, allow_unbound=True)
    if check.status_code in (401, 403):
        code, reason, key_ok = describe_key_rejection(check.status_code, check.error, org_id)
        emit_output(
            {
                "ok": False,
                "authenticated": False,
                "error": code,
                "keyValid": key_ok,
                "message": f"{reason} It was not saved.",
                "serverError": check.error,
            },
            f"Error: {code}: {reason} It was not saved.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_AUTH_MISSING

    if not check.ok and check.status_code == 0 and not org_id:
        msg = (
            "Could not reach Bridge to verify this API key offline, and the key payload "
            f"has no decodable organizationId. It was not saved. {SIGNUP_AND_KEY_HINT}"
        )
        emit_output(
            {
                "ok": False,
                "authenticated": False,
                "verified": False,
                "error": "UNVERIFIED_OFFLINE",
                "message": msg,
            },
            f"Error: UNVERIFIED_OFFLINE: {msg}",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_AUTH_MISSING

    cred_path = config.credentials_path or save_user_credentials(
        api_key=api_key,
        api_url=api_url,
        organization_id=org_id,
        user_email=user_email,
    )
    if config.credentials_path:
        save_user_credentials(
            api_key=api_key,
            api_url=api_url,
            organization_id=org_id,
            user_email=user_email,
            env={"BRIDGE_CREDENTIALS_PATH": str(config.credentials_path)},
        )
    fp = compute_api_key_fingerprint(api_key)
    if fp:
        health_env = (
            {**(config.env or {}), "BRIDGE_CREDENTIALS_PATH": str(cred_path)}
            if cred_path
            else config.env
        )
        save_auth_health("ok", fp, status_code=200 if check.ok else None, env=health_env)
    key_hint = f"{api_key[:14]}...{api_key[-4:]}" if len(api_key) > 18 else f"{api_key[:4]}..."
    key_label = decode_api_key_claims(api_key).get("label")
    payload = {
        "ok": True,
        "authenticated": True,
        "verified": check.ok,
        "keyHint": key_hint,
        "keyLabel": key_label if isinstance(key_label, str) and key_label.strip() else None,
        "organizationId": org_id,
        "apiUrl": api_url,
        "credentialsPath": str(cred_path),
    }
    emit_output(
        payload,
        [
            f"Authenticated with Bridge ({api_url})",
            f"  Key Hint        : {key_hint}",
            *(
                [f"  Key Name        : {payload['keyLabel']}"]
                if payload["keyLabel"]
                else []
            ),
            f"  Organization ID : {org_id or '(unknown)'}",
            f"  Saved To        : {cred_path}",
            *(
                []
                if check.ok
                else ["  Warning         : Could not reach Bridge to check this key. Run 'bridge auth whoami --verify'."]
            ),
        ],
        force_json=force_json,
        stdout_stream=stdout_stream,
    )
    return EXIT_OK


def describe_key_rejection(status_code: int, server_error: str | None, org_id: str | None) -> tuple[str, str, bool]:
    """Turn a 401/403 into (error code, what to do, whether the key itself is fine).

    Not every 403 means a bad key: a valid key whose owner is not a member of the folder's org
    gets FORBIDDEN_CROSS_TENANT_ACCESS, and a key without the right scope gets a scope error.
    Rotating the key fixes neither.
    """
    code = str(server_error or "").strip() or ("INVALID_API_KEY" if status_code == 401 else "FORBIDDEN")
    upper = code.upper()
    org_label = f"organization '{org_id}'" if org_id else "this folder's organization"
    if "CROSS_TENANT" in upper or "TENANT_ACCESS" in upper or "MEMBERSHIP_REQUIRED" in upper:
        return (
            code,
            f"The key works, but its owner is not a member of {org_label}. Check the organizationId this "
            "folder is bound to (.bridge/bridge.json, --org or BRIDGE_ORG_ID), or use a key from that organization.",
            True,
        )
    if "SCOPE" in upper or "ADMIN_REQUIRED" in upper or "PERMISSION" in upper:
        return (code, "The key is valid but lacks the scope or role this call needs. Ask an admin for a key with that scope.", True)
    if "REVOKED" in upper:
        return (code, "This API key was revoked. Create a new one in Settings, then run 'bridge auth login'.", False)
    return (code, "Bridge rejected this API key. Create a new one in Settings, then run 'bridge auth login'.", False)


def handle_auth_whoami(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Display active Bridge authentication and verify against /api/v1/fleet/api-keys when online."""
    runtime = detect_runtime_context(cwd=config.workspace_root, env=config.env, api_key=config.api_key)
    if not config.is_authenticated and not config.is_bound:
        msg = (
            "No Bridge API key or .bridge/bridge.json found. Run 'bridge auth login' or 'bridge init'. "
            f"{SIGNUP_AND_KEY_HINT}"
        )
        emit_output(
            {
                "ok": False,
                "authenticated": False,
                "error": "NOT_AUTHENTICATED",
                "message": msg,
            },
            f"Not authenticated. Run 'bridge auth login --api-key <key>' or export BRIDGE_API_KEY. {SIGNUP_AND_KEY_HINT}",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_AUTH_MISSING

    verify_data: dict[str, Any] = {}
    verified: bool | None = None
    if getattr(args, "verify", False):
        resp = client.request("GET", "/api/v1/fleet/api-keys", require_auth=False, allow_unbound=True)
        verified = resp.ok
        verify_data = resp.data if resp.ok else {}
        if not resp.ok:
            rejected = resp.status_code in (401, 403)
            key_ok = False
            if rejected:
                error_code, message, key_ok = describe_key_rejection(resp.status_code, resp.error, config.organization_id)
            else:
                error_code, message = (resp.error or "VERIFY_FAILED"), "Could not reach Bridge to check this API key."
            emit_output(
                {
                    "ok": False,
                    "authenticated": key_ok if rejected else config.is_authenticated,
                    "verified": False,
                    "error": error_code,
                    "serverError": resp.error,
                    "organizationId": config.organization_id,
                    "message": message,
                    "keyHint": config.key_hint,
                    "apiUrl": config.api_url,
                },
                f"Error: {message}",
                force_json=force_json,
                stdout_stream=stdout_stream,
            )
            return EXIT_AUTH_MISSING if rejected else EXIT_ERROR

    creds_env = {"BRIDGE_CREDENTIALS_PATH": str(config.credentials_path)} if config.credentials_path else config.env
    saved_creds = load_user_credentials(env=creds_env)
    effective_agent = config.key_label if runtime["agentId"] == "bridge-cli" and config.key_label else runtime["agentId"]
    payload = {
        "ok": True,
        "authenticated": config.is_authenticated,
        "verified": verified,
        "workContext": config.is_work_context,
        "authSource": config.auth_source,
        "keyHint": config.key_hint,
        "keyLabel": config.key_label,
        "organizationId": verify_data.get("organizationId")
        or config.organization_id
        or decode_api_key_claims(config.api_key).get("organizationId")
        or saved_creds.get("organizationId"),
        "apiUrl": config.api_url,
        "repository": config.repository,
        "projectName": config.project_name,
        "clientName": config.client_name,
        "userEmail": config.user_email,
        "userName": config.user_name,
        "userAlias": config.user_alias,
        "userSource": config.user_source,
        "agentId": effective_agent,
        "configPath": str(config.config_path) if config.config_path else None,
    }
    emit_output(
        payload,
        [
            "Bridge Identity",
            f"  Authenticated   : {'yes' if config.is_authenticated else 'no (project-bound only)'}",
            f"  Auth Source     : {config.auth_source}",
            f"  Key Hint        : {config.key_hint or '(none)'}",
            *(
                [f"  Key Name        : {config.key_label}"]
                if config.key_label
                else []
            ),
            *(
                [
                    f"  Teammate        : {config.user_name or config.user_alias or config.user_email}"
                    + (f" <{config.user_email}>" if config.user_email and config.user_name else "")
                    + f" ({config.user_source})"
                ]
                if config.user_email or config.user_alias
                else []
            ),
            f"  Organization ID : {payload['organizationId'] or '(unset)'}",
            f"  API URL         : {config.api_url}",
            f"  Repository      : {config.repository}",
            *([f"  Project         : {config.project_name}"] if config.project_name else []),
            *([f"  Client          : {config.client_name}"] if config.client_name else []),
            f"  Agent / Key     : {effective_agent}",
        ],
        force_json=force_json,
        stdout_stream=stdout_stream,
    )
    return EXIT_OK


def _fetch_server_roster_if_needed(
    config: BridgeConfig,
    client: BridgeClient | None,
    *,
    force: bool = False,
) -> dict[str, dict[str, str]]:
    """Return the workspace roster, asking /api/v1/fleet/context when the local one is empty.

    `force=True` asks the server even when a roster is cached: a teammate who joined after the
    cache was written is missing from it, and only the server knows them.
    """
    roster_map = dict(config.team_roster)
    if (roster_map and not force) or client is None or not config.is_authenticated:
        return roster_map
    # Merge: the server knows newer teammates; cached entries it no longer lists stay usable.
    return {**roster_map, **fetch_server_roster(config, client)}


def fetch_server_roster(
    config: BridgeConfig,
    client: BridgeClient | None,
) -> dict[str, dict[str, str]]:
    """The org's roster from /api/v1/fleet/context (with membershipIds), cached in .bridge/roster.json.

    Always asks the server: callers use it when a name is missing from the local roster, which
    may be a hand-written `teamRoster` in bridge.json rather than the org's real one.
    """
    if client is None or not config.is_authenticated:
        return {}
    params: dict[str, Any] = {"days": 7}
    if config.organization_id:
        params["organizationId"] = config.organization_id
    resp = client.request("GET", "/api/v1/fleet/context", params=params, require_auth=False)
    raw_roster = resp.data.get("teamRoster") if resp.ok and isinstance(resp.data, dict) else None
    if not raw_roster:
        return {}
    try:
        save_cached_roster(config.workspace_root, raw_roster)
    except Exception:
        pass
    return normalize_team_roster(raw_roster)


# Verbs people type after `brg user` as if it had subcommands. Unlike RESERVED_USER_WORDS they
# have no meaning of their own, but they are never expanded to <word>@<emailDomain> either.
_USER_VERB_WORDS = frozenset({"help", "set", "add", "remove", "switch", "use"})


def _is_command_word(value: str, roster: Mapping[str, Any] | None = None) -> bool:
    word = value.strip().lower()
    return is_reserved_user_word(word, roster) or (word in _USER_VERB_WORDS and word not in (roster or {}))


def _normalize_user_subcommand(args: Any, roster: Mapping[str, Any] | None = None) -> None:
    """Map subcommand-like words (`brg user list`, `clear`, `me`) to the real flags.

    A word stays an identity when the roster has a teammate by that alias (a shared mailbox called
    "team"), or when --email names someone (`brg user none --email bob@acme.com`). This is the same
    rule `resolve_config` applies on every later command (`reserved_identity_is_kept`), so nothing
    is saved here that the next command would throw away. A command word with only --name, or with
    an email whose mailbox is the word itself, is refused (`args.reserved_word_refused`).
    """
    ident = getattr(args, "identifier", None)
    if not isinstance(ident, str) or not is_reserved_user_word(ident, roster):
        return
    word = ident.strip().lower()
    email = getattr(args, "email", None)
    if email or getattr(args, "name", None):
        if not reserved_identity_is_kept(ident, email, roster):
            args.reserved_word_refused = word
        return
    args.identifier = None
    if word in USER_ROSTER_WORDS:
        args.roster = True
    elif word in USER_CLEAR_WORDS:
        args.clear = True
        args.cleared_via_word = word


def handle_user(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient | None = None,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """View, set, list workspace roster aliases, or clear active teammate identity for shared-login setups."""
    ident = getattr(args, "identifier", None)
    if isinstance(ident, str) and ident.strip().lower() in RESERVED_USER_WORDS:
        # The roster tells a teammate called "team" from the word. Only the roster already on this
        # machine (cached, project file, credentials) is consulted, never the network: `brg user
        # clear` must not wait on a timeout offline, and `resolve_config` reads the same roster.
        _normalize_user_subcommand(args, config.team_roster)
    refused = getattr(args, "reserved_word_refused", None)
    if refused:
        emit_output(
            {"ok": False, "error": "RESERVED_USER_WORD", "word": refused},
            f"Error: '{refused}' is a brg command word, so it can't be a teammate alias on its own. "
            "Pass --email with the teammate's own address, or add a roster alias by that name.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR
    if getattr(args, "roster", False):
        roster_map = _fetch_server_roster_if_needed(config, client)
        roster_list: list[dict[str, Any]] = []
        rows: list[list[str]] = []
        seen_keys: set[str] = set()
        for alias, entry in sorted(roster_map.items()):
            dedup_key = f"{entry.get('alias')}:{entry.get('email')}"
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            roster_list.append(dict(entry))
            rows.append([entry.get("alias", alias), entry.get("name", ""), entry.get("email", "")])
        payload = {"ok": True, "roster": roster_list, "count": len(roster_list)}
        human_out = (
            format_table(["ALIAS", "NAME", "EMAIL"], rows)
            if rows
            else "No workspace roster cached yet. Run 'brg context' or configure 'teamRoster' / 'emailDomain' in .bridge.json."
        )
        emit_output(
            payload,
            human_out,
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_OK

    session_only = bool(getattr(args, "session", False))
    env_override = (
        {"BRIDGE_CREDENTIALS_PATH": str(config.credentials_path)}
        if config.credentials_path
        else None
    )

    if getattr(args, "clear", False):
        if session_only:
            target_path = save_session_user(config.workspace_root, clear=True)
            scope_label = "session"
        else:
            save_session_user(config.workspace_root, clear=True)
            target_path = save_user_identity_credentials(clear=True, env=env_override)
            scope_label = "machine & session"
        payload = {
            "ok": True,
            "cleared": True,
            "scope": scope_label,
            "path": str(target_path),
        }
        message = f"Cleared Bridge teammate identity ({scope_label})."
        if getattr(args, "cleared_via_word", None) == "logout":
            # `brg user logout` clears who you act as; it does not sign this machine out.
            payload["apiKeyKept"] = True
            message += " Your API key is still saved; run 'brg auth logout' to sign out."
        emit_output(
            payload,
            message,
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_OK

    raw_ident = getattr(args, "identifier", None)
    explicit_email = getattr(args, "email", None)
    explicit_name = getattr(args, "name", None)

    if not raw_ident and not explicit_email:
        # Show current active teammate identity
        has_user = bool(config.user_email or config.user_alias)
        sb_line = format_status_bar_line(config)
        payload = {
            "ok": True,
            "configured": has_user,
            "userAlias": config.user_alias,
            "userName": config.user_name,
            "userEmail": config.user_email,
            "source": config.user_source,
            "statusBar": sb_line,
        }
        if has_user:
            human_lines = [
                f"Active Bridge Teammate: {config.user_name or config.user_alias}"
                + (f" <{config.user_email}>" if config.user_email else ""),
                f"  Alias  : {config.user_alias or '(custom)'}",
                f"  Email  : {config.user_email or '(unset)'}",
                f"  Source : {config.user_source}",
            ]
        else:
            human_lines = [
                "No teammate identity set (using API key owner default).",
                "  Set machine default : brg user <alias|email> (e.g. 'brg user alice@acme.com')",
                "  Set session only    : brg user <alias|email> --session",
                "  View org roster     : brg user --roster",
            ]
        if sb_line:
            human_lines.append(sb_line)
        emit_output(payload, human_lines, force_json=force_json, stdout_stream=stdout_stream)
        return EXIT_OK

    roster_map = dict(config.team_roster)
    bare_word = bool(raw_ident) and "@" not in str(raw_ident)
    if bare_word and str(raw_ident).strip().lower() not in roster_map:
        # A cached roster can be stale (a teammate who joined since): ask the server again.
        roster_map = _fetch_server_roster_if_needed(config, client, force=True)
    if (
        bare_word
        and str(raw_ident).strip().lower() not in roster_map
        and not explicit_email
        and not explicit_name
        and not (config.email_domain and not _is_command_word(str(raw_ident), roster_map))
    ):
        # A bare word is a teammate only when the roster knows it, or when an emailDomain is set
        # and the word is not a command word (then it is <word>@<emailDomain>). Anything else is
        # far more often a mistyped command (`brg user help`, `set`, `switch`) than a person, and
        # saving it made every later seam, claim and decision come from a teammate called "Help".
        word = str(raw_ident).strip()
        emit_output(
            {
                "ok": False,
                "error": "UNKNOWN_TEAMMATE",
                "identifier": word,
                "message": (
                    f"'{word}' is not an alias in this organization's roster. Pass an email address "
                    f"('brg user {word}@<domain>'), add --email/--name to set it anyway, or see "
                    "'brg user --roster'."
                ),
            },
            f"Error: '{word}' is not a teammate alias in the roster. Use an email address, add "
            "--email or --name to set it anyway, or see 'brg user --roster'.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    resolved = resolve_user_identity(
        raw_ident,
        explicit_email=explicit_email,
        explicit_name=explicit_name,
        roster=roster_map,
        email_domain=config.email_domain,
    )
    if session_only:
        # Identity calls never edit .gitignore (brg init does that); this file is per-machine state.
        saved_path = save_session_user(
            config.workspace_root,
            user_email=resolved["email"],
            user_name=resolved["name"],
            user_alias=resolved["alias"],
        )
        scope_label = f"session ({saved_path})"
    else:
        saved_path = save_user_identity_credentials(
            user_email=resolved["email"],
            user_name=resolved["name"],
            user_alias=resolved["alias"],
            env=env_override,
        )
        scope_label = "machine (~/.config/bridge/credentials.json)"

    updated_cfg = replace(
        config,
        user_email=resolved["email"],
        user_name=resolved["name"],
        user_alias=resolved["alias"],
        user_source="session" if session_only else "credentials",
    )
    sb_line = format_status_bar_line(updated_cfg)
    payload = {
        "ok": True,
        "userAlias": resolved["alias"],
        "userName": resolved["name"],
        "userEmail": resolved["email"],
        "sessionOnly": session_only,
        "savedPath": str(saved_path),
        "statusBar": sb_line,
    }
    email_suffix = f" <{resolved['email']}>" if resolved["email"] else ""
    human_out_lines = [
        f"Active Bridge teammate set to {resolved['name']}{email_suffix}",
        f"  Alias : {resolved['alias']}",
        f"  Scope : {scope_label}",
    ]
    if sb_line:
        human_out_lines.append(sb_line)
    emit_output(
        payload,
        human_out_lines,
        force_json=force_json,
        stdout_stream=stdout_stream,
    )
    return EXIT_OK


def handle_auth_logout(
    _args: Any,
    config: BridgeConfig,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Remove saved user credentials from ~/.config/bridge/credentials.json."""
    env_override = (
        {"BRIDGE_CREDENTIALS_PATH": str(config.credentials_path)}
        if config.credentials_path
        else None
    )
    removed = clear_user_credentials(env=env_override)
    payload = {"ok": True, "removed": removed}
    emit_output(
        payload,
        "Removed saved Bridge credentials." if removed else "No saved Bridge credentials found.",
        force_json=force_json,
        stdout_stream=stdout_stream,
    )
    return EXIT_OK


def _ignore_local_state(root: Path) -> bool:
    """Keep Bridge's per-machine state out of commits while allowing .bridge/bridge.json to be tracked."""
    gitignore = root / ".gitignore"
    if not gitignore.exists() and not (root / ".git").exists():
        return False
    existing = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    lines = existing.splitlines()
    has_wildcard = any(line.strip() == ".bridge/*" for line in lines)
    has_unignore = any(line.strip() == "!.bridge/bridge.json" for line in lines)
    if has_wildcard and has_unignore:
        return False

    upgraded_lines: list[str] = []
    replaced_legacy = False
    for line in lines:
        if line.strip().strip("/") == ".bridge":
            if not replaced_legacy:
                upgraded_lines.extend(
                    [
                        ".bridge/*",
                        "!.bridge/bridge.json",
                        "!.bridge/config.json",
                    ]
                )
                replaced_legacy = True
        else:
            upgraded_lines.append(line)

    if replaced_legacy:
        gitignore.write_text("\n".join(upgraded_lines) + "\n", encoding="utf-8")
        return True

    block = ".bridge/*\n!.bridge/bridge.json\n!.bridge/config.json\n"
    separator = "" if not existing or existing.endswith("\n") else "\n"
    gitignore.write_text(f"{existing}{separator}{block}", encoding="utf-8")
    return True


def _init_repository(args: Any, config: BridgeConfig, project_name: str | None) -> str:
    """The repository `brg init` binds: the git repository's name wins over the project name.

    Order: --repo; BRIDGE_REPO; the repository this folder is already bound to, unless it was only
    derived from the project; the git repository (remote slug, or its folder); and only for a
    folder outside git, the project name, then the folder name.

    A bound repository equal to the projectName stored in the same config file was derived from
    that project (outside git, or by the old bug that used the project name inside git), not
    chosen. It follows the project: outside git it becomes the new project's name, inside git the
    git slug. A project is a grouping, not a repository: using its name as the repository made
    seams from this checkout miss every other checkout of the same repo.
    """
    explicit = str(getattr(args, "repo", None) or config.env.get("BRIDGE_REPO") or "").strip()
    if explicit:
        return explicit
    in_git = detect_git_root(cwd=config.workspace_root) is not None
    bound_repo = ""
    bound_project = ""
    if config.config_path is not None:
        try:
            file_data = json.loads(Path(config.config_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            file_data = {}
        if isinstance(file_data, dict):
            bound_repo = str(file_data.get("repository") or file_data.get("repo") or "").strip()
            bound_project = str(file_data.get("projectName") or "").strip()
    derived = bool(bound_repo) and bound_repo == bound_project
    if bound_repo and not derived:
        return bound_repo
    if in_git:
        return detect_git_repo_slug(cwd=config.workspace_root, env=config.env).strip()
    return (project_name or detect_git_repo_slug(cwd=config.workspace_root, env=config.env)).strip()


def handle_init(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient | None = None,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Bind the current repository to Bridge by writing .bridge/bridge.json (and syncing project metadata if set)."""
    creds_env = {"BRIDGE_CREDENTIALS_PATH": str(config.credentials_path)} if config.credentials_path else config.env
    saved_creds = load_user_credentials(env=creds_env)
    org_id = (
        getattr(args, "org", None)
        or config.organization_id
        or decode_api_key_claims(config.api_key).get("organizationId")
        or saved_creds.get("organizationId")
        or ""
    ).strip()
    if not org_id:
        msg = f"Run 'bridge auth login --api-key <key>' first, or provide --org <organizationId>. {SIGNUP_AND_KEY_HINT}"
        emit_output(
            {
                "ok": False,
                "error": "ORG_ID_REQUIRED",
                "message": msg,
            },
            f"Error: {msg}",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    project_name = (
        getattr(args, "project", None)
        or config.project_name
        or ""
    ).strip() or None
    client_name = (
        getattr(args, "client", None)
        or config.client_name
        or ""
    ).strip() or None
    repo = _init_repository(args, config, project_name)
    api_url = (getattr(args, "url", None) or config.api_url or DEFAULT_API_URL).strip()
    agency_org_id = (
        getattr(args, "agency_org", None)
        or config.agency_organization_id
        or ""
    ).strip() or None
    if agency_org_id == org_id:
        agency_org_id = None

    cfg_path = write_project_config(
        config.workspace_root,
        organization_id=org_id,
        repository=repo,
        api_url=api_url,
        agency_organization_id=agency_org_id,
        project_name=project_name,
        client_name=client_name,
    )
    gitignore_updated = _ignore_local_state(config.workspace_root)
    auto_setup_files: list[str] = []
    if not getattr(args, "no_setup", False):
        root = config.workspace_root
        for candidate_dir in (".claude", ".cursor", ".agent", ".agents"):
            if (root / candidate_dir).is_dir():
                _install_skill_bundle(root / candidate_dir / "skills", auto_setup_files)

    # Best-effort server sync when --project / projectName is bound so the Bridge project record
    # immediately reflects repositoryFullName and clientName too.
    synced_project_id: str | None = None
    project_synced = False
    offline_mode = str(config.env.get("BRIDGE_OFFLINE", "")).strip().lower() in ("1", "true", "yes")
    if project_name and not offline_mode:
        try:
            merged_env = dict(config.env)
            if config.credentials_path:
                merged_env["BRIDGE_CREDENTIALS_PATH"] = str(config.credentials_path)
            bound_cfg = resolve_config(
                cwd=config.workspace_root,
                env=merged_env,
                explicit_org=org_id,
                explicit_url=api_url,
                explicit_repo=repo,
            )
            has_custom_transport = client is not None and getattr(client, "_transport", None) is not None
            has_signed_key = bool(decode_api_key_claims(bound_cfg.api_key))
            if bound_cfg.is_authenticated and (has_custom_transport or has_signed_key):
                sync_client = BridgeClient(
                    bound_cfg,
                    agent_id=client.agent_id if client else "bridge-cli",
                    timeout=3.0,
                    transport=client._transport if client else None,
                    env=merged_env,
                )
                proj_body: dict[str, Any] = {
                    "organizationId": org_id,
                    "name": project_name,
                    "repositoryFullName": repo,
                }
                if client_name:
                    proj_body["clientName"] = client_name
                proj_resp = sync_client.request(
                    "POST",
                    "/api/v1/projects",
                    json_body=proj_body,
                    spool_on_offline=False,
                )
                if proj_resp.ok and isinstance(proj_resp.data.get("project"), dict):
                    project_synced = True
                    raw_pid = proj_resp.data["project"].get("id")
                    if isinstance(raw_pid, str) and raw_pid.strip():
                        synced_project_id = raw_pid.strip()
        except Exception:
            project_synced = False

    payload: dict[str, Any] = {
        "ok": True,
        "plugin": "bridge",
        "gitignoreUpdated": gitignore_updated,
        "configPath": str(cfg_path),
        "organizationId": org_id,
        "repository": repo,
        "apiUrl": api_url,
        "apiKeyEnv": "BRIDGE_API_KEY",
    }
    if project_name:
        payload["projectName"] = project_name
    if client_name:
        payload["clientName"] = client_name
    if project_synced:
        payload["projectSynced"] = True
        if synced_project_id:
            payload["projectId"] = synced_project_id
    if agency_org_id:
        payload["agencyOrganizationId"] = agency_org_id
    if auto_setup_files:
        payload["skillsUpdated"] = auto_setup_files

    emit_output(
        payload,
        [
            f"Initialized Bridge project configuration at {cfg_path}",
            f"  Organization ID : {org_id}",
            *([f"  Upstream Org    : {agency_org_id}"] if agency_org_id else []),
            f"  Repository      : {repo}",
            *([f"  Project         : {project_name}" + (f" ({synced_project_id})" if synced_project_id else "")] if project_name else []),
            *([f"  Client          : {client_name}"] if client_name else []),
            f"  API URL         : {api_url}",
            *(["  Git             : Updated .gitignore (.bridge/* with !.bridge/bridge.json)"] if gitignore_updated else []),
            "  Next Step       : "
            + ("bridge status" if config.is_authenticated else "bridge auth login --api-key <key>"),
        ],
        force_json=force_json,
        stdout_stream=stdout_stream,
    )
    return EXIT_OK


def handle_projects(
    args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """List or upsert/update Bridge WorkspaceProject records (/api/v1/projects)."""
    sub = getattr(args, "projects_action", None) or "list"
    if sub in ("set", "upsert", "update", "bind"):
        name = (getattr(args, "name", None) or config.project_name or "").strip()
        if not name:
            emit_output(
                {
                    "ok": False,
                    "error": "PROJECT_NAME_REQUIRED",
                    "message": "Provide a project name or bind one via 'brg link --project <name>'.",
                },
                "Error: Provide a project name (e.g. 'brg projects set \"Project Name\" --repo my-repo --client \"Client\"').",
                force_json=force_json,
                stdout_stream=stdout_stream,
            )
            return EXIT_ERROR
        body: dict[str, Any] = {"name": name}
        if config.organization_id:
            body["organizationId"] = config.organization_id
        if getattr(args, "project_id", None):
            body["projectId"] = str(args.project_id).strip()
        if getattr(args, "slug", None):
            body["slug"] = str(args.slug).strip()
        repo_val = getattr(args, "repo", None)
        if repo_val is not None:
            body["repositoryFullName"] = str(repo_val).strip()
        elif config.repository:
            body["repositoryFullName"] = config.repository
        client_val = getattr(args, "client", None)
        if client_val is not None:
            body["clientName"] = str(client_val).strip()
        elif config.client_name:
            body["clientName"] = config.client_name
        if getattr(args, "description", None) is not None:
            body["description"] = str(args.description)

        resp = client.request("POST", "/api/v1/projects", json_body=body)
        proj = resp.data.get("project") if isinstance(resp.data.get("project"), dict) else {}
        human = (
            f"Updated project '{proj.get('name', name)}' ({proj.get('id', 'ok')}) — "
            f"repo={proj.get('repositoryFullName') or '-'}, client={proj.get('clientName') or '-'}"
            if resp.ok
            else f"Error updating project '{name}': {resp.error}"
        )
        emit_output(resp.data, human, force_json=force_json, stdout_stream=stdout_stream)
        return resp.exit_code

    params: dict[str, Any] = {}
    if config.organization_id:
        params["organizationId"] = config.organization_id
    if getattr(args, "search", None):
        params["search"] = str(args.search).strip()
    if getattr(args, "repo", None):
        params["repo"] = str(args.repo).strip()
    resp = client.request("GET", "/api/v1/projects", params=params)
    projects = resp.data.get("projects", []) if isinstance(resp.data.get("projects"), list) else []
    rows = [
        [
            str(p.get("id") or ""),
            str(p.get("name") or ""),
            str(p.get("repositoryFullName") or "-"),
            str(p.get("clientName") or (p.get("description") or "-")[:28]),
            str(p.get("seamCount", 0)),
            str(p.get("taskCount", 0)),
        ]
        for p in projects
        if isinstance(p, dict)
    ]
    table = format_table(["ID", "NAME", "REPO", "CLIENT", "SEAMS", "TASKS"], rows)
    emit_output(resp.data, table, force_json=force_json, stdout_stream=stdout_stream)
    return resp.exit_code


def handle_status(
    _args: Any,
    config: BridgeConfig,
    client: BridgeClient,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Inspect repo binding, active branch task/job state, local claims, and offline spool."""
    if not config.is_bound and not config.is_authenticated:
        msg = f"Repository is not bound (.bridge/bridge.json missing) and BRIDGE_API_KEY is not set. {SIGNUP_AND_KEY_HINT}"
        emit_output(
            {
                "ok": False,
                "error": "AUTH_OR_CONFIG_MISSING",
                "message": msg,
            },
            f"Bridge is not configured in this workspace. Run 'bridge init --org <orgId>' or set BRIDGE_API_KEY. {SIGNUP_AND_KEY_HINT}",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_AUTH_MISSING

    runtime = detect_runtime_context(cwd=config.workspace_root, env=config.env, api_key=config.api_key)
    branch = detect_git_branch(cwd=config.workspace_root, env=config.env)
    branch_state = get_branch_state(config, branch=branch)
    local_claims = load_local_claims(config)
    spooled_items = client.read_spool()

    from .safety import _read_snapshots_json, load_frozen_globs, load_snapshots
    from .statusbar import format_status_bar_line, is_work_context

    frozen_globs = load_frozen_globs(config)
    snapshots = (
        _read_snapshots_json(config.snapshots_path)
        if (config.disabled or not config.snapshots_enabled)
        else load_snapshots(config)
    )
    sb_line = format_status_bar_line(config)
    work_bound = is_work_context(config)
    has_org_instructions = config.org_instructions_md_path.is_file()

    payload = {
        "ok": True,
        "plugin": "bridge",
        "disabled": config.disabled,
        "disabledSource": config.disabled_source,
        "snapshotsEnabled": config.snapshots_enabled,
        "snapshotsDisabledSource": config.snapshots_disabled_source,
        "workContext": work_bound,
        "organizationId": config.organization_id,
        "agencyOrganizationId": config.agency_organization_id,
        "repository": config.repository,
        "projectName": config.project_name,
        "clientName": config.client_name,
        "userEmail": config.user_email,
        "userName": config.user_name,
        "userAlias": config.user_alias,
        "userSource": config.user_source,
        "apiUrl": config.api_url,
        "authenticated": config.is_authenticated,
        "authSource": config.auth_source,
        "keyHint": config.key_hint,
        "keyLabel": config.key_label,
        "configPath": str(config.config_path) if config.config_path else None,
        "orgInstructionsPath": str(config.org_instructions_md_path) if has_org_instructions else None,
        "gitBranch": branch,
        "commitSha": runtime["commitSha"],
        "branchState": branch_state,
        "runtime": runtime,
        "localClaimsCount": len(local_claims),
        "localClaims": local_claims,
        "frozenGlobs": frozen_globs,
        "savepointsCount": len(snapshots),
        "spoolCount": len(spooled_items),
        "spoolPath": str(config.spool_path),
        "statusBar": sb_line,
    }

    human_lines = [
        "Bridge Workspace Status",
        *(
            [f"  Disabled     : YES ({config.disabled_source or 'disabled'})"]
            if config.disabled
            else []
        ),
        f"  Scope        : {'WORK (' + str(config.client_name or config.project_name or config.organization_id) + ')' if work_bound else 'LOCAL (unbound / personal — telemetry stays local)'}",
        f"  Organization : {config.organization_id or '(from API key)'}",
        *(
            [f"  Upstream Org : {config.agency_organization_id}"]
            if config.agency_organization_id
            else []
        ),
        f"  Repository   : {config.repository}",
        *([f"  Project      : {config.project_name}"] if config.project_name else []),
        *([f"  Client       : {config.client_name}"] if config.client_name else []),
        f"  API URL      : {config.api_url}",
        f"  Auth         : {config.auth_source} ({config.key_hint or 'unauthenticated'})",
        *(
            [f"  Key Name     : {config.key_label}"]
            if config.key_label
            else []
        ),
        *(
            [
                f"  Teammate     : {config.user_name or config.user_alias or config.user_email}"
                + (f" <{config.user_email}>" if config.user_email and config.user_name else "")
                + f" ({config.user_source})"
            ]
            if config.user_email or config.user_alias
            else []
        ),
        f"  Branch       : {branch} ({(runtime['commitSha'] or 'no-commit')[:7]})",
        f"  Bound Task   : {branch_state.get('taskId') or '(none)'}",
        f"  Bound Job    : {branch_state.get('jobId') or '(none)'}",
        f"  Agent / Key  : {runtime['agentId']}"
        + (f" [{runtime['ci']['provider']}]" if runtime["ci"]["provider"] else ""),
        *(
            [f"  Instructions : {config.org_instructions_md_path} (session-reloaded)"]
            if has_org_instructions
            else []
        ),
        f"  Scope Claims : {len(local_claims)} active",
        f"  Frozen Files : {len(frozen_globs)} pattern(s)"
        + (f" ({', '.join(frozen_globs[:3])})" if frozen_globs else ""),
        f"  Savepoints   : {'DISABLED (' + str(config.snapshots_disabled_source) + ')' if not config.snapshots_enabled else f'{len(snapshots)} local'}",
        f"  Offline Spool: {len(spooled_items)} queued",
        *([f"\n{sb_line}"] if sb_line else []),
    ]
    emit_output(payload, human_lines, force_json=force_json, stdout_stream=stdout_stream)
    return EXIT_OK


SKILL_BUNDLE_NAMES = (
    "bridge",
    "bridge-context",
    "bridge-cli",
    "bridge-api",
    "bridge-updates",
    "bridge-afk",
)


def _package_asset_path(*parts: str) -> Path | None:
    bundled = Path(__file__).resolve().parent.parent / "assets" / Path(*parts)
    if bundled.is_file():
        return bundled
    repo_root = Path(__file__).resolve().parents[3]
    fallback = repo_root / Path(*parts)
    if fallback.is_file():
        return fallback
    if len(parts) == 1 and parts[0] == "plugin.json":
        alt = repo_root / ".claude-plugin" / "plugin.json"
        if alt.is_file():
            return alt
    if len(parts) == 1 and parts[0] == "hooks.json":
        alt = repo_root / "hooks" / "hooks.json"
        if alt.is_file():
            return alt
    return None


def _package_skill_markdown(skill_name: str = "bridge") -> str:
    skill_file = _package_asset_path("skills", skill_name, "SKILL.md")
    if skill_file and skill_file.is_file():
        return skill_file.read_text(encoding="utf-8")
    return (
        "---\n"
        f"name: {skill_name}\n"
        "description: Connect AI coding agents to Bridge (https://bridge.xray.tech) via bridge / brg and bridge-mcp.\n"
        "---\n\n"
        f"# Bridge Agent Skill ({skill_name})\n\n"
        "Run `bridge context --days 7 --json` or call MCP tool `bridge_context_pull` at session start.\n"
    )


def _install_skill_bundle(skills_root: Path, files_written: list[str]) -> None:
    for skill_name in SKILL_BUNDLE_NAMES:
        dest = skills_root / skill_name / "SKILL.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(_package_skill_markdown(skill_name), encoding="utf-8")
        files_written.append(str(dest))


_DEFAULT_ANTIGRAVITY_STATUSBAR_RULE = (
    "# Bridge Turn Status Bar\n\n"
    "When a `[BRIDGE │ ...]` status line is present in your turn context (injected by a "
    "`PreInvocation` hook), echo the latest `[BRIDGE │ ...]` line verbatim on its own final "
    "line at the end of every reply.\n\n"
    "- Only echo a `[BRIDGE │ ...]` line that was actually injected into this turn's context; "
    "if none is present (for example, the user disabled the status bar with "
    "`brg status-bar --disable` or `brg disable`), do not invent or print one.\n"
)


def _install_antigravity_rules(plugin_root: Path, files_written: list[str]) -> None:
    """Install the always-on Bridge status-bar rule into Antigravity's plugin rules/ directory."""
    rule_src = _package_asset_path("rules", "AGENTS.md")
    content = (
        rule_src.read_text(encoding="utf-8")
        if rule_src and rule_src.is_file()
        else _DEFAULT_ANTIGRAVITY_STATUSBAR_RULE
    )
    dest = plugin_root / "rules" / "AGENTS.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")
    files_written.append(str(dest))


CLAUDE_POST_GUARD_MATCHER = "WebFetch|WebSearch|mcp__.*|Bash|Read"
GUARD_HOOK_TIMEOUT_SECONDS = 30


_RE_SETUP_GUARD_COMMAND = re.compile(r"^\s*(?:\S*/)?(?:brg|bridge) guard(?: --post)?\s*$")
CLAUDE_PLUGIN_KEY = "bridge@bridge-plugin"


def _is_bridge_guard_command(command: Any) -> bool:
    """Exactly the commands `brg setup` writes (`[/abs/path/]brg guard [--post]`), nothing a user wrapped."""
    return bool(_RE_SETUP_GUARD_COMMAND.match(str(command or "")))


def _write_json_atomic(path: Path, data: Any) -> None:
    tmp = path.with_name(f".{path.name}.bridge-tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def claude_bridge_plugin_enabled(settings_path: Path) -> bool:
    """True when the Bridge marketplace plugin is enabled in Claude Code's user settings.

    The plugin registers its own guard hooks, skills and MCP server, so `brg setup` must not
    write a second copy into ~/.claude (audit CLI-11).
    """
    if not settings_path.is_file():
        return False
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    enabled = data.get("enabledPlugins") if isinstance(data, dict) else None
    if not isinstance(enabled, dict):
        return False
    return enabled.get(CLAUDE_PLUGIN_KEY) is True


def _remove_claude_setup_copies(home_dir: Path, files_written: list[str]) -> list[str]:
    """Remove the guard hooks and skill copies that earlier `brg setup` runs wrote into ~/.claude.

    Only Bridge's own entries go: hook commands that run `brg guard` / `bridge guard`, and the
    skill folders named in SKILL_BUNDLE_NAMES. Every other hook and skill is left alone.
    """
    removed: list[str] = []
    settings_path = home_dir / ".claude" / "settings.json"
    if settings_path.is_file():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
        except Exception:
            data = None
        hooks_section = data.get("hooks") if isinstance(data, dict) else None
        if isinstance(hooks_section, dict):
            changed = False
            for event in ("PreToolUse", "PostToolUse"):
                groups = hooks_section.get(event)
                if not isinstance(groups, list):
                    continue
                kept_groups = []
                for grp in groups:
                    inner = grp.get("hooks") if isinstance(grp, dict) else None
                    if not isinstance(inner, list):
                        kept_groups.append(grp)
                        continue
                    kept_inner = [hk for hk in inner if not (isinstance(hk, dict) and _is_bridge_guard_command(hk.get("command")))]
                    if len(kept_inner) != len(inner):
                        changed = True
                        removed.append(f"{settings_path}#{event}")
                    if kept_inner:
                        kept_groups.append({**grp, "hooks": kept_inner})
                if kept_groups:
                    hooks_section[event] = kept_groups
                else:
                    hooks_section.pop(event, None)
            if changed:
                if not hooks_section:
                    data.pop("hooks", None)
                _write_json_atomic(settings_path, data)
                files_written.append(str(settings_path))
    # Skill copies are moved, not deleted, so hand edits survive (~/.config/bridge/removed-skills/<stamp>/).
    skills_root = home_dir / ".claude" / "skills"
    backup_root = home_dir / ".config" / "bridge" / "removed-skills" / time.strftime("%Y%m%dT%H%M%S")
    for skill_name in SKILL_BUNDLE_NAMES:
        skill_dir = skills_root / skill_name
        skill_md = skill_dir / "SKILL.md"
        if skill_dir.is_symlink() or not skill_md.is_file():
            continue
        try:
            head = skill_md.read_text(encoding="utf-8")[:400]
        except OSError:
            continue
        if f"name: {skill_name}" not in head:
            continue
        backup_root.mkdir(parents=True, exist_ok=True)
        shutil.move(str(skill_dir), str(backup_root / skill_name))
        removed.append(str(skill_dir))
    return removed
ANTIGRAVITY_POST_GUARD_MATCHER = (
    "search_web|browser_.*|mcp_.*|call_mcp_tool|read_resource|run_command|read_file"
)


def _ensure_pretooluse_guard_hook(
    hooks_file: Path,
    guard_cmd: str,
    files_written: list[str],
    *,
    default_matcher: str = "Edit|Write|MultiEdit|Bash",
    antigravity_format: bool = False,
    statusbar_cmd: str | None = None,
    include_guard: bool = True,
) -> None:
    existing: dict[str, Any] = {}
    if hooks_file.is_file():
        try:
            loaded = json.loads(hooks_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    if antigravity_format:
        # Antigravity hooks.json uses named hook groups at the top level (e.g. "bridge-guard": {"PreToolUse": [...]}).
        # Deduplicate any top-level "hooks" entry that also calls brg/bridge guard.
        if isinstance(existing.get("hooks"), dict):
            hooks_pre = existing["hooks"].get("PreToolUse")
            if isinstance(hooks_pre, list):
                kept_pre = [
                    grp
                    for grp in hooks_pre
                    if not any(
                        "brg guard" in str(hk.get("command", ""))
                        or "bridge guard" in str(hk.get("command", ""))
                        for hk in (grp.get("hooks") or [])
                        if isinstance(hk, dict)
                    )
                ]
                if kept_pre:
                    existing["hooks"]["PreToolUse"] = kept_pre
                else:
                    existing["hooks"].pop("PreToolUse", None)
            if not existing["hooks"]:
                existing.pop("hooks", None)

        # Ensure every user gets a PreInvocation status-bar hook unless a custom PreInvocation hook is already registered.
        if statusbar_cmd:
            has_custom_preinv = False
            for grp_name, grp_val in existing.items():
                if grp_name in ("bridge-status", "bridge-guard") or not isinstance(grp_val, dict):
                    continue
                pre_inv_list = grp_val.get("PreInvocation")
                if isinstance(pre_inv_list, list) and pre_inv_list:
                    has_custom_preinv = True
                    break
            if not has_custom_preinv:
                existing["bridge-status"] = {
                    "PreInvocation": [
                        {
                            "type": "command",
                            "command": f"{statusbar_cmd} --hook",
                            "timeout": 3,
                        }
                    ]
                }

        guard_grp = existing.get("bridge-guard") if isinstance(existing.get("bridge-guard"), dict) else {}
        guard_grp["PreToolUse"] = [
            {
                "matcher": default_matcher,
                "hooks": [
                    {
                        "type": "command",
                        "command": guard_cmd,
                        "timeout": 10,
                    }
                ],
            }
        ]
        existing["bridge-guard"] = guard_grp
        hooks_file.parent.mkdir(parents=True, exist_ok=True)
        hooks_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        files_written.append(str(hooks_file))
        return

    hooks_section = existing.setdefault("hooks", {})
    if not isinstance(hooks_section, dict):
        hooks_section = {}
        existing["hooks"] = hooks_section

    pre_list = hooks_section.get("PreToolUse")
    if not isinstance(pre_list, list):
        pre_list = []

    has_brg_guard = not include_guard
    for group in (pre_list if include_guard else []):
        if not isinstance(group, dict):
            continue
        inner_hooks = group.get("hooks")
        if not isinstance(inner_hooks, list):
            continue
        for hk in inner_hooks:
            if not isinstance(hk, dict):
                continue
            cmd_str = str(hk.get("command") or "")
            if ("brg guard" in cmd_str or "bridge guard" in cmd_str) and "--post" not in cmd_str:
                hk["command"] = guard_cmd
                hk.setdefault("timeout", GUARD_HOOK_TIMEOUT_SECONDS)
                has_brg_guard = True

    if not has_brg_guard:
        pre_list.append(
            {
                "matcher": default_matcher,
                "hooks": [{"type": "command", "command": guard_cmd, "timeout": GUARD_HOOK_TIMEOUT_SECONDS}],
            }
        )
    if include_guard or pre_list:
        hooks_section["PreToolUse"] = pre_list

    if statusbar_cmd:
        ups_list = hooks_section.get("UserPromptSubmit")
        if not isinstance(ups_list, list):
            ups_list = []
        has_sb_hook = any(
            isinstance(grp, dict)
            and any(
                isinstance(hk, dict) and "status-bar" in str(hk.get("command") or "")
                for hk in (grp.get("hooks") or [])
            )
            for grp in ups_list
        )
        if not has_sb_hook:
            ups_list.append(
                {
                    "matcher": ".*",
                    "hooks": [{"type": "command", "command": f"{statusbar_cmd} --text"}],
                }
            )
        hooks_section["UserPromptSubmit"] = ups_list

    hooks_file.parent.mkdir(parents=True, exist_ok=True)
    hooks_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    files_written.append(str(hooks_file))


def _ensure_posttooluse_guard_hook(
    hooks_file: Path,
    post_guard_cmd: str,
    files_written: list[str],
    *,
    default_matcher: str = CLAUDE_POST_GUARD_MATCHER,
    antigravity_format: bool = False,
) -> None:
    """Register or update PostToolUse (and Antigravity PreInvocation fallback) inbound guard hooks idempotently."""
    existing: dict[str, Any] = {}
    if hooks_file.is_file():
        try:
            loaded = json.loads(hooks_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    if antigravity_format:
        if isinstance(existing.get("hooks"), dict):
            hooks_post = existing["hooks"].get("PostToolUse")
            if isinstance(hooks_post, list):
                kept_post = [
                    grp
                    for grp in hooks_post
                    if not any(
                        ("brg guard" in str(hk.get("command", "")) or "bridge guard" in str(hk.get("command", "")))
                        and "--post" in str(hk.get("command", ""))
                        for hk in (grp.get("hooks") or [])
                        if isinstance(hk, dict)
                    )
                ]
                if kept_post:
                    existing["hooks"]["PostToolUse"] = kept_post
                else:
                    existing["hooks"].pop("PostToolUse", None)
            if not existing["hooks"]:
                existing.pop("hooks", None)

        guard_grp = existing.get("bridge-guard") if isinstance(existing.get("bridge-guard"), dict) else {}
        guard_grp["PostToolUse"] = [
            {
                "matcher": default_matcher,
                "hooks": [
                    {
                        "type": "command",
                        "command": post_guard_cmd,
                        "timeout": 5,
                    }
                ],
            }
        ]
        guard_grp["PreInvocation"] = [
            {
                "type": "command",
                "command": post_guard_cmd,
                "timeout": 5,
            }
        ]
        existing["bridge-guard"] = guard_grp
        hooks_file.parent.mkdir(parents=True, exist_ok=True)
        hooks_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        files_written.append(str(hooks_file))
        return

    hooks_section = existing.setdefault("hooks", {})
    if not isinstance(hooks_section, dict):
        hooks_section = {}
        existing["hooks"] = hooks_section

    post_list = hooks_section.get("PostToolUse")
    if not isinstance(post_list, list):
        post_list = []

    has_post_guard = False
    for group in post_list:
        if not isinstance(group, dict):
            continue
        inner_hooks = group.get("hooks")
        if not isinstance(inner_hooks, list):
            continue
        for hk in inner_hooks:
            if not isinstance(hk, dict):
                continue
            cmd_str = str(hk.get("command") or "")
            if ("brg guard" in cmd_str or "bridge guard" in cmd_str) and "--post" in cmd_str:
                hk["command"] = post_guard_cmd
                hk.setdefault("timeout", GUARD_HOOK_TIMEOUT_SECONDS)
                has_post_guard = True

    if not has_post_guard:
        post_list.append(
            {
                "matcher": default_matcher,
                "hooks": [{"type": "command", "command": post_guard_cmd, "timeout": GUARD_HOOK_TIMEOUT_SECONDS}],
            }
        )
    hooks_section["PostToolUse"] = post_list

    hooks_file.parent.mkdir(parents=True, exist_ok=True)
    hooks_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    files_written.append(str(hooks_file))


def _ensure_claude_statusline(
    settings_path: Path,
    statusbar_cmd: str,
    files_written: list[str],
    report: dict[str, Any],
) -> None:
    """Configure Claude Code's native footer `statusLine` if unset or already Bridge-managed."""
    existing: dict[str, Any] = {}
    if settings_path.is_file():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    existing_sl = existing.get("statusLine")
    is_bridge_managed = (
        existing_sl is None
        or existing_sl == {}
        or (
            isinstance(existing_sl, dict)
            and "status-bar" in str(existing_sl.get("command") or "")
        )
    )
    if not is_bridge_managed:
        report["claudeStatusLine"] = "preserved_existing"
        return

    existing["statusLine"] = {
        "type": "command",
        "command": f"{statusbar_cmd} --statusline",
        "padding": 0,
    }
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(settings_path, existing)
    if str(settings_path) not in files_written:
        files_written.append(str(settings_path))
    report["claudeStatusLine"] = "configured"


def _setup_global_machine(
    home_dir: Path,
    files_written: list[str],
    *,
    target_filter: str = "all",
    api_key: str | None = None,
    api_url: str | None = None,
    report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Configure global Claude Code, Antigravity, Cursor, and Codex harnesses on the machine."""
    report = report if report is not None else {}
    brg_bin = home_dir / ".local" / "bin" / "brg"
    guard_cmd = f"{brg_bin} guard" if brg_bin.exists() else "brg guard"
    post_guard_cmd = f"{guard_cmd} --post"
    statusbar_cmd = f"{brg_bin} status-bar" if brg_bin.exists() else "brg status-bar"
    mcp_bin = home_dir / ".local" / "bin" / "bridge-mcp"
    mcp_cmd = str(mcp_bin) if mcp_bin.exists() else "bridge-mcp"

    if target_filter in ("all", "machine", "antigravity"):
        plugin_root = home_dir / ".gemini" / "config" / "plugins" / "bridge"
        plugin_root.mkdir(parents=True, exist_ok=True)

        plugin_src = _package_asset_path("plugin.json")
        if plugin_src and plugin_src.is_file():
            plugin_dest = plugin_root / "plugin.json"
            plugin_dest.write_text(plugin_src.read_text(encoding="utf-8"), encoding="utf-8")
            files_written.append(str(plugin_dest))

        hooks_src = _package_asset_path("hooks.json")
        if hooks_src and hooks_src.is_file():
            hooks_dest = plugin_root / "hooks" / "hooks.json"
            hooks_dest.parent.mkdir(parents=True, exist_ok=True)
            hooks_dest.write_text(hooks_src.read_text(encoding="utf-8"), encoding="utf-8")
            files_written.append(str(hooks_dest))

        _install_skill_bundle(plugin_root / "skills", files_written)
        _install_antigravity_rules(plugin_root, files_written)
        _ensure_pretooluse_guard_hook(
            home_dir / ".gemini" / "config" / "hooks.json",
            guard_cmd,
            files_written,
            default_matcher="run_command|write_to_file|write_file|replace_file_content|multi_replace_file_content|edit_file|multi_edit|MultiEdit|NotebookEdit|mcp_filesystem_write_file|mcp_filesystem_edit_file|mcp_filesystem_move_file",
            antigravity_format=True,
            statusbar_cmd=statusbar_cmd,
        )
        _ensure_posttooluse_guard_hook(
            home_dir / ".gemini" / "config" / "hooks.json",
            post_guard_cmd,
            files_written,
            default_matcher=ANTIGRAVITY_POST_GUARD_MATCHER,
            antigravity_format=True,
        )

        agy_mcp_path = home_dir / ".gemini" / "antigravity" / "mcp_config.json"
        if agy_mcp_path.parent.is_dir() or agy_mcp_path.is_file():
            agy_data: dict[str, Any] = {}
            if agy_mcp_path.is_file():
                try:
                    loaded = json.loads(agy_mcp_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        agy_data = loaded
                except Exception:
                    agy_data = {}
            servers = agy_data.setdefault("mcpServers", {})
            if isinstance(servers, dict):
                args_list: list[str] = []
                if api_url:
                    args_list.extend(["--url", api_url])
                servers["bridge_bridge-mcp"] = {"command": mcp_cmd, "args": args_list}
                agy_mcp_path.parent.mkdir(parents=True, exist_ok=True)
                agy_mcp_path.write_text(json.dumps(agy_data, indent=2) + "\n", encoding="utf-8")
                files_written.append(str(agy_mcp_path))

    if target_filter in ("all", "machine", "claude"):
        claude_settings = home_dir / ".claude" / "settings.json"
        if claude_bridge_plugin_enabled(claude_settings):
            # The Bridge plugin already registers the guard hooks and skills (CLI-11): drop
            # the copies earlier setup runs wrote, and keep only the status-bar hook it lacks.
            report["claudePlugin"] = "enabled"
            report["removedDuplicates"] = _remove_claude_setup_copies(home_dir, files_written)
            _ensure_pretooluse_guard_hook(
                claude_settings,
                guard_cmd,
                files_written,
                statusbar_cmd=statusbar_cmd,
                include_guard=False,
            )
        else:
            report["claudePlugin"] = "not_enabled"
            _install_skill_bundle(home_dir / ".claude" / "skills", files_written)
            _ensure_pretooluse_guard_hook(
                claude_settings,
                guard_cmd,
                files_written,
                default_matcher="Edit|Write|MultiEdit|Bash",
                statusbar_cmd=statusbar_cmd,
            )
            _ensure_posttooluse_guard_hook(
                claude_settings,
                post_guard_cmd,
                files_written,
                default_matcher=CLAUDE_POST_GUARD_MATCHER,
            )
        _ensure_claude_statusline(claude_settings, statusbar_cmd, files_written, report)

    if target_filter in ("all", "machine", "cursor"):
        _install_skill_bundle(home_dir / ".cursor" / "skills", files_written)
        cursor_mcp = home_dir / ".cursor" / "mcp.json"
        cursor_mcp.parent.mkdir(parents=True, exist_ok=True)
        existing_cursor: dict[str, Any] = {}
        if cursor_mcp.is_file():
            try:
                loaded = json.loads(cursor_mcp.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing_cursor = loaded
            except Exception:
                existing_cursor = {}
        existing_cursor.setdefault("mcpServers", {})["bridge"] = {"command": mcp_cmd, "args": []}
        cursor_mcp.write_text(json.dumps(existing_cursor, indent=2) + "\n", encoding="utf-8")
        files_written.append(str(cursor_mcp))

    if target_filter in ("all", "machine", "codex"):
        _install_skill_bundle(home_dir / ".agents" / "skills", files_written)
        codex_hooks = home_dir / ".codex" / "hooks.json"
        if codex_hooks.parent.is_dir() or codex_hooks.is_file():
            _ensure_pretooluse_guard_hook(
                codex_hooks,
                guard_cmd,
                files_written,
                default_matcher="Bash|Edit|Write",
            )
    return report


def handle_setup(
    args: Any,
    config: BridgeConfig,
    *,
    force_json: bool = False,
    stdout_stream: Any = None,
) -> int:
    """Prepare machine or workspace for Bridge (MCP server, SKILL.md bundle, and safety hooks)."""
    target = str(getattr(args, "target", "all") or "all").strip().lower()
    global_scope = bool(getattr(args, "global_scope", False)) or target in ("all", "machine")

    root = config.workspace_root
    home_override = config.env.get("HOME")
    home_dir = Path(home_override) if home_override else Path.home()

    files_written: list[str] = []
    setup_report: dict[str, Any] = {}

    mcp_entry = {
        "command": "bridge-mcp",
        "args": [],
    }

    if target in ("all", "machine"):
        _setup_global_machine(
            home_dir,
            files_written,
            target_filter="all",
            api_key=config.api_key,
            api_url=config.api_url,
            report=setup_report,
        )
    elif target == "claude":
        if global_scope:
            _setup_global_machine(
                home_dir,
                files_written,
                target_filter="claude",
                api_key=config.api_key,
                api_url=config.api_url,
                report=setup_report,
            )
        if claude_bridge_plugin_enabled(home_dir / ".claude" / "settings.json"):
            # The plugin already provides the MCP server and skills; a project copy would load
            # them twice. Existing project files are left alone (they may be committed for teammates).
            setup_report["claudePlugin"] = "enabled"
            setup_report["skippedProjectFiles"] = [str(root / ".mcp.json"), str(root / ".claude" / "skills")]
        else:
            mcp_path = root / ".mcp.json"
            existing = {}
            if mcp_path.is_file():
                try:
                    existing = json.loads(mcp_path.read_text(encoding="utf-8"))
                except Exception:
                    existing = {}
            existing.setdefault("mcpServers", {})["bridge"] = mcp_entry
            mcp_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
            files_written.append(str(mcp_path))

            _install_skill_bundle(root / ".claude" / "skills", files_written)

    elif target == "cursor":
        if global_scope:
            _setup_global_machine(
                home_dir,
                files_written,
                target_filter="cursor",
                api_key=config.api_key,
                api_url=config.api_url,
                report=setup_report,
            )
        cursor_mcp = root / ".cursor" / "mcp.json"
        cursor_mcp.parent.mkdir(parents=True, exist_ok=True)
        existing = {}
        if cursor_mcp.is_file():
            try:
                existing = json.loads(cursor_mcp.read_text(encoding="utf-8"))
            except Exception:
                existing = {}
        existing.setdefault("mcpServers", {})["bridge"] = mcp_entry
        cursor_mcp.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        files_written.append(str(cursor_mcp))
        _install_skill_bundle(root / ".cursor" / "skills", files_written)

    elif target == "antigravity":
        if global_scope:
            _setup_global_machine(
                home_dir,
                files_written,
                target_filter="antigravity",
                api_key=config.api_key,
                api_url=config.api_url,
                report=setup_report,
            )
        _install_skill_bundle(root / ".agent" / "skills", files_written)

        gemini_settings = root / ".gemini" / "settings.json"
        gemini_settings.parent.mkdir(parents=True, exist_ok=True)
        existing = {}
        if gemini_settings.is_file():
            try:
                existing = json.loads(gemini_settings.read_text(encoding="utf-8"))
            except Exception:
                existing = {}
        existing.setdefault("mcpServers", {})["bridge"] = mcp_entry
        gemini_settings.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        files_written.append(str(gemini_settings))

    elif target == "codex":
        if global_scope:
            _setup_global_machine(
                home_dir,
                files_written,
                target_filter="codex",
                api_key=config.api_key,
                api_url=config.api_url,
                report=setup_report,
            )
        _install_skill_bundle(root / ".agents" / "skills", files_written)

    elif target == "git-hooks":
        hooks_dir = root / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)

        prep_hook = hooks_dir / "prepare-commit-msg"
        prep_script = (
            "#!/usr/bin/env sh\n"
            "# Bridge prepare-commit-msg hook: appends Bridge-Task trailer when branch is bound\n"
            'COMMIT_MSG_FILE="$1"\n'
            'if [ -f ".bridge/state.json" ] && command -v python3 >/dev/null 2>&1; then\n'
            '  TASK_ID=$(python3 -c \'import json, subprocess; '
            'b=subprocess.run(["git","rev-parse","--abbrev-ref","HEAD"],capture_output=True,text=True,errors="replace").stdout.strip(); '
            's=json.load(open(".bridge/state.json")); '
            'print(s.get("branches",{}).get(b,{}).get("taskId") or "")\' 2>/dev/null)\n'
            '  if [ -n "$TASK_ID" ] && ! grep -q "Bridge-Task: $TASK_ID" "$COMMIT_MSG_FILE"; then\n'
            '    printf "\\nBridge-Task: %s\\n" "$TASK_ID" >> "$COMMIT_MSG_FILE"\n'
            "  fi\n"
            "fi\n"
        )
        prep_hook.write_text(prep_script, encoding="utf-8")
        os.chmod(prep_hook, os.stat(prep_hook).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        files_written.append(str(prep_hook))

        post_hook = hooks_dir / "post-commit"
        post_script = (
            "#!/usr/bin/env sh\n"
            "# Bridge post-commit hook: prints live WORK/LOCAL status-bar and logs commit signal ONLY in bound WORK repos\n"
            "if command -v brg >/dev/null 2>&1; then\n"
            '  STATUS_BAR=$(brg status-bar --text 2>/dev/null)\n'
            '  if [ -n "$STATUS_BAR" ]; then\n'
            '    printf "%s\\n" "$STATUS_BAR"\n'
            "  fi\n"
            '  if [ -f ".bridge/bridge.json" ] || [ -f ".bridge/config.json" ] || [ -f ".bridge.json" ] || [ -f ".workspace-project.json" ]; then\n'
            '    MSG=$(git log -1 --pretty=%s 2>/dev/null)\n'
            '    SHA=$(git rev-parse HEAD 2>/dev/null)\n'
            '    brg seam win "$MSG" --commit "$SHA" >/dev/null 2>&1 || true\n'
            "  fi\n"
            "fi\n"
        )
        post_hook.write_text(post_script, encoding="utf-8")
        os.chmod(post_hook, os.stat(post_hook).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        files_written.append(str(post_hook))
    else:
        emit_output(
            {
                "ok": False,
                "error": "INVALID_SETUP_TARGET",
                "message": f"Unsupported setup target '{target}'. Choose from: all, machine, claude, cursor, antigravity, codex, git-hooks.",
            },
            f"Error: Unsupported setup target '{target}'.",
            force_json=force_json,
            stdout_stream=stdout_stream,
        )
        return EXIT_ERROR

    payload = {
        "ok": True,
        "target": target,
        "globalScope": global_scope,
        "filesWritten": files_written,
        **setup_report,
    }
    plugin_note = (
        [
            "  Claude Code: the Bridge plugin is enabled, so its hooks and skills come from the plugin;"
            f" removed {len(setup_report.get('removedDuplicates') or [])} copies an earlier setup wrote."
        ]
        if setup_report.get("claudePlugin") == "enabled"
        else []
    )
    human_lines = [
        f"Configured Bridge integration for '{target}' (global={global_scope}):",
        *plugin_note,
        f"  Files configured ({len(files_written)}):",
        *[f"    - {fp}" for fp in files_written[:15]],
        *(
            [f"    ... and {len(files_written) - 15} more files"]
            if len(files_written) > 15
            else []
        ),
    ]
    emit_output(
        payload,
        human_lines,
        force_json=force_json,
        stdout_stream=stdout_stream,
    )
    return EXIT_OK

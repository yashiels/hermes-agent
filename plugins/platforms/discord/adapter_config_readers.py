"""config.yaml readers for the Discord adapter: DM role-auth guild opt-in, button-view timeout and
exec-approval admin gate.

Re-exported from ``plugins.platforms.discord.adapter`` (callers and tests import them there).
"""
from typing import Any, Optional

from agent.deadline import MAX_SAFE_TIMEOUT_S
from gateway.platforms._shared import extra_or_secret


def _read_dm_role_auth_guild() -> Optional[int]:
    """Return the guild ID opted-in for DM role-based auth, or None (secure default). Read from
    config.yaml ``discord.dm_role_auth_guild`` only (behavioral, not a secret); int or numeric string."""
    try:
        from hermes_cli.config import read_raw_config
        cfg = read_raw_config() or {}
        discord_cfg = cfg.get("discord", {}) or {}
        raw = discord_cfg.get("dm_role_auth_guild")
    except Exception:
        return None
    if raw is None or raw == "":
        return None
    try:
        guild_id = int(raw)
    except (TypeError, ValueError):
        return None
    return guild_id if guild_id > 0 else None


# All Discord prompt views share this setting; command approval waits have their own timeout.
_DISCORD_PROMPT_TIMEOUT_DEFAULT = 300
_DISCORD_PROMPT_TIMEOUT_MIN = 30
_DISCORD_PROMPT_TIMEOUT_MAX = int(MAX_SAFE_TIMEOUT_S)


def _read_discord_prompt_timeout() -> int:
    """Timeout (seconds) for Discord button views from ``approvals.discord_prompt_timeout``
    (default 300), clamped to [MIN, MAX] to keep their UI lifetime bounded."""
    raw: Any = None
    try:
        from hermes_cli.config import read_raw_config
        cfg = read_raw_config() or {}
        approvals_cfg = cfg.get("approvals", {}) or {}
        raw = approvals_cfg.get("discord_prompt_timeout")
    except Exception:
        return _DISCORD_PROMPT_TIMEOUT_DEFAULT
    if raw is None or raw == "":
        return _DISCORD_PROMPT_TIMEOUT_DEFAULT
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        return _DISCORD_PROMPT_TIMEOUT_DEFAULT
    if seconds < _DISCORD_PROMPT_TIMEOUT_MIN:
        return _DISCORD_PROMPT_TIMEOUT_MIN
    if seconds > _DISCORD_PROMPT_TIMEOUT_MAX:
        return _DISCORD_PROMPT_TIMEOUT_MAX
    return seconds


def _resolve_exec_approval_admin_gate(config_extra: Optional[dict]) -> tuple[bool, set]:
    """Resolve the exec-approval admin gate from ``extra``; returns ``(require_admin, admin_user_ids)``.
    Default OFF (user-scope buttons). When ``require_admin_for_exec_approval`` is true only
    ``allow_admin_from`` ids may click; on with no admins -> ``(True, set())`` (fail closed, log once).
    """
    extra = config_extra if isinstance(config_extra, dict) else {}
    raw_toggle = extra.get("require_admin_for_exec_approval", False)
    require_admin = str(raw_toggle).strip().lower() in {"true", "1", "yes"}
    if not require_admin:
        return (False, set())
    try:
        from gateway.slash_access import _coerce_id_list
        admin_ids = set(_coerce_id_list(extra.get("allow_admin_from")))
    except Exception:
        admin_ids = set()
    return (True, admin_ids)


def mention_flags(extra: Optional[dict]) -> dict[str, bool]:
    configured = (extra or {}).get("allow_mentions")
    configured = configured if isinstance(configured, dict) else {}

    def _b(name: str, key: str, default: bool) -> bool:
        # Explicit (scoped) env → this profile's YAML → safe default; a scoped miss never reads
        # another profile's bridged env, and an explicit ``=false`` beats ``everyone: true``.
        raw = extra_or_secret(configured, key, name, None)
        if raw is None:
            return default
        return raw if isinstance(raw, bool) else str(raw).strip().lower() in {"true", "1", "yes", "on"}

    return {
        "everyone": _b("DISCORD_ALLOW_MENTION_EVERYONE", "everyone", False),
        "roles": _b("DISCORD_ALLOW_MENTION_ROLES", "roles", False),
        "users": _b("DISCORD_ALLOW_MENTION_USERS", "users", True),
        "replied_user": _b("DISCORD_ALLOW_MENTION_REPLIED_USER", "replied_user", True),
    }


def standalone_mentions(extra: Optional[dict]) -> dict[str, Any]:
    flags = mention_flags(extra)
    mentions: dict[str, Any] = {"parse": [key for key in ("everyone", "users", "roles") if flags[key]]}
    if flags["replied_user"]:
        mentions["replied_user"] = True
    return mentions


def status_card_flags(discord_config: dict) -> dict:
    extra = discord_config.get("extra")
    nested = extra if isinstance(extra, dict) else {}
    return {
        key: discord_config.get(key, nested.get(key))
        for key in ("native_task_cards", "reaction_controls", "context_menus")
        if key in discord_config or key in nested
    }

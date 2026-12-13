"""The Discord exec-approval card's button view.

Built by ``build_exec_approval_view`` from ``adapter._define_discord_view_classes``, because discord.py can
be installed lazily after the adapter module is imported.
"""
import asyncio
import logging
from typing import Any, Optional

from agent.i18n import t
from gateway.platforms.base import ExecApprovalPrompt, SendResult
from plugins.platforms.discord.adapter_config_readers import _read_discord_prompt_timeout, _resolve_exec_approval_admin_gate

logger = logging.getLogger(__name__)


_APPROVAL_STYLE = {
    "once": ("platform.discord.approval.resolved_once", "green"),
    "session": ("platform.discord.approval.resolved_session", "blue"),
    "always": ("platform.discord.approval.resolved_always", "purple"),
    "deny": ("platform.discord.approval.resolved_deny", "red"),
}


def approval_style(discord, choice: str) -> tuple[str, Any]:
    label, color = _APPROVAL_STYLE.get(choice, _APPROVAL_STYLE["deny"])
    return label, getattr(discord.Color, color)()


def approval_resolution_appearance(discord, choice: str, actor: str) -> tuple[Any, str]:
    label, color = approval_style(discord, choice)
    return color, t("platform.discord.approval.by_user", label=t(label), user=actor)


def build_exec_approval_view(discord, base, *, unauthorized):
    """Return the ``ExecApprovalView`` class on ``base`` (the adapter's shared ``_HermesView``)."""
    class ExecApprovalView(base):
        """Allow Once / Allow Session / Always Allow / Deny buttons for a dangerous command.
        Clicks call ``resolve_gateway_approval()`` — the same mechanism as the text ``/approve`` flow."""

        def __init__(
            self, session_key: str, allowed_user_ids: set, allowed_role_ids: Optional[set] = None,
            require_admin: bool = False, admin_user_ids: Optional[set] = None,
            allow_permanent: bool = True, allow_session: bool = True, smart_denied: bool = False,
            request_id: Optional[str] = None, allow_once: bool = True, approval_extra: Optional[dict] = None,
            approval_state_callback=None, lock_registry=None,
        ):
            super().__init__(allowed_user_ids, allowed_role_ids, timeout=_read_discord_prompt_timeout())
            self.session_key = session_key
            self.request_id = request_id
            self.approval_state_callback = approval_state_callback
            self._lock_registry = lock_registry
            self._click_lock = asyncio.Lock()
            self.pending_retire: Optional[str] = None  # settle reason that arrived before the card was sent
            self._backend_settled = False
            self._retire_lock = asyncio.Lock()
            self.require_admin = require_admin
            self.admin_user_ids = {str(a).strip() for a in (admin_user_ids or set()) if str(a).strip()}
            # The platform block: its admins answer any approval even with require_admin off (approval_actor).
            self.approval_extra = approval_extra
            self._localize_buttons(
                allow_once="gateway.exec_approval.action_once", allow_session="gateway.exec_approval.action_session",
                allow_always="gateway.exec_approval.action_always", deny="gateway.exec_approval.action_deny")
            if smart_denied or not allow_session:
                self.remove_item(self.allow_session)
                self.remove_item(self.allow_always)
            elif not allow_permanent:
                self.remove_item(self.allow_always)
            if not allow_once:  # Deny-only card: the command could not be shown in full
                self.remove_item(self.allow_once)

        def _check_auth(self, interaction: discord.Interaction) -> bool:
            """Base admission always required; with ``require_admin`` the clicker must
            also be an admin. Fails closed (logged once) when no admins are configured."""
            if not super()._check_auth(interaction):
                return False
            if not self.require_admin:
                return True
            user = getattr(interaction, "user", None)
            try:
                uid = str(getattr(user, "id", "") or "")
            except Exception:
                uid = ""
            if uid and uid in self.admin_user_ids:
                return True
            if not self.admin_user_ids:
                logger.warning(
                    "[Discord] require_admin_for_exec_approval is enabled but "
                    "no admins are configured (allow_admin_from is empty) — "
                    "exec approval buttons are disabled for everyone. Add "
                    "admin user IDs under the discord platform's "
                    "allow_admin_from, or disable the toggle."
                )
            return False

        async def _restore_status_card(self):
            if self.approval_state_callback is not None:
                await self.approval_state_callback()

        async def on_timeout(self):
            try:
                await self.retire("timeout", backend_settled=False)
            finally:
                await self._restore_status_card()

        async def retire(self, reason="resolved", *, backend_settled=True):
            """Disable a card when its particular backend request is no longer pending."""
            self.stop()
            # A UI timeout can precede a text answer. Serialize their edits, and
            # never let a queued UI timeout overwrite a backend settlement.
            async with self._retire_lock:
                if self._backend_settled:
                    return
                self._backend_settled = backend_settled
                self.resolved = True
                self._disable_all()
                footer = t({
                    "resolved": "platform.discord.approval.already_resolved",
                    "timeout": "platform.discord.prompt.expired_footer",
                    "gone": "platform.discord.approval.no_longer_pending",
                }.get(reason, "platform.discord.slash_confirm.resolved_cancel"))
                # The timeout notice edits only the content, so it never restores the controls.
                await self._expire_embed(footer, keep_controls=False)
                await self._restore_status_card()

        async def _resolve(self, interaction: discord.Interaction, choice: str, color=None, label_key=None):
            message = getattr(interaction, "message", None) or self._message
            message_id = getattr(message, "id", None)
            lock = (self._lock_registry.lock_for(message_id)
                    if self._lock_registry is not None and message_id is not None else self._click_lock)
            if label_key is None:
                label_key, default_color = approval_style(discord, choice)
                if color is None:
                    color = default_color
            async with lock:
                await self._resolve_locked(interaction, choice, color, label_key)
                if self.resolved and self._lock_registry is not None and message_id is not None:
                    self._lock_registry.discard(message_id)

        async def _resolve_locked(self, interaction: discord.Interaction, choice: str, color: discord.Color, label_key: str):
            """Resolve the approval via the gateway approval queue and update the embed."""
            if not await self._gate(
                interaction, resolved_msg=t("platform.discord.approval.already_resolved"),
                unauth_msg=unauthorized(),
            ):
                return
            from gateway.approval_actor import approval_refusal, refusal_text
            # Admins of the approval's own chat scope (``extra``), as ``/approve``: never the DM-only
            # ``admin_user_ids``, which stays this view's own require_admin click gate.
            if requester := approval_refusal(self.session_key, getattr(interaction.user, "id", ""),
                                             extra=self.approval_extra or {}, request_id=self.request_id, choice=choice):
                return await interaction.response.send_message(refusal_text(requester), ephemeral=True)
            label = t(label_key)
            self.resolved = True
            self._backend_settled = True
            # Unblock the waiting agent thread FIRST. A click after the approval
            # wait timed out (count == 0) must not claim "Approved".
            try:
                from approval.gate import resolve_gateway_approval_card
                count = resolve_gateway_approval_card(
                    self.session_key, choice, self.request_id, actor_id=getattr(interaction.user, "id", ""),
                    extra=self.approval_extra or {})
                logger.info(
                    "Discord button resolved %d approval(s) for session %s (choice=%s, user=%s)",
                    count, self.session_key, choice, getattr(interaction.user, "id", "?"),
                )
            except Exception as exc:
                logger.error("Failed to resolve gateway approval from button: %s", exc, exc_info=True)
                # Nothing was recorded and the request may still be pending: tell only the clicker
                # and keep the card live for a retry. A later click, the request's observer, or
                # (with no request id) the view timeout does the final edit.
                self.resolved = False
                self._backend_settled = False
                await interaction.response.send_message(
                    t("platform.discord.approval.click_failed"), ephemeral=True)
                return
            if not count:
                self._backend_settled = False
                if self.request_id:
                    # The request already settled through another path, whose observer owns this
                    # card; editing it here too could land last and hide the real outcome.
                    await interaction.response.send_message(
                        t("platform.discord.approval.no_longer_pending"), ephemeral=True)
                    return
                color = discord.Color.dark_grey()
                label = t("platform.discord.approval.expired")
            try:
                await self._finalize_embed(
                    interaction, color,
                    t("platform.discord.approval.by_user", label=label, user=interaction.user.display_name) if count else label)
            except Exception:
                if count:
                    # The answer is recorded but this click's edit failed, and the observer skips cards
                    # whose click owns the edit: stamp the card through its message instead.
                    self._backend_settled = False
                    await self.retire("resolved")
                raise
            finally:
                await self._restore_status_card()

        # Decorator labels are placeholders; ``_localize_buttons`` in __init__ sets the real text.
        @discord.ui.button(label="Allow Once", style=discord.ButtonStyle.green)
        async def allow_once(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._resolve(interaction, "once", discord.Color.green(), "platform.discord.approval.resolved_once")

        @discord.ui.button(label="Allow Session", style=discord.ButtonStyle.grey)
        async def allow_session(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._resolve(interaction, "session", discord.Color.blue(), "platform.discord.approval.resolved_session")

        @discord.ui.button(label="Always Allow", style=discord.ButtonStyle.blurple)
        async def allow_always(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._resolve(interaction, "always", discord.Color.purple(), "platform.discord.approval.resolved_always")

        @discord.ui.button(label="Deny", style=discord.ButtonStyle.red)
        async def deny(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self._resolve(interaction, "deny", discord.Color.red(), "platform.discord.approval.resolved_deny")

    return ExecApprovalView


async def send_exec_approval_prompt(self, prompt: ExecApprovalPrompt, view_type, discord) -> SendResult:
    """Send an approval with content as its canonical payload and an embed for state."""
    from plugins.platforms.discord.adapter import _DISCORD_EMBED_TITLE_LIMIT, _truncate_discord_component_text

    await self._set_status_card_approval(prompt.metadata, True)

    async def restore_running() -> None:
        await self._set_status_card_approval(prompt.metadata, False)

    require_admin, admin_user_ids = _resolve_exec_approval_admin_gate(getattr(self.config, "extra", None))
    choices = set(prompt.choices)
    view = view_type(
        session_key=prompt.session_key, allowed_user_ids=self._allowed_user_ids,
        allowed_role_ids=self._allowed_role_ids, require_admin=require_admin,
        admin_user_ids=admin_user_ids, allow_permanent="always" in choices,
        allow_session="session" in choices, smart_denied=prompt.smart_denied,
        request_id=prompt.request_id, allow_once="once" in choices, approval_extra=getattr(self.config, "extra", None),
        approval_state_callback=restore_running,
        lock_registry=self._reaction_registry if self.reaction_controls_enabled() else None,
    )
    # Observe BEFORE sending, so a request that settles while the card is in flight still
    # reports its real reason; ``pending_retire`` holds it until the card exists.
    if view.request_id and not self._observe_exec_approval_settle(prompt.session_key, view):
        view.pending_retire = "gone"  # already gone: how it ended is unknown

    def _build(_channel):
        content = prompt.text
        mention_content = self._approval_mention_content()
        if mention_content:
            content = f"{mention_content}\n{content}"
        embed = discord.Embed(
            title=_truncate_discord_component_text(f"⚠️ {t('gateway.exec_approval.header')}", _DISCORD_EMBED_TITLE_LIMIT),
            color=discord.Color.orange(),
        )
        send_kwargs: dict[str, Any] = {"content": content, "embed": embed, "view": view}
        if mention_content:
            allowed_mentions_cls = getattr(discord, "AllowedMentions", None)
            if allowed_mentions_cls is not None:
                send_kwargs["allowed_mentions"] = allowed_mentions_cls(
                    users=True, roles=False, everyone=False, replied_user=False,
                )
        return send_kwargs, view
    result = await self._send_prompt(prompt.chat_id, prompt.metadata, _build)
    if not result.success:
        await restore_running()
    else:
        await self._register_approval_reactions(prompt.session_key, result.message_id, view)
    if result.success and view.pending_retire:
        await view.retire(view.pending_retire)
    return result

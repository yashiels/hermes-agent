from __future__ import annotations

from typing import TYPE_CHECKING

import asyncio
import inspect
import logging
from typing import Any, Optional

from gateway.platforms.event import MessageEvent

if TYPE_CHECKING:
    from gateway.platforms.base import BasePlatformAdapter


logger = logging.getLogger("gateway.platforms.base")


def run_metadata(metadata: Optional[dict], token: object) -> Optional[dict]:
    if not isinstance(token, dict):
        return metadata
    return {**(metadata or {}), "hermes_run": dict(token)}


def turn_outcome(current: bool, result: dict) -> str:
    if not current or result.get("interrupted"):
        return "interrupted"
    return "failed" if result.get("failed") else "done"


class PlatformRunControlsMixin:
    async def _finish_card_with_deadline(self: BasePlatformAdapter, *args: Any) -> None:
        try:
            await asyncio.wait_for(self._run_gateway_turn_end_hooks(*args), timeout=5.0)
        except Exception:
            logger.warning("[%s] Turn-end card hook failed or timed out", self.name, exc_info=True)

    def _start_card_hook_task(self: BasePlatformAdapter, *args: Any) -> asyncio.Task:
        task = asyncio.create_task(self._finish_card_with_deadline(*args))
        self._card_hook_task_set().add(task)
        task.add_done_callback(self._card_hook_done)
        return task

    def _card_hook_task_set(self: BasePlatformAdapter) -> set[asyncio.Task]:
        tasks = getattr(self, "_card_hook_tasks", None)
        if tasks is None:
            self._card_hook_tasks = tasks = set()
        return tasks

    def _card_hook_done(self: BasePlatformAdapter, task: asyncio.Task) -> None:
        self._card_hook_task_set().discard(task)
        if not task.cancelled():
            task.exception()

    async def _cancel_card_hook_tasks(self: BasePlatformAdapter) -> None:
        tasks = list(self._card_hook_task_set())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_gateway_turn_end_hooks(
        self: BasePlatformAdapter, event: MessageEvent, session_key: str, interrupt_event: asyncio.Event,
        metadata: Optional[dict[str, Any]], delivery_attempted: bool, delivery_succeeded: bool,
    ) -> None:
        from gateway.platforms.base import _reply_anchor_for_event
        hermes_run = getattr(event, "_hermes_run", None)
        if not isinstance(hermes_run, dict) or not self._gateway_run_controls_enabled(self):
            return
        from gateway.session_run_lifecycle import claim_run
        if not claim_run(event):
            return
        hook_metadata = run_metadata(metadata, hermes_run)
        preliminary = getattr(event, "_hermes_turn_outcome", "failed")
        outcome = (
            "done"
            if preliminary == "done" and delivery_attempted and delivery_succeeded
            else "interrupted"
            if interrupt_event.is_set() or preliminary == "interrupted"
            else "failed"
            if preliminary == "failed" or (delivery_attempted and not delivery_succeeded)
            else "done"
        )
        finalize = getattr(self, "finalize_native_task_card", None)
        if callable(finalize):
            try:
                result = finalize(
                    event.source.chat_id, outcome=outcome,
                    reply_to=_reply_anchor_for_event(event), metadata=hook_metadata,
                )
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.warning("[%s] Native task-card finalization failed", self.name, exc_info=True)
        turn_end = getattr(self, "on_turn_end", None)
        if callable(turn_end):
            try:
                result = turn_end(event.source.chat_id, metadata=hook_metadata, outcome=outcome)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.warning("[%s] Turn-end hook failed", self.name, exc_info=True)


    @staticmethod
    def _gateway_run_controls_enabled(adapter: Any) -> bool:
        enabled = getattr(adapter, "gateway_run_controls_enabled", None)
        if not callable(enabled):
            return False
        try:
            return enabled() is True
        except Exception:
            logger.warning("Adapter run-control capability check failed", exc_info=True)
            return False


    async def _release_turn_marker(self: BasePlatformAdapter, event: MessageEvent) -> None:
        """Clear the crash marker handed to this delivery lifecycle only once the final reply is ledgered or
        nothing more is owed (no kill leaves a persisted reply with neither), then wake the drain. Idempotent."""
        if (getattr(event, "_turn_marker_handoff", False) and getattr(event, "_gateway_active_turn_token", None)
                and self.gateway_runner is not None):
            await self.gateway_runner._clear_durable_active_turn(event)
        getattr(event, "_gateway_marker_released", asyncio.Event()).set()

    async def _notify_turn_error(self: BasePlatformAdapter, event: MessageEvent, e: BaseException) -> Optional[dict]:
        """Tell the user a turn failed rather than leaving radio silence (last resort:
        a failing notice is logged, never raised). Returns the thread metadata used."""
        from gateway.platforms.base import _thread_metadata_for_event, diagnostic_wake_muted, t
        _thread_metadata = None
        try:
            _thread_metadata = _thread_metadata_for_event(event)
            # Only the policy reads bind the routed profile; the send stays in the launch scope
            # as before, so delivery bookkeeping keeps landing where boot-time recovery reads it.
            with self._media_delivery_scope(event.source):
                content = None if diagnostic_wake_muted(event) else self.warning_text(
                    t("gateway.errors.generic_failed"),  # raw exception text can carry credentials (logged above)
                    t("gateway.notify.turn_error"),
                    logical_platform=event.source.platform, chat_id=event.source.chat_id, metadata=_thread_metadata)
            if content is None:
                return _thread_metadata
            await self.send(chat_id=event.source.chat_id, content=content, metadata=_thread_metadata)
        except Exception as notify_err:
            logger.error(
                "[%s] Failed to send error notification to user: %s", self.name, notify_err, exc_info=True)
        return _thread_metadata

    async def _fire_post_delivery_callback(self: BasePlatformAdapter, session_key: str, generation: int | None) -> None:
        """Run the turn's post-delivery slot; ``generation`` is read as its handler returns (#100061)."""
        from gateway.platforms.base import _POST_DELIVERY_CALLBACK_TIMEOUT_SECONDS
        from gateway.platforms.base_post_delivery import run_post_delivery_callback
        await run_post_delivery_callback(self.pop_post_delivery_callback(
            session_key, generation=generation), _POST_DELIVERY_CALLBACK_TIMEOUT_SECONDS)

"""Core component base class: injects bot/userbot/db/config and provides shared helpers."""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from telethon import TelegramClient, errors

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from core.userbot_manager import UserBotManager

from core.rate_limiter import RateLimiter
from core.runtime_context import build_forward_runtime
from db.database import Database
from db import models


class SyncComponentBase:
    """Lightweight base class: holds bot/userbot/db/config/rl without creating a Forwarder."""

    def __init__(
        self,
        bot: TelegramClient,
        userbot: TelegramClient,
        db: Database,
        config: dict,
        userbot_manager: UserBotManager | None = None,
    ) -> None:
        self.bot = bot
        self.userbot = userbot
        self.db = db
        self.config = config
        self.userbot_manager = userbot_manager
        self.rl = RateLimiter(config)
        self._cancel_flags: dict[int, bool] = {}

    async def get_active_userbot(
        self, source_chat_id: int, userbot: TelegramClient | None = None
    ) -> TelegramClient:
        """Get the UserBot client applicable for this source_chat_id."""
        if userbot:
            return userbot
        if self.userbot_manager:
            client, _ = await self.userbot_manager.resolve_accessible_userbot(source_chat_id)
            if client:
                return client
        return self.userbot

    def cancel(self, task_id: int) -> None:
        self._cancel_flags[task_id] = True

    async def _notify(
        self,
        notify_chat_id: int | None,
        notify_topic_id: int | None,
        notify_reply_to_msg_id: int | None,
        text: str,
    ):
        if not notify_chat_id:
            return None
        reply_to = notify_reply_to_msg_id if notify_reply_to_msg_id else notify_topic_id
        return await self.bot.send_message(
            notify_chat_id,
            text,
            reply_to=reply_to if reply_to else None,
        )

    async def _upsert_progress(
        self,
        progress_msg,
        notify_chat_id: int | None,
        notify_topic_id: int | None,
        notify_reply_to_msg_id: int | None,
        text: str,
    ):
        """Edit an existing progress message in-place, or send a new one if none exists."""
        if not notify_chat_id:
            return None
        if progress_msg is not None:
            try:
                return await progress_msg.edit(text)
            except errors.MessageNotModifiedError:
                return progress_msg
            except Exception:
                pass
        return await self._notify(
            notify_chat_id, notify_topic_id, notify_reply_to_msg_id, text
        )

    @staticmethod
    def _build_progress_bar(done: int, total: int, width: int = 12) -> str:
        """Render a compact text progress bar like '[██████░░░░░░] 50.0%'."""
        if total <= 0:
            return f"[{'░' * width}] 0.0%"
        ratio = max(0.0, min(1.0, done / total))
        filled = int(round(ratio * width))
        bar = "█" * filled + "░" * (width - filled)
        return f"[{bar}] {ratio * 100:.1f}%"

    @staticmethod
    def _format_duration(seconds: float) -> str:
        """Format a duration in seconds as e.g. '1h 23m 45s' or '45s'."""
        total_secs = max(0, int(round(seconds)))
        hours, rem = divmod(total_secs, 3600)
        minutes, secs = divmod(rem, 60)
        if hours > 0:
            return f"{hours}h {minutes}m {secs}s"
        if minutes > 0:
            return f"{minutes}m {secs}s"
        return f"{secs}s"

    @staticmethod
    def _estimate_eta_seconds(done: int, total: int, elapsed: float) -> float | None:
        """Estimate remaining seconds from current throughput."""
        if done <= 0 or total <= done or elapsed <= 0:
            return None
        rate = done / elapsed
        if rate <= 0:
            return None
        return (total - done) / rate

    @staticmethod
    def _ensure_supergroup_id(chat_id: int) -> int:
        """Ensure chat_id is a -100-prefixed supergroup/channel ID (required by Takeout)."""
        n = abs(chat_id)
        if n > 10**12:
            return -int(str(n)) if chat_id > 0 else chat_id
        return int(f"-100{n}")

    @staticmethod
    def _log_forward_result(
        logger: logging.Logger,
        task_type: str,
        task_id: int,
        unit_kind: str,
        source_ids: list[int],
        target_ids: list[int],
        restricted: bool = False,
    ) -> None:
        """Log forwarding results consistently for each message/album."""
        tag = " [Restricted:Takeout]" if restricted else ""
        if unit_kind == "album":
            if target_ids:
                logger.info(
                    "%s #%s album=%s%s forwarded -> target_msgs=%s",
                    task_type, task_id, source_ids, tag, target_ids,
                )
            else:
                logger.info(
                    "%s #%s album=%s%s forward failed",
                    task_type, task_id, source_ids, tag,
                )
        else:
            src = source_ids[0] if source_ids else "?"
            if target_ids:
                logger.info(
                    "%s #%s msg=%s%s forwarded -> target_msg=%s",
                    task_type, task_id, src, tag, target_ids[0],
                )
            else:
                logger.info(
                    "%s #%s msg=%s%s forward failed",
                    task_type, task_id, src, tag,
                )

    async def _handle_collect_error(
        self,
        task_id: int,
        error: Exception,
        notify: Callable[[str], Awaitable[None]],
    ) -> bool:
        """Handle common errors during message collection; returns True if handled."""
        if isinstance(error, (errors.ChannelPrivateError, errors.ChatAdminRequiredError)):
            await models.update_task_status(self.db, task_id, "failed")
            await notify(f"❌ Task #{task_id} failed: source inaccessible ({type(error).__name__})")
            return True
        if isinstance(error, ValueError) and "input entity" in str(error):
            await models.update_task_status(self.db, task_id, "failed")
            await notify(f"❌ Task #{task_id} failed: UserBot has not joined this private channel/group")
            return True
        return False


class ForwardingComponent(SyncComponentBase):
    """Component base class with Forwarder, used by Syncer / Monitor."""

    def __init__(
        self,
        bot: TelegramClient,
        userbot: TelegramClient,
        db: Database,
        config: dict,
        userbot_manager: UserBotManager | None = None,
    ) -> None:
        super().__init__(bot, userbot, db, config, userbot_manager=userbot_manager)
        runtime = build_forward_runtime(bot, userbot, config)
        self.rl = runtime.rl
        self.forwarder = runtime.forwarder

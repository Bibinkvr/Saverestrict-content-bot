"""Real-time monitor: listen for new messages from source and forward to target."""
import asyncio
import logging

from telethon import TelegramClient, events, errors
from telethon.tl.types import MessageService

from core.base_component import ForwardingComponent
from core.message_logic import is_album_candidate, is_allowed_media_type
from db.database import Database
from db import models

logger = logging.getLogger("tg_forward_bot.monitor")


class MonitorManager(ForwardingComponent):
    def __init__(self, bot: TelegramClient, userbot: TelegramClient,
                 db: Database, config: dict,
                 userbot_manager=None):
        super().__init__(bot, userbot, db, config, userbot_manager=userbot_manager)
        self._handlers: dict[int, tuple[callable, TelegramClient]] = {}
        self._album_buffers: dict[tuple[int, int], dict] = {}

    def _new_album_buffer(self, source_chat_id: int, target_chat_id: int,
                          mode: str, target_topic_id: int | None,
                          userbot: TelegramClient | None = None) -> dict:
        return {
            "msgs": [],
            "flush_task": None,
            "source_chat_id": source_chat_id,
            "target_chat_id": target_chat_id,
            "mode": mode,
            "target_topic_id": target_topic_id,
            "userbot": userbot,
        }

    @staticmethod
    def _match_source_topic(message, source_topic_id: int | None) -> bool:
        """Check whether the message belongs to the specified source topic.

        General topic (id=1) special handling: in the Telegram API, messages in the
        General topic do not carry a reply_to pointing to topic 1 (same as regular
        group messages). So any message not belonging to another topic belongs to General.
        """
        if not source_topic_id:
            return True
        reply_to = getattr(message, "reply_to", None)
        if source_topic_id == 1:
            # General topic: no reply_to, or reply_to does not point to another topic
            if not reply_to:
                return True
            top_id = getattr(reply_to, "reply_to_top_id", None)
            if top_id:
                return top_id == 1
            if getattr(reply_to, "forum_topic", False):
                return getattr(reply_to, "reply_to_msg_id", None) in (1, None)
            return True
        if not reply_to:
            return False
        top_msg_id = (
            getattr(reply_to, "reply_to_top_id", None)
            or getattr(reply_to, "reply_to_msg_id", None)
        )
        return top_msg_id == source_topic_id

    async def _forward_and_save(self, task_id: int, source_chat_id: int, source_msg_id: int,
                                target_chat_id: int, mode: str,
                                target_topic_id: int | None,
                                userbot: TelegramClient | None = None):
        target_msg_id = await self.forwarder.forward_message(
            source_chat_id, source_msg_id, target_chat_id, mode, target_topic_id,
            caller="monitor", userbot=userbot)
        if target_msg_id:
            await models.save_message_map(self.db, task_id, source_msg_id, target_msg_id)

    async def _flush_album(self, task_id: int, grouped_id: int):
        key = (task_id, grouped_id)
        buffer = self._album_buffers.pop(key, None)
        if not buffer:
            return
        msgs = sorted(buffer["msgs"], key=lambda m: m.id)
        msg_ids = [m.id for m in msgs]
        source_chat_id = buffer["source_chat_id"]
        target_chat_id = buffer["target_chat_id"]
        mode = buffer["mode"]
        target_topic_id = buffer["target_topic_id"]
        ub = buffer.get("userbot")

        restricted, restricted_field = await self.forwarder.detect_restriction(
            source_chat_id, msg_ids[0], userbot=ub
        )
        if restricted:
            logger.info(
                "Monitor #%s album restricted grouped_id=%s field=%s",
                task_id, grouped_id, restricted_field
            )
            await self.forwarder.send_fail_marker(
                source_chat_id=source_chat_id,
                msg_id=msg_ids[0],
                target_chat_id=target_chat_id,
                topic_id=target_topic_id,
                reason=f"Restricted: {restricted_field}",
                userbot=ub,
            )
            return

        logger.info("Monitor #%s flushing album grouped_id=%s count=%s",
                    task_id, grouped_id, len(msg_ids))
        target_msg_ids = await self.forwarder.forward_album(
            source_chat_id, msg_ids, target_chat_id, mode, target_topic_id,
            caller="monitor", userbot=ub)
        for src_id, tgt_id in zip(msg_ids, target_msg_ids):
            await models.save_message_map(self.db, task_id, src_id, tgt_id)

    async def start_monitor(self, task_id: int, source_chat_id: int,
                            target_chat_id: int, mode: str = "copy",
                            source_topic_id: int | None = None,
                            target_topic_id: int | None = None,
                            userbot: TelegramClient | None = None):
        """Start a monitor task."""
        active_userbot = await self.get_active_userbot(source_chat_id, userbot)

        async def handler(event):
            # Skip service messages
            if isinstance(event.message, MessageService):
                return
            # If a topic is specified, only handle messages in that topic
            if not self._match_source_topic(event.message, source_topic_id):
                return
            allowed_types = (self.config or {}).get("forward_filter", {}).get("allowed_types")
            if allowed_types and not is_allowed_media_type(event.message, allowed_types):
                return
            if bool((self.config or {}).get("skip_duplicates", True)):
                if await models.is_message_forwarded(
                    self.db, source_chat_id, target_chat_id, event.message.id
                ):
                    logger.info("Monitor #%s skipped duplicate msg=%s", task_id, event.message.id)
                    return

            logger.info("Monitor #%s received new message: chat=%s msg=%s",
                        task_id, source_chat_id, event.message.id)
            try:
                restricted, restricted_field = await self.forwarder.detect_restriction(
                    source_chat_id, event.message.id, userbot=active_userbot
                )
                if restricted:
                    logger.info(
                        "Monitor #%s restricted message msg=%s field=%s",
                        task_id, event.message.id, restricted_field
                    )
                    await self.forwarder.send_fail_marker(
                        source_chat_id=source_chat_id,
                        msg_id=event.message.id,
                        target_chat_id=target_chat_id,
                        topic_id=target_topic_id,
                        reason=f"Restricted: {restricted_field}",
                        userbot=active_userbot,
                    )
                    return

                grouped_id = getattr(event.message, "grouped_id", None)
                if grouped_id and is_album_candidate(event.message):
                    key = (task_id, grouped_id)
                    buffer = self._album_buffers.get(key)
                    if not buffer:
                        buffer = self._new_album_buffer(
                            source_chat_id, target_chat_id, mode, target_topic_id,
                            userbot=active_userbot)
                        self._album_buffers[key] = buffer
                    if all(m.id != event.message.id for m in buffer["msgs"]):
                        buffer["msgs"].append(event.message)
                    prev_task = buffer.get("flush_task")
                    if prev_task and not prev_task.done():
                        prev_task.cancel()

                    async def delayed_flush():
                        try:
                            await asyncio.sleep(1.5)
                            await self._flush_album(task_id, grouped_id)
                        except asyncio.CancelledError:
                            return

                    buffer["flush_task"] = asyncio.create_task(delayed_flush())
                    return

                await self._forward_and_save(
                    task_id, source_chat_id, event.message.id,
                    target_chat_id, mode, target_topic_id,
                    userbot=active_userbot)
            except (errors.ChannelPrivateError, errors.ChatAdminRequiredError) as e:
                logger.error("Monitor #%s source inaccessible: %s, marking failed", task_id, type(e).__name__)
                await models.update_task_status(self.db, task_id, "failed")
                self._handlers.pop(task_id, None)
                active_userbot.remove_event_handler(handler)
                try:
                    await self.bot.send_message(
                        target_chat_id,
                        f"❌ Monitor task #{task_id} failed: source inaccessible (may have become private or been banned)",
                        reply_to=target_topic_id if target_topic_id else None)
                except Exception:
                    pass
            except Exception as e:
                logger.warning("Monitor #%s forwarding error: %s", task_id, e)

        active_userbot.add_event_handler(
            handler, events.NewMessage(chats=source_chat_id))
        self._handlers[task_id] = (handler, active_userbot)
        phone = getattr(active_userbot, "_phone", "default")
        logger.info("Monitor task #%s registered on UserBot [%s]: source=%s topic=%s",
                    task_id, phone, source_chat_id, source_topic_id)

    async def stop_monitor(self, task_id: int):
        entry = self._handlers.pop(task_id, None)
        if entry:
            handler, client = entry
            client.remove_event_handler(handler)
        keys = [k for k in self._album_buffers if k[0] == task_id]
        for key in keys:
            buf = self._album_buffers.pop(key, None)
            if not buf:
                continue
            flush_task = buf.get("flush_task")
            if flush_task and not flush_task.done():
                flush_task.cancel()
        await models.update_task_status(self.db, task_id, "paused")
        logger.info("Monitor task #%s stopped", task_id)

    async def restore_tasks(self):
        """Restore previously running monitor tasks on startup."""
        tasks = await models.get_tasks_by_status(self.db, "running")
        restored = 0
        for t in tasks:
            if t["type"] == "monitor":
                await self.start_monitor(
                    t["id"], t["source_chat_id"], t["target_chat_id"],
                    t["mode"], t["source_topic_id"], t["target_topic_id"])
                restored += 1
        if restored:
            logger.info("Restored %d monitor task(s)", restored)


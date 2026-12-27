"""Restricted message sync: re-fetch globally restricted messages via a Takeout session and forward them.

Difference from Syncer:
- Syncer: syncs full history, forwarding restricted messages inline via Takeout
- RestrictedSyncer: only resends restricted messages, bypassing restrictions via Takeout
"""
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from telethon import TelegramClient, errors
from telethon.tl.types import Message, MessageService

from core.base_component import SyncComponentBase
from core.message_logic import (
    build_forward_units,
    detect_hard_restriction,
    is_allowed_media_type,
    is_chat_globally_restricted,
    is_file_media,
    resolve_caption,
)
from core.media_transfer import MediaTransferHelper
from db.database import Database
from db import models

logger = logging.getLogger("tg_forward_bot.restricted_syncer")


class RestrictedSyncer(SyncComponentBase):
    def __init__(self, bot: TelegramClient, userbot: TelegramClient,
                 db: Database, config: dict, userbot_manager=None):
        super().__init__(bot, userbot, db, config, userbot_manager=userbot_manager)

    # ------------------------------------------------------------------
    # Takeout forwarding core
    # ------------------------------------------------------------------

    @staticmethod
    async def _copy_single(takeout: TelegramClient, msg: Message,
                           target_chat_id: int, topic_id: int | None,
                           caption_mode: str = "original",
                           custom_caption: str = "") -> int | None:
        """Copy a single message to the target chat via a Takeout session."""
        reply_to = topic_id if topic_id else None
        caption = resolve_caption(msg.text, caption_mode, custom_caption)
        entities = msg.entities if (caption_mode or "original").strip().lower() == "original" else None
        if is_file_media(msg):
            send_kwargs = {}
            is_video = MediaTransferHelper.is_video_message(msg)
            if is_video:
                send_kwargs["supports_streaming"] = True
                MediaTransferHelper.ensure_video_streaming(msg)
                attrs = MediaTransferHelper.get_document_attributes(msg)
                if attrs:
                    send_kwargs["attributes"] = attrs
            logger.info("Restricted single copy: msg=%s has_video=%s supports_streaming=%s",
                        msg.id, is_video, bool(send_kwargs.get("supports_streaming")))
            result = await takeout.send_file(
                target_chat_id, msg.media,
                caption=caption,
                formatting_entities=entities,
                reply_to=reply_to,
                **send_kwargs,
            )
        elif msg.text:
            result = await takeout.send_message(
                target_chat_id, msg.text,
                formatting_entities=msg.entities,
                reply_to=reply_to,
            )
        else:
            return None
        return result.id if result else None

    @staticmethod
    async def _copy_album(takeout: TelegramClient, msgs: list[Message],
                          target_chat_id: int, topic_id: int | None,
                          caption_mode: str = "original",
                          custom_caption: str = "") -> list[int]:
        """Copy multiple media messages as an album via a Takeout session."""
        reply_to = topic_id if topic_id else None
        media_msgs = [m for m in msgs if is_file_media(m)]
        if not media_msgs:
            return []

        has_video = any(MediaTransferHelper.is_video_message(m) for m in media_msgs)
        for m in media_msgs:
            if MediaTransferHelper.is_video_message(m):
                MediaTransferHelper.ensure_video_streaming(m)

        is_original_caption = (caption_mode or "original").strip().lower() == "original"
        if len(media_msgs) == 1:
            m = media_msgs[0]
            send_kwargs = {}
            is_video = MediaTransferHelper.is_video_message(m)
            if is_video:
                send_kwargs["supports_streaming"] = True
                attrs = MediaTransferHelper.get_document_attributes(m)
                if attrs:
                    send_kwargs["attributes"] = attrs
            logger.info("Restricted album single copy: msg=%s has_video=%s supports_streaming=%s",
                        m.id, is_video, bool(send_kwargs.get("supports_streaming")))
            result = await takeout.send_file(
                target_chat_id, m.media,
                caption=resolve_caption(m.text, caption_mode, custom_caption),
                formatting_entities=m.entities if is_original_caption else None,
                reply_to=reply_to,
                **send_kwargs,
            )
            return [result.id] if result else []

        files = [m.media for m in media_msgs]
        captions = [resolve_caption(m.text, caption_mode, custom_caption) for m in media_msgs]
        send_kwargs = {}
        if has_video:
            send_kwargs["supports_streaming"] = True
        logger.info("Restricted album multi copy: count=%d has_video=%s supports_streaming=%s",
                    len(media_msgs), has_video, bool(send_kwargs.get("supports_streaming")))
        result = await takeout.send_file(
            target_chat_id, files,
            caption=captions,
            reply_to=reply_to,
            **send_kwargs,
        )
        if not result:
            return []
        if isinstance(result, list):
            return [m.id for m in result if m]
        return [result.id] if getattr(result, "id", None) else []

    # ------------------------------------------------------------------
    # Message collection stage (regular UserBot scans history for restricted IDs)
    # ------------------------------------------------------------------

    async def _collect_restricted_ids(
        self,
        task_id: int,
        source_chat_id: int,
        source_topic_id: int | None,
        notify: Callable[[str], Awaitable[None]],
        userbot: TelegramClient | None = None,
    ) -> tuple[list[int], int] | tuple[None, int]:
        """Scan full source history and collect message IDs detected as restricted.

        Returns (restricted_ids, total_scanned). restricted_ids is None on failure.
        """
        ub = userbot or self.userbot
        restricted_ids: list[int] = []
        total_scanned = 0
        chat_globally_restricted = False

        try:
            try:
                entity = await ub.get_entity(source_chat_id)
                chat_globally_restricted = is_chat_globally_restricted(entity)
            except Exception:
                chat_globally_restricted = False

            async for msg in ub.iter_messages(
                source_chat_id,
                reverse=True,
                reply_to=source_topic_id,
            ):
                if self._cancel_flags.get(task_id):
                    break
                if isinstance(msg, MessageService):
                    continue
                total_scanned += 1
                allowed_types = (self.config or {}).get("forward_filter", {}).get("allowed_types")
                if allowed_types and not is_allowed_media_type(msg, allowed_types):
                    continue
                restricted, _ = detect_hard_restriction(chat_globally_restricted, msg)
                if restricted:
                    restricted_ids.append(msg.id)
        except errors.FloodWaitError as e:
            logger.warning("Restricted sync #%s FloodWait %ds while scanning", task_id, e.seconds)
            await asyncio.sleep(e.seconds)
            return [], total_scanned
        except Exception as e:
            if await self._handle_collect_error(task_id, e, notify):
                return None, total_scanned
            logger.error("Restricted sync #%s scan error: %s", task_id, e)
            await notify(f"❌ Restricted sync #{task_id} scan failed: {e}")
            return None, total_scanned
        return restricted_ids, total_scanned

    # ------------------------------------------------------------------
    # Takeout stage: re-fetch and forward via Takeout
    # ------------------------------------------------------------------

    async def _forward_restricted_batch(
        self,
        task_id: int,
        takeout: TelegramClient,
        source_chat_id: int,
        target_chat_id: int,
        target_topic_id: int | None,
        msg_ids: list[int],
        notify: Callable[[str], Awaitable[None]],
    ) -> tuple[int, int]:
        """Fetch a batch of restricted message IDs via Takeout and forward them. Returns (success_count, fail_count)."""
        real_chat_id = self._ensure_supergroup_id(source_chat_id)

        try:
            messages = await takeout.get_messages(real_chat_id, ids=msg_ids)
        except Exception as e:
            logger.error("Restricted sync #%s Takeout get_messages failed: %s", task_id, e)
            return 0, len(msg_ids)

        valid_msgs = [m for m in messages if m]
        if not valid_msgs:
            return 0, len(msg_ids)

        units = build_forward_units(valid_msgs)
        success_count = 0
        fail_count = 0

        for kind, source_ids in units:
            if self._cancel_flags.get(task_id):
                break
            await self.rl.wait()
            target_ids = []
            filter_cfg = (self.config or {}).get("forward_filter", {})
            caption_mode = str(filter_cfg.get("caption_mode", "original")).strip().lower()
            custom_caption = str(filter_cfg.get("custom_caption", "") or "")
            try:
                if kind == "album":
                    album_msgs = [m for m in valid_msgs if m.id in source_ids]
                    target_ids = await self._copy_album(
                        takeout, album_msgs, target_chat_id, target_topic_id,
                        caption_mode=caption_mode, custom_caption=custom_caption,
                    )
                    for src_id, tgt_id in zip(source_ids, target_ids):
                        await models.save_message_map(self.db, task_id, src_id, tgt_id)
                    success_count += len(target_ids)
                    if len(target_ids) < len(source_ids):
                        fail_count += len(source_ids) - len(target_ids)
                else:
                    src_id = source_ids[0]
                    msg = next((m for m in valid_msgs if m.id == src_id), None)
                    if not msg:
                        fail_count += 1
                        self._log_forward_result(
                            logger, "restricted_sync", task_id, kind, source_ids, [], restricted=True
                        )
                        continue
                    tgt_id = await self._copy_single(
                        takeout, msg, target_chat_id, target_topic_id,
                        caption_mode=caption_mode, custom_caption=custom_caption,
                    )
                    if tgt_id:
                        await models.save_message_map(self.db, task_id, src_id, tgt_id)
                        success_count += 1
                        target_ids = [tgt_id]
                    else:
                        fail_count += 1
            except errors.FloodWaitError as e:
                logger.warning("Restricted sync #%s FloodWait %ds", task_id, e.seconds)
                await asyncio.sleep(e.seconds)
                fail_count += len(source_ids)
            except Exception as e:
                logger.warning("Restricted sync #%s forward error ids=%s: %s", task_id, source_ids, e)
                fail_count += len(source_ids)

            self._log_forward_result(
                logger, "restricted_sync", task_id, kind, source_ids, target_ids, restricted=True
            )

        return success_count, fail_count

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    async def start_sync(
        self,
        task_id: int,
        source_chat_id: int,
        target_chat_id: int,
        source_topic_id: int | None = None,
        target_topic_id: int | None = None,
        notify_chat_id: int | None = None,
        notify_topic_id: int | None = None,
        notify_reply_to_msg_id: int | None = None,
        userbot: TelegramClient | None = None,
    ):
        """Run a restricted message sync task."""
        self._cancel_flags[task_id] = False
        active_userbot = await self.get_active_userbot(source_chat_id, userbot)
        phone = getattr(active_userbot, "_phone", "default")

        async def _notify(text: str):
            return await self._notify(notify_chat_id, notify_topic_id, notify_reply_to_msg_id, text)

        progress_msg = None

        async def _update_progress(text: str):
            nonlocal progress_msg
            progress_msg = await self._upsert_progress(
                progress_msg, notify_chat_id, notify_topic_id, notify_reply_to_msg_id, text
            )

        logger.info(
            "Restricted sync task #%s started: source=%s topic=%s (UserBot: %s)",
            task_id, source_chat_id, source_topic_id, phone
        )

        # Stage 1: scan and collect restricted message IDs
        await _update_progress("🔍 Scanning source messages for restricted content...")
        restricted_ids, total_scanned = await self._collect_restricted_ids(
            task_id, source_chat_id, source_topic_id, _notify, userbot=active_userbot
        )

        if restricted_ids is None:
            await models.update_task_status(self.db, task_id, "failed")
            return
        if not restricted_ids:
            if self._cancel_flags.get(task_id):
                await models.update_task_status(self.db, task_id, "paused")
                await _update_progress("⏸ Restricted sync paused")
            else:
                await models.update_task_status(self.db, task_id, "completed")
                await _update_progress(
                    f"✅ Scan complete: {total_scanned} message(s)\n"
                    f"No restricted messages found; nothing to sync"
                )
            return

        if bool((self.config or {}).get("skip_duplicates", True)):
            seen_ids = await models.get_forwarded_source_ids(
                self.db, source_chat_id, target_chat_id
            )
            if seen_ids:
                restricted_ids = [mid for mid in restricted_ids if mid not in seen_ids]
                if not restricted_ids:
                    await models.update_task_status(self.db, task_id, "completed")
                    await _update_progress(
                        f"✅ Scan complete: {total_scanned} message(s)\n"
                        f"All restricted messages were already forwarded (duplicates skipped)"
                    )
                    return

        total = len(restricted_ids)
        logger.info("Restricted sync #%s scanned %d message(s), found %d restricted", task_id, total_scanned, total)
        await _update_progress(
            f"📋 Scan complete: {total_scanned} message(s)\n"
            f"• Restricted messages: {total}\n"
            f"Starting Takeout session..."
        )

        # Stage 2: start Takeout and forward in batches
        batch_size = 100
        total_success = 0
        total_fail = 0
        sync_start = time.monotonic()

        try:
            async with active_userbot.takeout() as takeout:
                for i in range(0, total, batch_size):
                    if self._cancel_flags.get(task_id):
                        await models.update_task_status(self.db, task_id, "paused")
                        await _update_progress(
                            f"⏸ Restricted sync paused: {total_success}/{total}\n"
                            f"{self._build_progress_bar(total_success, total)}"
                        )
                        return

                    batch_ids = restricted_ids[i : i + batch_size]
                    s, f = await self._forward_restricted_batch(
                        task_id, takeout, source_chat_id,
                        target_chat_id, target_topic_id,
                        batch_ids, _notify,
                    )
                    total_success += s
                    total_fail += f

                    if (i + batch_size) < total and total > batch_size:
                        processed = min(i + batch_size, total)
                        elapsed = time.monotonic() - sync_start
                        eta_secs = self._estimate_eta_seconds(processed, total, elapsed)
                        eta_str = self._format_duration(eta_secs) if eta_secs is not None else "calculating..."
                        await _update_progress(
                            f"📊 Restricted sync: {total_success}/{total}\n"
                            f"{self._build_progress_bar(processed, total)}\n"
                            f"⏱ Elapsed: {self._format_duration(elapsed)} | ETA: ~{eta_str}"
                        )
        except Exception as e:
            logger.error("Restricted sync #%s Takeout session error: %s", task_id, e)
            await models.update_task_status(self.db, task_id, "failed")
            await _update_progress(
                f"❌ Restricted sync #{task_id} Takeout session error: {e}\n"
                f"• Succeeded: {total_success}\n"
                f"• Failed: {total_fail}"
            )
            return

        await models.update_task_status(self.db, task_id, "completed")
        logger.info("Restricted sync #%s completed: succeeded=%d failed=%d", task_id, total_success, total_fail)
        await _update_progress(
            f"✅ Restricted message sync completed\n"
            f"{self._build_progress_bar(total_success, total)}\n"
            f"• Total source messages: {total_scanned}\n"
            f"• Restricted messages: {total}\n"
            f"• Forwarded via Takeout: {total_success}\n"
            f"• Failed / no media: {total_fail}"
        )

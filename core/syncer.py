"""Historical sync: fetch source messages in batches and forward to target, with resume support and inline Takeout forwarding for restricted messages."""
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from telethon import TelegramClient, errors
from telethon.tl.types import MessageService

from core.base_component import ForwardingComponent
from core.message_logic import (
    build_forward_units,
    detect_hard_restriction,
    is_allowed_media_type,
    is_chat_globally_restricted,
)
from core.restricted_syncer import RestrictedSyncer
from db.database import Database
from db import models

logger = logging.getLogger("tg_forward_bot.syncer")


class Syncer(ForwardingComponent):
    def __init__(self, bot: TelegramClient, userbot: TelegramClient,
                 db: Database, config: dict, userbot_manager=None):
        super().__init__(bot, userbot, db, config, userbot_manager=userbot_manager)

    async def _collect_messages(
        self,
        task_id: int,
        source_chat_id: int,
        source_topic_id: int | None,
        offset_id: int,
        notify: Callable[[str], Awaitable[None]],
        userbot: TelegramClient | None = None,
    ) -> list | None:
        ub = userbot or self.userbot
        all_msgs = []
        try:
            async for msg in ub.iter_messages(
                source_chat_id,
                reverse=True,
                offset_id=offset_id,
                reply_to=source_topic_id,
            ):
                if self._cancel_flags.get(task_id):
                    break
                if isinstance(msg, MessageService):
                    continue
                all_msgs.append(msg)
        except Exception as error:
            if isinstance(error, errors.FloodWaitError):
                logger.warning("Sync task #%s FloodWait %ds while fetching messages", task_id, error.seconds)
                await asyncio.sleep(error.seconds)
                return []
            if await self._handle_collect_error(task_id, error, notify):
                return None
            raise
        return all_msgs

    async def _forward_unit(
        self,
        task_id: int,
        source_chat_id: int,
        target_chat_id: int,
        mode: str,
        target_topic_id: int | None,
        unit_kind: str,
        source_ids: list[int],
        userbot: TelegramClient | None = None,
    ) -> tuple[int, int, list[int]]:
        """Forward a regular message unit; returns (msg_count, last_msg_id, target_ids)."""
        if unit_kind == "album":
            target_ids = await self.forwarder.forward_album(
                source_chat_id, source_ids, target_chat_id, mode, target_topic_id,
                caller="syncer", userbot=userbot
            )
            for src_id, tgt_id in zip(source_ids, target_ids):
                await models.save_message_map(self.db, task_id, src_id, tgt_id)
            return len(target_ids), source_ids[-1], target_ids

        source_msg_id = source_ids[0]
        target_msg_id = await self.forwarder.forward_message(
            source_chat_id, source_msg_id, target_chat_id, mode, target_topic_id,
            caller="syncer", userbot=userbot
        )
        if target_msg_id:
            await models.save_message_map(self.db, task_id, source_msg_id, target_msg_id)
            return 1, source_msg_id, [target_msg_id]
        return 0, source_msg_id, []

    async def _precheck_restricted_units(
        self,
        source_chat_id: int,
        all_msgs: list,
        units: list[tuple[str, list[int]]],
        userbot: TelegramClient | None = None,
    ) -> tuple[dict[int, tuple[bool, str]], int]:
        """Pre-check whether each forwarding unit is restricted; returns cache and total restricted messages."""
        ub = userbot or self.userbot
        chat_globally_restricted = False
        try:
            entity = await ub.get_entity(source_chat_id)
            chat_globally_restricted = is_chat_globally_restricted(entity)
        except Exception:
            chat_globally_restricted = False

        msg_map = {m.id: m for m in all_msgs if m}
        restriction_cache: dict[int, tuple[bool, str]] = {}
        restricted_total = 0
        for _, source_ids in units:
            if not source_ids:
                continue
            anchor_id = source_ids[0]
            restricted, restricted_field = detect_hard_restriction(
                chat_globally_restricted, msg_map.get(anchor_id)
            )
            restriction_cache[anchor_id] = (restricted, restricted_field)
            if restricted:
                restricted_total += len(source_ids)
        return restriction_cache, restricted_total

    # ------------------------------------------------------------------
    # Inline Takeout forwarding for restricted messages
    # ------------------------------------------------------------------

    async def _open_takeout(self, userbot: TelegramClient | None = None):
        """Lazily open a Takeout session."""
        ub = userbot or self.userbot
        takeout = ub.takeout()
        return await takeout.__aenter__()

    @staticmethod
    async def _close_takeout(takeout) -> None:
        """Safely close Takeout using shield to prevent interruption by task cancellation."""
        if takeout is None:
            return
        try:
            await asyncio.shield(takeout.__aexit__(None, None, None))
        except Exception as e:
            logger.warning("Error closing Takeout: %s", e)

    async def _forward_restricted_unit(
        self,
        takeout,
        task_id: int,
        source_chat_id: int,
        target_chat_id: int,
        target_topic_id: int | None,
        unit_kind: str,
        source_ids: list[int],
    ) -> tuple[int, int, list[int]]:
        """Forward a restricted message unit via Takeout; returns (msg_count, last_msg_id, target_ids)."""
        real_chat_id = self._ensure_supergroup_id(source_chat_id)
        try:
            messages = await takeout.get_messages(real_chat_id, ids=source_ids)
        except Exception as e:
            logger.error("Sync task #%s Takeout get_messages failed ids=%s: %s", task_id, source_ids, e)
            return 0, source_ids[-1], []

        valid_msgs = [m for m in (messages if isinstance(messages, list) else [messages]) if m]
        if not valid_msgs:
            return 0, source_ids[-1], []

        await self.rl.wait()
        try:
            if unit_kind == "album":
                target_ids = await RestrictedSyncer._copy_album(
                    takeout, valid_msgs, target_chat_id, target_topic_id,
                    caption_mode=self.forwarder.caption_mode,
                    custom_caption=self.forwarder.custom_caption,
                )
                for src_id, tgt_id in zip(source_ids, target_ids):
                    await models.save_message_map(self.db, task_id, src_id, tgt_id)
                return len(target_ids), source_ids[-1], target_ids

            msg = valid_msgs[0]
            tgt_id = await RestrictedSyncer._copy_single(
                takeout, msg, target_chat_id, target_topic_id,
                caption_mode=self.forwarder.caption_mode,
                custom_caption=self.forwarder.custom_caption,
            )
            if tgt_id:
                await models.save_message_map(self.db, task_id, source_ids[0], tgt_id)
                return 1, source_ids[0], [tgt_id]
            return 0, source_ids[0], []
        except errors.FloodWaitError as e:
            logger.warning("Sync task #%s Takeout FloodWait %ds", task_id, e.seconds)
            await asyncio.sleep(e.seconds)
            return 0, source_ids[-1], []
        except Exception as e:
            logger.warning("Sync task #%s Takeout forward error ids=%s: %s", task_id, source_ids, e)
            return 0, source_ids[-1], []

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    async def start_sync(self, task_id: int, source_chat_id: int,
                         target_chat_id: int, mode: str = "copy",
                         source_topic_id: int | None = None,
                         target_topic_id: int | None = None,
                         notify_chat_id: int | None = None,
                         notify_topic_id: int | None = None,
                         notify_reply_to_msg_id: int | None = None,
                         userbot: TelegramClient | None = None):
        """Run a historical sync task."""
        self._cancel_flags[task_id] = False
        active_userbot = await self.get_active_userbot(source_chat_id, userbot)
        phone = getattr(active_userbot, "_phone", "default")
        logger.info("Sync task #%s selected UserBot [%s]", task_id, phone)

        task = await models.get_task(self.db, task_id)
        offset_id = task["last_synced_msg_id"] if task else 0

        async def _notify(text: str):
            return await self._notify(
                notify_chat_id, notify_topic_id, notify_reply_to_msg_id, text,
            )

        progress_msg = None

        async def _update_progress(text: str):
            nonlocal progress_msg
            progress_msg = await self._upsert_progress(
                progress_msg, notify_chat_id, notify_topic_id, notify_reply_to_msg_id, text
            )

        logger.info("Sync task #%s started: source=%s topic=%s offset=%s",
                     task_id, source_chat_id, source_topic_id, offset_id)

        total_forwarded = 0
        restricted_messages = 0
        restricted_success = 0
        restricted_fail = 0
        failed_units = 0
        takeout = None

        all_msgs = await self._collect_messages(
            task_id, source_chat_id, source_topic_id, offset_id, _notify,
            userbot=active_userbot
        )
        if all_msgs is None:
            return
        if not all_msgs and self._cancel_flags.get(task_id):
            await models.update_task_status(self.db, task_id, "paused")
            await _notify("⏸ Sync paused, completed 0/0")
            return

        if source_topic_id and not all_msgs:
            logger.warning("Sync task #%s topic=%s has no messages (may be closed)", task_id, source_topic_id)
            await models.update_task_status(self.db, task_id, "failed")
            await _notify(f"❌ Sync task #{task_id} failed: topic #{source_topic_id} has no messages (may be closed or non-existent)")
            return

        total_scanned = len(all_msgs)
        allowed_types = (self.config or {}).get("forward_filter", {}).get("allowed_types")
        if allowed_types:
            all_msgs = [m for m in all_msgs if is_allowed_media_type(m, allowed_types)]
            logger.info(
                "Sync task #%s filtered %d -> %d message(s) matching allowed_types=%s",
                task_id, total_scanned, len(all_msgs), allowed_types,
            )

        skip_duplicates = bool((self.config or {}).get("skip_duplicates", True))
        if skip_duplicates and all_msgs:
            seen_ids = await models.get_forwarded_source_ids(
                self.db, source_chat_id, target_chat_id
            )
            if seen_ids:
                before_dup = len(all_msgs)
                all_msgs = [m for m in all_msgs if m.id not in seen_ids]
                skipped_dups = before_dup - len(all_msgs)
                if skipped_dups:
                    logger.info(
                        "Sync task #%s skipped %d duplicate message(s) already in target %s",
                        task_id, skipped_dups, target_chat_id,
                    )

        total = len(all_msgs)
        logger.info("Sync task #%s fetched %d message(s)", task_id, total)
        units = build_forward_units(all_msgs)
        restriction_cache, restricted_messages = await self._precheck_restricted_units(
            source_chat_id, all_msgs, units, userbot=active_userbot
        )
        rl_cfg = (self.config or {}).get("rate_limit", {})
        fwd_interval = rl_cfg.get("forward_interval", [1, 2])
        avg_interval = (float(fwd_interval[0]) + float(fwd_interval[1])) / 2 if len(fwd_interval) >= 2 else 1.5
        batch_every = max(1, int(rl_cfg.get("batch_pause_every", 50)))
        batch_pause = rl_cfg.get("batch_pause_time", [30, 60])
        avg_pause = (float(batch_pause[0]) + float(batch_pause[1])) / 2 if len(batch_pause) >= 2 else 45.0
        est_secs = len(units) * avg_interval + (len(units) // batch_every) * avg_pause
        await _update_progress(
            f"📊 Scan complete: {total} message(s) ({len(units)} unit(s))\n"
            f"{self._build_progress_bar(0, total)}"
            f"\n• Restricted: {restricted_messages} (will forward via Takeout)"
            f"\n• Regular: {max(total - restricted_messages, 0)}"
            f"\n• Estimated time (rate-limit baseline): ~{self._format_duration(est_secs)}"
        )

        sync_start = time.monotonic()
        last_notified_bucket = 0
        try:
            for kind, source_ids in units:
                if self._cancel_flags.get(task_id):
                    await models.update_task_status(self.db, task_id, "paused")
                    await _update_progress(
                        f"⏸ Sync paused: {total_forwarded}/{total}\n"
                        f"{self._build_progress_bar(total_forwarded, total)}"
                    )
                    return

                is_restricted, restricted_field = restriction_cache.get(
                    source_ids[0], (False, "")
                )

                if is_restricted:
                    # Lazily open Takeout
                    if takeout is None:
                        try:
                            takeout = await self._open_takeout(active_userbot)
                        except Exception as e:
                            logger.error("Sync task #%s failed to open Takeout: %s", task_id, e)
                            # Fallback: skip
                            last_msg_id = source_ids[-1]
                            await models.update_last_synced(self.db, task_id, last_msg_id)
                            restricted_fail += len(source_ids)
                            self._log_forward_result(
                                logger, "sync", task_id, kind, source_ids, [], restricted=True
                            )
                            continue

                    msg_count, last_msg_id, target_ids = await self._forward_restricted_unit(
                        takeout, task_id, source_chat_id,
                        target_chat_id, target_topic_id, kind, source_ids,
                    )
                    await models.update_last_synced(self.db, task_id, last_msg_id)
                    total_forwarded += msg_count
                    if target_ids:
                        restricted_success += msg_count
                    else:
                        restricted_fail += len(source_ids)

                    self._log_forward_result(
                        logger, "sync", task_id, kind, source_ids, target_ids, restricted=True
                    )
                else:
                    msg_count, last_msg_id, target_ids = await self._forward_unit(
                        task_id=task_id,
                        source_chat_id=source_chat_id,
                        target_chat_id=target_chat_id,
                        mode=mode,
                        target_topic_id=target_topic_id,
                        unit_kind=kind,
                        source_ids=source_ids,
                        userbot=active_userbot,
                    )
                    await models.update_last_synced(self.db, task_id, last_msg_id)
                    total_forwarded += msg_count
                    if not target_ids:
                        failed_units += 1

                bucket = total_forwarded // 50
                if bucket > last_notified_bucket and total_forwarded > 0:
                    last_notified_bucket = bucket
                    elapsed = time.monotonic() - sync_start
                    eta_secs = self._estimate_eta_seconds(total_forwarded, total, elapsed)
                    eta_str = self._format_duration(eta_secs) if eta_secs is not None else "calculating..."
                    bar = self._build_progress_bar(total_forwarded, total)
                    logger.info(
                        "Sync task #%s progress: %d/%d (elapsed=%s, eta=%s)",
                        task_id, total_forwarded, total,
                        self._format_duration(elapsed), eta_str,
                    )
                    await _update_progress(
                        f"📊 Syncing: {total_forwarded}/{total}\n"
                        f"{bar}\n"
                        f"⏱ Elapsed: {self._format_duration(elapsed)} | ETA: ~{eta_str}"
                    )
        finally:
            await self._close_takeout(takeout)

        await models.update_task_status(self.db, task_id, "completed")
        logger.info("Sync task #%s completed, forwarded %d message(s)", task_id, total_forwarded)

        restricted_line = f"\n• Restricted (Takeout): {restricted_success} succeeded"
        if restricted_fail:
            restricted_line += f", {restricted_fail} failed"
        await _update_progress(
            "✅ Sync completed"
            f"\n{self._build_progress_bar(total_forwarded, total)}"
            f"\n• Forwarded: {total_forwarded}"
            f"{restricted_line}"
            f"\n• Other failures: {failed_units} unit(s)"
        )

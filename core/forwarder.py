"""Forwarding engine: smart fallback strategies to choose the lowest-cost forwarding method."""
import asyncio
import logging
import random
import tempfile

from telethon import TelegramClient, errors, functions
from telethon.tl.functions.channels import GetMessagesRequest
from telethon.tl.types import Message
from telethon.tl.types import Channel, InputMessageID, MessageMediaDocument

from core.message_logic import (
    detect_hard_restriction,
    is_chat_globally_restricted,
    is_file_media,
    normalize_messages,
    resolve_caption,
)
from core.media_transfer import MediaTransferHelper
from core.rate_limiter import RateLimiter

logger = logging.getLogger("tg_forward_bot.forwarder")


class Forwarder:
    def __init__(self, bot: TelegramClient, userbot: TelegramClient,
                 config: dict, rate_limiter: RateLimiter):
        self.bot = bot
        self.userbot = userbot
        self.config = config
        self.rl = rate_limiter

        transfer_cfg = (config or {}).get("transfer", {})
        self.album_download_concurrency = max(
            1, int(transfer_cfg.get("album_download_concurrency", 3))
        )
        self.upload_part_size_kb = self._clamp_part_size_kb(
            transfer_cfg.get("upload_part_size_kb", 512)
        )
        self.download_part_size_kb = self._clamp_part_size_kb(
            transfer_cfg.get("download_part_size_kb", 512)
        )
        self.enable_fast_transfer = bool(transfer_cfg.get("enable_fast_transfer", True))
        self.fast_transfer_connections = int(transfer_cfg.get("fast_transfer_connections", 4))
        self.fast_download_connections = transfer_cfg.get("fast_download_connections")
        if self.fast_download_connections is not None:
            self.fast_download_connections = int(self.fast_download_connections)
        self.fast_upload_connections = transfer_cfg.get("fast_upload_connections")
        if self.fast_upload_connections is not None:
            self.fast_upload_connections = int(self.fast_upload_connections)
        self.fast_transfer_min_size_mb = int(transfer_cfg.get("fast_transfer_min_size_mb", 10))

        filter_cfg = (config or {}).get("forward_filter", {})
        self.caption_mode = str(filter_cfg.get("caption_mode", "original")).strip().lower()
        self.custom_caption = str(filter_cfg.get("custom_caption", "") or "")
        self.allow_userbot_write = bool((config or {}).get("allow_userbot_write", False))
        rl_cfg = (config or {}).get("rate_limit", {})
        self.flood_wait_buffer = rl_cfg.get("flood_wait_buffer", [8, 13])
        self.max_retries = max(1, int(rl_cfg.get("max_retries", 5)))
        self.max_download_size_mb = max(0, int(transfer_cfg.get("max_download_size_mb", 2048)))

        self.media = MediaTransferHelper(
            bot=self.bot,
            userbot=self.userbot,
            upload_part_size_kb=self.upload_part_size_kb,
            download_part_size_kb=self.download_part_size_kb,
            enable_fast_transfer=self.enable_fast_transfer,
            fast_transfer_connections=self.fast_transfer_connections,
            fast_transfer_min_size_mb=self.fast_transfer_min_size_mb,
            fast_download_connections=self.fast_download_connections,
            fast_upload_connections=self.fast_upload_connections,
            caption_mode=self.caption_mode,
            custom_caption=self.custom_caption,
            max_download_size_mb=self.max_download_size_mb,
        )

    def _format_caption(self, original_text: str | None) -> str:
        return resolve_caption(original_text, self.caption_mode, self.custom_caption)

    @staticmethod
    def _select_best_alt_video(msg_or_media):
        """Extract the highest-resolution MP4 video stream from alt_documents.

        Excludes m3u8 playlists and storyboards;
        Sorted by height h descending, preferring H.264 codec for best cross-device compatibility.
        Returns: (best_doc, res_str, codec_str) or None
        """
        if not msg_or_media:
            return None
        media = getattr(msg_or_media, "media", msg_or_media)
        alt_docs = getattr(media, "alt_documents", None) or []
        if not alt_docs:
            return None

        candidates = []
        for alt in alt_docs:
            if getattr(alt, "mime_type", "") != "video/mp4":
                continue
            h = 0
            w = 0
            codec = ""
            for a in getattr(alt, "attributes", []):
                if hasattr(a, "h") and getattr(a, "h", 0):
                    h = a.h
                    w = getattr(a, "w", 0)
                if hasattr(a, "video_codec") and getattr(a, "video_codec", ""):
                    codec = a.video_codec.lower()
            if h > 0:
                is_h264 = 1 if ("h264" in codec or "avc" in codec) else 0
                candidates.append((h, is_h264, w, codec, alt))

        if not candidates:
            return None

        # Prefer height descending, then is_h264 descending
        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        best_h, best_is_h264, best_w, best_codec, best_alt = candidates[0]
        res_str = f"{best_w}x{best_h}" if best_w else f"{best_h}p"
        codec_str = best_codec or "unknown codec"
        return best_alt, res_str, codec_str

    async def _forward_messages_drop_author(
        self, target_chat_id: int, msg_ids: int | list[int],
        source_ref, topic_id: int | None = None
    ):
        """Native author-less forward (drop_author=True), preserving 100% of quality streams.
        If topic_id is provided for a supergroup, inject top_msg_id to land in the target forum topic.
        """
        is_single = isinstance(msg_ids, int)
        ids_list = [msg_ids] if is_single else list(msg_ids)
        if not ids_list:
            return None

        # No topic_id or target is private chat: use Telethon's forward_messages directly
        if not topic_id or target_chat_id > 0:
            result = await self.bot.forward_messages(
                target_chat_id, ids_list if not is_single else ids_list[0],
                source_ref, drop_author=True
            )
            return result

        # Supergroup with topic_id: use raw MTProto ForwardMessagesRequest with top_msg_id
        try:
            to_peer = await self.bot.get_input_entity(target_chat_id)
            from_peer = await self.bot.get_input_entity(source_ref)
            random_ids = [random.randint(-2**63, 2**63 - 1) for _ in ids_list]
            req = functions.messages.ForwardMessagesRequest(
                from_peer=from_peer,
                id=ids_list,
                to_peer=to_peer,
                drop_author=True,
                top_msg_id=topic_id,
                random_id=random_ids
            )
            updates = await self.bot(req)
            sent_msgs = []
            for u in getattr(updates, "updates", []):
                m = getattr(u, "message", None)
                if m:
                    sent_msgs.append(m)
            if is_single:
                return sent_msgs[0] if sent_msgs else None
            return sent_msgs
        except Exception as e:
            logger.warning("Native forward with topic_id failed (%s: %s), falling back to standard forward_messages",
                           type(e).__name__, e)
            result = await self.bot.forward_messages(
                target_chat_id, ids_list if not is_single else ids_list[0],
                source_ref, drop_author=True
            )
            return result

    async def forward_message(self, source_chat_id: int, msg_id: int,
                              target_chat_id: int, mode: str = "copy",
                              target_topic_id: int | None = None,
                              caller: str = "monitor",
                              userbot: TelegramClient | None = None) -> int | None:
        """
        Forward a single message and return target message ID, or None on failure.
        Fallback chain: Bot direct -> UserBot read + Bot write -> UserBot download + Bot upload -> fail marker
        """
        result = await self._run_message_strategies(
            source_chat_id, msg_id, target_chat_id, mode, target_topic_id,
            caller=caller, userbot=userbot
        )
        if result is not None:
            return result

        # Strategy 4: send fail marker (skip in private chats to avoid spamming users)
        is_private = (caller == "private") or (target_chat_id > 0)
        if is_private:
            logger.warning("msg=%s all strategies failed; skipping #fail2forward marker in private chat", msg_id)
            return None

        logger.warning("msg=%s all strategies failed; sending #fail2forward marker", msg_id)
        return await self.send_fail_marker(
            source_chat_id, msg_id, target_chat_id, target_topic_id, userbot=userbot
        )

    async def detect_restriction(
        self,
        source_chat_id: int,
        msg_id: int | None = None,
        userbot: TelegramClient | None = None,
    ) -> tuple[bool, str]:
        """Hard restriction union: message.restriction_reason.platform=all or chat-level global restriction."""
        ub = userbot or self.userbot
        chat_globally_restricted = False
        try:
            entity = await ub.get_entity(source_chat_id)
            chat_globally_restricted = is_chat_globally_restricted(entity)
        except Exception:
            chat_globally_restricted = False

        restricted, field = detect_hard_restriction(chat_globally_restricted, None)
        if restricted:
            return restricted, field

        if msg_id is None:
            return False, ""

        try:
            msg = await self._get_single_message(ub, source_chat_id, msg_id)
            return detect_hard_restriction(chat_globally_restricted, msg)
        except Exception:
            pass

        return False, ""

    async def forward_album(self, source_chat_id: int, msg_ids: list[int],
                            target_chat_id: int, mode: str = "copy",
                            target_topic_id: int | None = None,
                            caller: str = "monitor",
                            userbot: TelegramClient | None = None) -> list[int]:
        """
        Forward an album (grouped media), keeping items grouped if possible.
        Falls back to forwarding one by one on failure.
        """
        if not msg_ids:
            return []

        msg_ids = sorted(set(msg_ids))
        result = await self._run_album_strategies(
            source_chat_id, msg_ids, target_chat_id, mode, target_topic_id,
            caller=caller, userbot=userbot
        )
        if result:
            return result

        forwarded: list[int] = []
        for mid in msg_ids:
            target_mid = await self.forward_message(
                source_chat_id, mid, target_chat_id, mode, target_topic_id,
                caller=caller, userbot=userbot)
            if target_mid:
                forwarded.append(target_mid)
        return forwarded

    async def _run_message_strategies(self, source_chat_id: int, msg_id: int,
                                      target_chat_id: int, mode: str,
                                      target_topic_id: int | None,
                                      caller: str = "monitor",
                                      userbot: TelegramClient | None = None) -> int | None:
        await self.rl.wait()
        strategies = [
            ("Strategy 1 (Bot direct)", self._try_bot_direct,
             (source_chat_id, msg_id, target_chat_id, mode, target_topic_id, caller)),
            ("Strategy 2 (UserBot read + Bot write)", self._try_userbot_read_bot_forward,
             (source_chat_id, msg_id, target_chat_id, mode, target_topic_id, caller, userbot)),
            ("Strategy 3 (Download + Upload)", self._try_userbot_download_bot_upload,
             (source_chat_id, msg_id, target_chat_id, target_topic_id, userbot)),
        ]
        for strategy_name, strategy_func, args in strategies:
            result = await strategy_func(*args)
            if result is not None:
                logger.info("msg=%s %s succeeded -> target_msg=%s", msg_id, strategy_name, result)
                return result
        return None

    async def _run_album_strategies(self, source_chat_id: int, msg_ids: list[int],
                                    target_chat_id: int, mode: str,
                                    target_topic_id: int | None,
                                    caller: str = "monitor",
                                    userbot: TelegramClient | None = None) -> list[int]:
        await self.rl.wait()
        strategies = [
            ("Strategy 1 (Bot direct)", self._try_bot_direct_album,
             (source_chat_id, msg_ids, target_chat_id, mode, target_topic_id, caller)),
            ("Strategy 2 (UserBot read + Bot write)", self._try_userbot_read_bot_forward_album,
             (source_chat_id, msg_ids, target_chat_id, mode, target_topic_id, caller, userbot)),
            ("Strategy 3 (Download + Upload)", self._try_userbot_download_bot_upload_album,
             (source_chat_id, msg_ids, target_chat_id, target_topic_id, userbot)),
        ]
        for strategy_name, strategy_func, args in strategies:
            result = await strategy_func(*args)
            if result:
                logger.info("album=%s %s succeeded -> target_msgs=%s", msg_ids, strategy_name, result)
                return result
        return []

    async def _try_bot_direct(self, source_chat_id, msg_id,
                              target_chat_id, mode, topic_id,
                              caller: str = "monitor") -> int | None:
        is_private = (caller == "private") or (target_chat_id > 0)
        logger.info("Strategy 1: msg=%s called caller=%s is_private=%s chat=%s mode=%s",
                    msg_id, caller, is_private, source_chat_id, mode)
        try:
            source_ref = await self._resolve_source_for_bot(source_chat_id)
            if mode == "forward":
                result = await self.bot.forward_messages(
                    target_chat_id, msg_id, source_ref)
                return result.id if result else None

            # mode == "copy":
            # 1. Try native author-less forward (drop_author=True) for unrestricted channels [preserves all streams & HLS]
            # Note: native drop_author forward keeps original caption, so skip it when stripping/customizing captions.
            can_drop_author = self.caption_mode == "original"
            try:
                source_entity = await self.bot.get_entity(source_ref)
                if getattr(source_entity, "noforwards", False):
                    can_drop_author = False
            except Exception:
                pass

            if can_drop_author:
                try:
                    logger.info("Strategy 1: msg=%s unrestricted channel, using native drop_author forward (caller=%s)",
                                msg_id, caller)
                    result = await self._forward_messages_drop_author(
                        target_chat_id, msg_id, source_ref, topic_id=topic_id)
                    res_id = getattr(result, "id", None)
                    if res_id:
                        logger.info("Strategy 1: msg=%s native drop_author forward succeeded -> target_msg=%s (caller=%s)",
                                    msg_id, res_id, caller)
                        return res_id
                except errors.ChatForwardsRestrictedError:
                    logger.info("Strategy 1: msg=%s forwarding restricted (ChatForwardsRestrictedError), switching to restricted flow", msg_id)
                except Exception as e:
                    logger.info("Strategy 1: msg=%s native drop_author forward error (%s: %s), switching to restricted flow", msg_id, type(e).__name__, e)

            # 2. Restricted or native forward failed: fetch source message
            msg = await self._get_single_message_for_bot(source_chat_id, source_ref, msg_id)
            if not msg:
                logger.info("Strategy 1: msg=%s Bot unable to fetch message", msg_id)
                return None

            # Private chat optimization: >300MB video alt stream extraction (with size-overflow guard)
            if is_private:
                doc = getattr(getattr(msg, "media", None), "document", None)
                sz_bytes = getattr(doc, "size", 0)
                sz_mb = sz_bytes / 1024 / 1024
                if doc and sz_bytes > 300 * 1024 * 1024:
                    alt_res = self._select_best_alt_video(msg)
                    if alt_res:
                        best_alt, res_str, codec_str = alt_res
                        alt_sz_bytes = getattr(best_alt, "size", 0)
                        alt_sz_mb = alt_sz_bytes / 1024 / 1024
                        # Check if alt stream is larger than original file
                        if alt_sz_bytes > sz_bytes:
                            logger.info(
                                "Strategy 1 [private]: msg=%s alt stream (%.1fMB) > original (%.1fMB) -> [skipped alt stream], falling back to original",
                                msg_id, alt_sz_mb, sz_mb
                            )
                        else:
                            logger.info(
                                "Strategy 1 [private]: msg=%s matched >300MB rule (original=%.1fMB) -> [selected alt stream] (%s, %s, %.1fMB, id=%s)",
                                msg_id, sz_mb, res_str, codec_str, alt_sz_mb, best_alt.id
                            )
                            result = await self.bot.send_file(
                                target_chat_id, best_alt,
                                caption=self._format_caption(msg.text),
                                supports_streaming=True,
                                **self._reply_kwargs(topic_id)
                            )
                            return result.id if result else None
                    else:
                        logger.info(
                            "Strategy 1 [private]: msg=%s size=%.1fMB > 300MB -> [no alt MP4 stream], falling back to regular copy",
                            msg_id, sz_mb
                        )
                elif doc:
                    logger.info(
                        "Strategy 1 [private]: msg=%s size=%.1fMB <= 300MB -> [within limit], using regular copy",
                        msg_id, sz_mb
                    )

            # Regular copy (non-private or alt stream skipped/fallback)
            result = await self._copy_message(self.bot, msg, target_chat_id, topic_id)
            return result.id if result else None
        except (errors.ChatForwardsRestrictedError,
                errors.ChannelPrivateError,
                errors.ChatAdminRequiredError) as e:
            logger.info("Strategy 1: msg=%s Bot lacks permission: %s", msg_id, type(e).__name__)
            return None
        except errors.FloodWaitError as e:
            return await self._handle_flood(e, self._try_bot_direct,
                                            source_chat_id, msg_id,
                                            target_chat_id, mode, topic_id, caller)
        except Exception as e:
            logger.warning("Strategy 1: msg=%s Bot error: %s", msg_id, e)
            return None

    async def _try_bot_direct_album(self, source_chat_id, msg_ids,
                                    target_chat_id, mode, topic_id,
                                    caller: str = "monitor") -> list[int]:
        is_private = (caller == "private") or (target_chat_id > 0)
        logger.info("Strategy 1 album: msgs=%s called caller=%s is_private=%s chat=%s mode=%s",
                    msg_ids, caller, is_private, source_chat_id, mode)
        try:
            source_ref = await self._resolve_source_for_bot(source_chat_id)
            if mode == "forward":
                result = await self.bot.forward_messages(
                    target_chat_id, msg_ids, source_ref)
                return self._extract_result_ids(result)

            # mode == "copy":
            # 1. Try native author-less album forward (drop_author=True) for unrestricted channels
            can_drop_author = self.caption_mode == "original"
            try:
                source_entity = await self.bot.get_entity(source_ref)
                if getattr(source_entity, "noforwards", False):
                    can_drop_author = False
            except Exception:
                pass

            if can_drop_author:
                try:
                    logger.info("Strategy 1 album: msgs=%s unrestricted channel, using native drop_author album forward (caller=%s)",
                                msg_ids, caller)
                    result = await self._forward_messages_drop_author(
                        target_chat_id, msg_ids, source_ref, topic_id=topic_id)
                    res_ids = self._extract_result_ids(result)
                    if res_ids:
                        logger.info("Strategy 1 album: msgs=%s native drop_author album forward succeeded -> target_msgs=%s (caller=%s)",
                                    msg_ids, res_ids, caller)
                        return res_ids
                except errors.ChatForwardsRestrictedError:
                    logger.info("Strategy 1 album: msgs=%s forwarding restricted, switching to restricted flow", msg_ids)
                except Exception as e:
                    logger.info("Strategy 1 album: msgs=%s native drop_author album forward error (%s: %s), switching to restricted flow",
                                msg_ids, type(e).__name__, e)

            # 2. Restricted or native forward failed: fetch message list
            msgs = await self._get_message_list_for_bot(source_chat_id, source_ref, msg_ids)
            if not msgs:
                logger.info("Strategy 1 album: Bot unable to fetch messages %s", msg_ids)
                return []

            if is_private:
                for m in msgs:
                    doc = getattr(getattr(m, "media", None), "document", None)
                    sz_bytes = getattr(doc, "size", 0)
                    sz_mb = sz_bytes / 1024 / 1024
                    if doc and sz_bytes > 300 * 1024 * 1024:
                        alt_res = self._select_best_alt_video(m)
                        if alt_res:
                            best_alt, res_str, codec_str = alt_res
                            alt_sz_bytes = getattr(best_alt, "size", 0)
                            alt_sz_mb = alt_sz_bytes / 1024 / 1024
                            if alt_sz_bytes > sz_bytes:
                                logger.info(
                                    "Strategy 1 album [private]: item msg=%s alt stream (%.1fMB) > original (%.1fMB) -> [skipped alt stream]",
                                    m.id, alt_sz_mb, sz_mb
                                )
                            else:
                                logger.info(
                                    "Strategy 1 album [private]: item msg=%s (%.1fMB) matched >300MB -> [selected alt stream] (%s, %s, %.1fMB, id=%s)",
                                    m.id, sz_mb, res_str, codec_str, alt_sz_mb, best_alt.id
                                )
                                m.media = MessageMediaDocument(document=best_alt)
                        else:
                            logger.info("Strategy 1 album [private]: item msg=%s (%.1fMB) -> [no alt MP4 stream]",
                                        m.id, sz_mb)
                    elif doc:
                        logger.info("Strategy 1 album [private]: item msg=%s (%.1fMB) -> [within limit]",
                                    m.id, sz_mb)

            result = await self._copy_album(self.bot, msgs, target_chat_id, topic_id)
            return self._extract_result_ids(result)
        except (errors.ChatForwardsRestrictedError,
                errors.ChannelPrivateError,
                errors.ChatAdminRequiredError) as e:
            logger.info("Strategy 1 album: Bot lacks permission: %s", type(e).__name__)
            return []
        except errors.FloodWaitError as e:
            return await self._handle_flood(
                e, self._try_bot_direct_album,
                source_chat_id, msg_ids, target_chat_id, mode, topic_id, caller)
        except Exception as e:
            logger.warning("Strategy 1 album: Bot error: %s", e)
            return []

    async def _try_userbot_read_bot_forward(self, source_chat_id, msg_id,
                                            target_chat_id, mode, topic_id,
                                            caller: str = "monitor",
                                            userbot: TelegramClient | None = None) -> int | None:
        ub = userbot or self.userbot
        try:
            msg = await self._get_single_message(ub, source_chat_id, msg_id)
            if not msg:
                logger.info("Strategy 2: msg=%s UserBot unable to fetch message", msg_id)
                return None
            if mode == "forward":
                result = await ub.forward_messages(
                    target_chat_id, msg_id, source_chat_id)
            else:
                try:
                    result = await self._copy_message(
                        self.bot, msg, target_chat_id, topic_id)
                except Exception as bot_err:
                    if not self.allow_userbot_write:
                        raise
                    # Bot cannot reuse UserBot's private file_reference; try UserBot server-side copy only when enabled
                    logger.info("Strategy 2: msg=%s Bot copy failed (%s), trying UserBot server-side copy",
                                msg_id, type(bot_err).__name__)
                    result = await self._copy_message(
                        ub, msg, target_chat_id, topic_id)
            return result.id if result else None
        except errors.ChatForwardsRestrictedError:
            logger.info("Strategy 2: msg=%s forwarding restricted", msg_id)
            return None
        except errors.FloodWaitError as e:
            return await self._handle_flood(e, self._try_userbot_read_bot_forward,
                                            source_chat_id, msg_id,
                                            target_chat_id, mode, topic_id, caller, ub)
        except Exception as e:
            logger.warning("Strategy 2: msg=%s error: %s", msg_id, e)
            return None

    async def _try_userbot_read_bot_forward_album(self, source_chat_id, msg_ids,
                                                  target_chat_id, mode, topic_id,
                                                  caller: str = "monitor",
                                                  userbot: TelegramClient | None = None) -> list[int]:
        ub = userbot or self.userbot
        try:
            msgs = await self._get_message_list(ub, source_chat_id, msg_ids)
            if not msgs:
                logger.info("Strategy 2 album: UserBot unable to fetch messages %s", msg_ids)
                return []
            if mode == "forward":
                result = await ub.forward_messages(
                    target_chat_id, msg_ids, source_chat_id)
            else:
                try:
                    result = await self._copy_album(self.bot, msgs, target_chat_id, topic_id)
                except Exception as bot_err:
                    if not self.allow_userbot_write:
                        raise
                    logger.info("Strategy 2 album: Bot copy failed (%s), trying UserBot server-side copy",
                                type(bot_err).__name__)
                    result = await self._copy_album(ub, msgs, target_chat_id, topic_id)
            return self._extract_result_ids(result)
        except errors.ChatForwardsRestrictedError:
            logger.info("Strategy 2 album: forwarding restricted")
            return []
        except errors.FloodWaitError as e:
            return await self._handle_flood(
                e, self._try_userbot_read_bot_forward_album,
                source_chat_id, msg_ids, target_chat_id, mode, topic_id, caller, ub)
        except Exception as e:
            logger.warning("Strategy 2 album: error: %s", e)
            return []

    async def _try_userbot_download_bot_upload(self, source_chat_id, msg_id,
                                               target_chat_id, topic_id,
                                               userbot: TelegramClient | None = None) -> int | None:
        ub = userbot or self.userbot
        try:
            msg = await self._get_single_message(ub, source_chat_id, msg_id)
            if not msg:
                logger.info("Strategy 3: msg=%s UserBot unable to fetch message", msg_id)
                return None

            reply_to = self._reply_to(topic_id)

            if is_file_media(msg):
                with tempfile.TemporaryDirectory() as tmpdir:
                    path = await self.media.download_media_to_path(msg, tmpdir, userbot=ub)
                    if path:
                        thumb_path = await self.media.download_video_thumb_to_path(msg, tmpdir, userbot=ub)
                        send_kwargs = self.media.build_send_file_kwargs(
                            msg, reply_to, thumb_path=thumb_path
                        )
                        result = await self.media.send_file_with_compat(
                            target_chat_id, path, **send_kwargs
                        )
                        return result.id if result else None
                    else:
                        logger.warning("Strategy 3: msg=%s media download failed", msg_id)
            elif msg.text:
                result = await self.bot.send_message(
                    target_chat_id, msg.text, reply_to=reply_to)
                return result.id if result else None
            else:
                logger.info("Strategy 3: msg=%s message has neither text nor media", msg_id)
            return None
        except errors.FloodWaitError as e:
            return await self._handle_flood(e, self._try_userbot_download_bot_upload,
                                            source_chat_id, msg_id,
                                            target_chat_id, topic_id, ub)
        except Exception as e:
            logger.warning("Strategy 3: msg=%s error: %s", msg_id, e)
            return None

    async def _try_userbot_download_bot_upload_album(self, source_chat_id, msg_ids,
                                                     target_chat_id, topic_id,
                                                     userbot: TelegramClient | None = None) -> list[int]:
        ub = userbot or self.userbot
        try:
            msgs = await self._get_message_list(ub, source_chat_id, msg_ids)
            if not msgs:
                logger.info("Strategy 3 album: UserBot unable to fetch messages %s", msg_ids)
                return []

            reply_to = self._reply_to(topic_id)
            media_msgs = [m for m in msgs if is_file_media(m)]
            if not media_msgs:
                logger.info("Strategy 3 album: no downloadable media")
                return []

            with tempfile.TemporaryDirectory() as tmpdir:
                ok_items = await self._download_album_media(media_msgs, tmpdir, userbot=ub)
                if not ok_items:
                    logger.warning("Strategy 3 album: media download failed")
                    return []

                ordered_items = sorted(ok_items, key=lambda item: item[0])
                captions = [self._format_caption(m.text) for _, m, _, _ in ordered_items]

                files = []
                for _, message, path, thumb_path in ordered_items:
                    item = await self.media.prepare_album_media_item(
                        message, path, thumb_path=thumb_path
                    )
                    files.append(item)

                has_video = any(self.media.is_video_message(m) for m in media_msgs)
                logger.info("Strategy 3 album upload: %d file(s), has_video=%s supports_streaming=%s",
                            len(files), has_video, has_video)
                result = await self.media.send_file_with_compat(
                    target_chat_id,
                    files,
                    caption=captions,
                    reply_to=reply_to,
                    part_size_kb=self.upload_part_size_kb,
                    supports_streaming=has_video,
                )
                return self._extract_result_ids(result)
        except errors.FloodWaitError as e:
            return await self._handle_flood(
                e, self._try_userbot_download_bot_upload_album,
                source_chat_id, msg_ids, target_chat_id, topic_id, ub)
        except Exception as e:
            logger.warning("Strategy 3 album: error: %s", e)
            return []

    async def build_source_link(self, source_chat_id: int, msg_id: int,
                                userbot: TelegramClient | None = None) -> str:
        """Build source message link (public or private)."""
        ub = userbot or self.userbot
        try:
            entity = await ub.get_entity(source_chat_id)
            username = getattr(entity, "username", None)
            if username:
                return f"https://t.me/{username}/{msg_id}"
        except Exception:
            pass
        chat_id = str(source_chat_id).replace("-100", "")
        return f"https://t.me/c/{chat_id}/{msg_id}"

    async def send_fail_marker(
        self,
        source_chat_id,
        msg_id,
        target_chat_id,
        topic_id,
        reason: str | None = None,
        userbot: TelegramClient | None = None,
    ) -> int | None:
        try:
            link = await self.build_source_link(source_chat_id, msg_id, userbot=userbot)
            reason_suffix = f" ({reason})" if reason else ""
            text = f"⚠️ Failed to forward message{reason_suffix}: {link}\n#fail2forward"
            result = await self.bot.send_message(
                target_chat_id, text,
                reply_to=topic_id if topic_id else None)
            return result.id if result else None
        except Exception as e:
            logger.error("Failed to send fail marker: msg=%s err=%s", msg_id, e)
            return None

    async def _download_album_media(self, media_msgs: list[Message], tmpdir: str,
                                    userbot: TelegramClient | None = None):
        sem = asyncio.Semaphore(self.album_download_concurrency)

        async def _download_one(index: int, message: Message):
            file_size = self.media.get_message_file_size(message) or 0
            is_large = (
                self.media.enable_fast_transfer
                and file_size >= self.media.fast_transfer_min_size_mb * 1024 * 1024
            )
            if is_large:
                # Large files are serialized by MediaTransferHelper's _large_download_lock for dedicated concurrent connections
                path = await self.media.download_media_to_path(message, tmpdir, userbot=userbot)
            else:
                # Small files (e.g. photos) use sem for lightweight concurrent single-connection downloads
                async with sem:
                    path = await self.media.download_media_to_path(message, tmpdir, userbot=userbot)

            thumb_path = None
            if path and self.media.is_video_message(message):
                thumb_path = await self.media.download_video_thumb_to_path(
                    message, tmpdir, userbot=userbot
                )
            return index, message, path, thumb_path

        tasks = [
            asyncio.create_task(_download_one(idx, m))
            for idx, m in enumerate(media_msgs)
        ]
        downloaded = await asyncio.gather(*tasks, return_exceptions=True)

        ok_items: list[tuple[int, Message, str, str | None]] = []
        for item in downloaded:
            if isinstance(item, Exception):
                logger.warning("Strategy 3 album: concurrent download error: %s", item)
                continue
            index, message, path, thumb_path = item
            if path:
                ok_items.append((index, message, path, thumb_path))
        return ok_items

    @staticmethod
    def _build_album_upload_payload(
        ok_items: list[tuple],
    ) -> tuple[list[str], list[str]]:
        ordered_items = sorted(ok_items, key=lambda item: item[0])
        files = [item[2] for item in ordered_items]
        captions = [item[1].text or "" for item in ordered_items]
        return files, captions

    async def _copy_message(self, client: TelegramClient, msg: Message,
                            target_chat_id: int, topic_id: int | None):
        reply_to = topic_id if topic_id else None
        if is_file_media(msg):
            send_kwargs = {}
            is_video = self.media.is_video_message(msg)
            if is_video:
                send_kwargs["supports_streaming"] = True
                self.media.ensure_video_streaming(msg)
                attrs = self.media.get_document_attributes(msg)
                if attrs:
                    send_kwargs["attributes"] = attrs
            logger.info("Single message copy: msg=%s has_video=%s supports_streaming=%s",
                        msg.id, is_video, bool(send_kwargs.get("supports_streaming")))
            return await client.send_file(
                target_chat_id, msg.media,
                caption=self._format_caption(msg.text),
                reply_to=reply_to,
                **send_kwargs)
        elif msg.text:
            return await client.send_message(
                target_chat_id, msg.text, reply_to=reply_to)
        return None

    async def _copy_album(self, client: TelegramClient, msgs: list[Message],
                          target_chat_id: int, topic_id: int | None):
        reply_to = topic_id if topic_id else None
        media_msgs = [m for m in msgs if is_file_media(m)]
        if not media_msgs:
            return None

        has_video = any(self.media.is_video_message(m) for m in media_msgs)
        for m in media_msgs:
            if self.media.is_video_message(m):
                self.media.ensure_video_streaming(m)

        if len(media_msgs) == 1:
            m = media_msgs[0]
            send_kwargs = {}
            is_video = self.media.is_video_message(m)
            if is_video:
                send_kwargs["supports_streaming"] = True
                attrs = self.media.get_document_attributes(m)
                if attrs:
                    send_kwargs["attributes"] = attrs
            logger.info("Album single copy: msg=%s has_video=%s supports_streaming=%s",
                        m.id, is_video, bool(send_kwargs.get("supports_streaming")))
            return await client.send_file(
                target_chat_id, m.media, caption=self._format_caption(m.text), reply_to=reply_to, **send_kwargs)

        files = [m.media for m in media_msgs]
        captions = [self._format_caption(m.text) for m in media_msgs]
        send_kwargs = {}
        if has_video:
            send_kwargs["supports_streaming"] = True
        logger.info("Album multi copy: count=%d has_video=%s supports_streaming=%s",
                    len(media_msgs), has_video, bool(send_kwargs.get("supports_streaming")))
        return await client.send_file(
            target_chat_id, files, caption=captions, reply_to=reply_to, **send_kwargs)

    @staticmethod
    def _extract_result_ids(result) -> list[int]:
        if not result:
            return []
        if isinstance(result, list):
            return [m.id for m in result if m]
        if getattr(result, "id", None):
            return [result.id]
        return []

    async def _handle_flood(self, error: errors.FloodWaitError,
                            retry_func, *args, _retry_count: int = 0):
        wait_seconds = error.seconds
        if wait_seconds > self.rl.max_flood_wait:
            logger.error("FloodWait %ds exceeds max_flood_wait %ds; aborting", wait_seconds, self.rl.max_flood_wait)
            return None
        if _retry_count >= self.max_retries:
            logger.error("FloodWait retry limit (%d) reached; aborting", self.max_retries)
            return None
        buf = self.flood_wait_buffer
        extra = random.uniform(float(buf[0]), float(buf[1])) if isinstance(buf, (list, tuple)) and len(buf) >= 2 else 0.0
        total_wait = wait_seconds + extra
        logger.warning("FloodWaitError: waiting %.1fs (%ds + %.1fs buffer) before retry (%d/%d)",
                       total_wait, wait_seconds, extra, _retry_count + 1, self.max_retries)
        self.rl.on_flood_wait()
        await asyncio.sleep(total_wait)
        try:
            return await retry_func(*args)
        except errors.FloodWaitError as next_err:
            return await self._handle_flood(
                next_err, retry_func, *args, _retry_count=_retry_count + 1
            )

    @staticmethod
    def _reply_to(topic_id: int | None) -> int | None:
        return topic_id if topic_id else None

    @staticmethod
    def _reply_kwargs(topic_id: int | None) -> dict:
        return {"reply_to": topic_id} if topic_id else {}

    async def _get_single_message(self, client: TelegramClient,
                                  chat_or_entity, msg_id: int) -> Message | None:
        msg = await client.get_messages(chat_or_entity, ids=msg_id)
        return msg if msg else None

    async def _get_single_message_for_bot(
        self,
        source_chat_id,
        chat_or_entity,
        msg_id: int,
    ) -> Message | None:
        msg = await self._get_single_message(self.bot, chat_or_entity, msg_id)
        if msg:
            return msg
        logger.info(
            "Strategy 1 probe: high-level get_messages missed chat=%s msg=%s ref=%s",
            source_chat_id, msg_id, self._describe_peer(chat_or_entity),
        )
        msgs = await self._raw_get_messages_for_bot(source_chat_id, chat_or_entity, [msg_id])
        return msgs[0] if msgs else None

    async def _get_message_list(self, client: TelegramClient,
                                chat_or_entity, msg_ids: list[int]) -> list[Message]:
        msgs = await client.get_messages(chat_or_entity, ids=msg_ids)
        return normalize_messages(msgs)

    async def _get_message_list_for_bot(
        self,
        source_chat_id,
        chat_or_entity,
        msg_ids: list[int],
    ) -> list[Message]:
        msgs = await self._get_message_list(self.bot, chat_or_entity, msg_ids)
        found_ids = {m.id for m in msgs if getattr(m, "id", None) is not None}
        missing_ids = [mid for mid in msg_ids if mid not in found_ids]
        if not missing_ids:
            return msgs

        logger.info(
            "Strategy 1 probe: high-level get_messages partially missed chat=%s want=%s got=%s ref=%s missing=%s",
            source_chat_id, msg_ids, sorted(found_ids), self._describe_peer(chat_or_entity), missing_ids,
        )
        raw_msgs = await self._raw_get_messages_for_bot(source_chat_id, chat_or_entity, missing_ids)
        merged: dict[int, Message] = {
            m.id: m for m in msgs if getattr(m, "id", None) is not None
        }
        for msg in raw_msgs:
            if getattr(msg, "id", None) is not None:
                merged[msg.id] = msg
        return [merged[mid] for mid in msg_ids if mid in merged]

    @staticmethod
    def _clamp_part_size_kb(value) -> int:
        try:
            n = int(value)
        except Exception:
            n = 512
        return max(32, min(512, n))

    async def _resolve_source_for_bot(self, source_chat_id):
        try:
            return await self.bot.get_input_entity(source_chat_id)
        except Exception:
            pass

        try:
            src = await self.userbot.get_entity(source_chat_id)
        except Exception:
            return source_chat_id

        username = getattr(src, "username", None)
        if username:
            try:
                return await self.bot.get_input_entity(username)
            except Exception:
                pass
        return source_chat_id

    async def _raw_get_messages_for_bot(
        self,
        source_chat_id,
        chat_or_entity,
        msg_ids: list[int],
    ) -> list[Message]:
        input_channel = await self._resolve_input_channel_for_bot(chat_or_entity, source_chat_id)
        if not input_channel:
            logger.info(
                "Strategy 1 probe: unable to build InputChannel chat=%s ref=%s",
                source_chat_id, self._describe_peer(chat_or_entity),
            )
            return []

        try:
            result = await self.bot(GetMessagesRequest(
                channel=input_channel,
                id=[InputMessageID(mid) for mid in msg_ids],
            ))
        except Exception as e:
            logger.info(
                "Strategy 1 probe: channels.getMessages failed chat=%s msg_ids=%s peer=%s err=%s",
                source_chat_id, msg_ids, self._describe_peer(input_channel), e,
            )
            return []

        messages = normalize_messages(getattr(result, "messages", None))
        valid = [
            m for m in messages
            if getattr(m, "id", None) is not None and type(m).__name__ != "MessageEmpty"
        ]
        logger.info(
            "Strategy 1 probe: channels.getMessages chat=%s msg_ids=%s peer=%s -> %s",
            source_chat_id, msg_ids, self._describe_peer(input_channel),
            [getattr(m, "id", None) for m in valid],
        )
        return valid

    async def _resolve_input_channel_for_bot(self, chat_or_entity, source_chat_id):
        candidates = [chat_or_entity]
        if source_chat_id not in candidates:
            candidates.append(source_chat_id)

        for candidate in candidates:
            try:
                input_peer = await self.bot.get_input_entity(candidate)
            except Exception:
                continue
            if hasattr(input_peer, "channel_id") and hasattr(input_peer, "access_hash"):
                return input_peer

        try:
            entity = await self.bot.get_entity(chat_or_entity)
        except Exception:
            entity = None
        if isinstance(entity, Channel):
            try:
                return await self.bot.get_input_entity(entity)
            except Exception:
                pass
        return None

    @staticmethod
    def _describe_peer(peer) -> str:
        if peer is None:
            return "None"
        fields = []
        for name in ("channel_id", "chat_id", "user_id", "access_hash", "username", "title"):
            value = getattr(peer, name, None)
            if value is not None:
                fields.append(f"{name}={value}")
        return f"{type(peer).__name__}({', '.join(fields)})" if fields else type(peer).__name__


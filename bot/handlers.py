"""Bot command handlers: register all Telegram Bot commands."""
import asyncio
import html
import logging
import re
import yaml

from telethon import TelegramClient, events, errors, Button
from telethon.tl import types
from telethon.tl.functions.channels import GetParticipantRequest, GetFullChannelRequest

from bot.link_parser import (
    ParsedLink,
    parse_link,
    resolve_chat_id,
    resolve_linked_chat,
)
from bot.handler_common import (
    STATUS_EMOJI,
    FetchTarget,
    ParsedSource,
    extract_command_args,
    extract_tg_link,
)
from bot.telegram_utils import (
    resolve_topic_name, describe_source,
    get_target_topic_id, build_source_link, truncate,
)
from core.message_logic import (
    classify_message_kind,
    collect_album_messages,
    is_file_media,
)
from core.base_component import SyncComponentBase
from core.syncer import Syncer
from core.restricted_syncer import RestrictedSyncer
from core.monitor import MonitorManager
from core.rate_limiter import _get_dynamic_rate_limit
from core.userbot_manager import UserBotManager
from db.database import Database
from db import models

logger = logging.getLogger("tg_forward_bot.handlers")

def register_handlers(bot: TelegramClient, userbot: TelegramClient,
                      db: Database, config: dict,
                      monitor_manager: MonitorManager,
                      userbot_manager: UserBotManager | None = None):
    admin_ids = set(config.get("admin_ids", []))
    allow_public = config.get("allow_public_resolve", False)
    append_source_link = config.get("append_source_link", False)
    syncer = Syncer(bot, userbot, db, config, userbot_manager=userbot_manager)
    restricted_syncer = RestrictedSyncer(bot, userbot, db, config, userbot_manager=userbot_manager)
    forwarder = monitor_manager.forwarder
    _sync_tasks: dict[int, asyncio.Task] = {}

    def is_admin(user_id: int) -> bool:
        return user_id in admin_ids

    def _is_admin_via_chat_identity(event) -> bool:
        """Support anonymous admin / channel identity messages."""
        if not (event.is_group or event.is_channel):
            return False
        msg = getattr(event, "message", None)
        if msg is None:
            return False
        from_id = getattr(msg, "from_id", None)
        if from_id is None:
            # Anonymous admin messages typically have empty from_id (Telethon).
            return True
        return isinstance(from_id, types.PeerChannel)

    async def _chat_has_configured_admin(chat_id: int) -> bool:
        """Check whether the target group/channel includes any configured admin."""
        try:
            admins = await bot.get_participants(
                chat_id,
                filter=types.ChannelParticipantsAdmins(),
            )
        except Exception as e:
            logger.warning("Failed to fetch admin list chat=%s err=%s", chat_id, e)
            return False
        admin_member_ids = {u.id for u in admins if getattr(u, "id", None) is not None}
        return bool(admin_member_ids & admin_ids)

    async def _require_admin(event, *, alert: bool = False) -> bool:
        """Unified admin permission check."""
        if event.sender_id is not None and is_admin(event.sender_id):
            return True
        if event.is_private:
            pass
        elif _is_admin_via_chat_identity(event):
            if await _chat_has_configured_admin(event.chat_id):
                return True
        if alert:
            await event.answer("⛔ Permission denied", alert=True)
        else:
            await event.reply("⛔ Permission denied")
        return False

    async def _get_task_or_alert(event, task_id: int) -> dict | None:
        """Fetch task by task_id, or show alert if not found."""
        task = await models.get_task(db, task_id)
        if task:
            return task
        await event.answer("Task not found", alert=True)
        return None

    # ------------------------------------------------------------------
    # Internal shared helpers
    # ------------------------------------------------------------------

    async def _resolve_chat_id_connected(parsed: ParsedLink) -> int | None:
        """Resolve chat_id for parsed link; ensure primary UserBot is connected if network lookup is needed."""
        if userbot_manager and not isinstance(parsed.chat_id, int):
            await userbot_manager.ensure_connected(userbot)
        return await resolve_chat_id(userbot, parsed)

    async def _parse_source(event) -> ParsedSource | None:
        """Parse Telegram link from command message and return ParsedSource."""
        text = event.raw_text
        mode = "forward" if "--forward" in text else "copy"
        link = extract_tg_link(text)
        if not link:
            await event.reply("❌ Please provide a valid Telegram link")
            return None
        parsed = parse_link(link)
        if not parsed:
            await event.reply("❌ Failed to parse link")
            return None
        source_id = await _resolve_chat_id_connected(parsed)
        if not source_id:
            await event.reply("❌ Unable to access source channel/group")
            return None
        return ParsedSource(parsed=parsed, source_id=source_id, mode=mode)

    async def _resolve_target(
        event, target_token: str | None
    ) -> tuple[int, int | None] | None:
        """Resolve an optional target argument (t.me link, @username, or chat_id).

        Falls back to the current chat/topic when target_token is omitted.
        """
        if not target_token:
            return event.chat_id, get_target_topic_id(event)

        target_chat_id: int | None = None
        target_topic_id: int | None = None

        link = extract_tg_link(target_token)
        if link:
            parsed_target = parse_link(link)
            if not parsed_target:
                await event.reply("❌ Invalid target link")
                return None
            if isinstance(parsed_target.chat_id, int):
                target_chat_id = parsed_target.chat_id
            else:
                target_chat_id = await resolve_chat_id(bot, parsed_target)
                if not target_chat_id:
                    target_chat_id = await _resolve_chat_id_connected(parsed_target)
            if not target_chat_id:
                await event.reply("❌ Unable to access target channel/group")
                return None
            target_topic_id = (
                parsed_target.topic_id
                if parsed_target.topic_id is not None
                else parsed_target.msg_id
            )
        elif target_token.lstrip("-").isdigit():
            target_chat_id = int(target_token)
        elif target_token.startswith("@") and len(target_token) > 1:
            username = target_token.lstrip("@")
            parsed_user = ParsedLink(chat_id=username)
            target_chat_id = await resolve_chat_id(bot, parsed_user)
            if not target_chat_id:
                target_chat_id = await _resolve_chat_id_connected(parsed_user)
            if not target_chat_id:
                await event.reply(f"❌ Unable to resolve target {target_token}")
                return None
        else:
            await event.reply(
                f"❌ Invalid target `{target_token}`. Provide a t.me link, @username, or numeric chat ID."
            )
            return None

        try:
            await bot.get_input_entity(target_chat_id)
        except Exception:
            try:
                await bot.get_entity(target_chat_id)
            except Exception:
                await event.reply(
                    "❌ Bot cannot access the target channel/group. Make sure the Bot is added as an administrator in the target."
                )
                return None

        return target_chat_id, target_topic_id

    async def _resolve_topic_display_name(
        chat_id: int, topic_id: int | None, *, prefer_bot: bool = False
    ) -> str:
        """Resolve topic/thread name, preferring forum topic title and falling back to top message."""
        if not topic_id:
            return ""

        fallback = f"#{topic_id}"
        forum_clients = [userbot] if prefer_bot else [userbot, bot]
        for client in forum_clients:
            name = await resolve_topic_name(client, chat_id, topic_id)
            if name and name != fallback:
                return name

        # General topic (id=1) has no messageActionTopicCreate service message;
        # do not fall back to get_messages(ids=1) or it would read the first user message.
        if topic_id == 1:
            return "General"

        # Non-forum threads (comment threads / regular threads) may also have top_msg_id.
        thread_clients = [bot, userbot] if prefer_bot else [userbot, bot]
        for client in thread_clients:
            try:
                top_msg = await client.get_messages(chat_id, ids=topic_id)
            except Exception:
                continue
            if not top_msg:
                continue
            action = getattr(top_msg, "action", None)
            action_title = getattr(action, "title", None) if action else None
            if action_title:
                return action_title
            raw = (getattr(top_msg, "raw_text", None) or "").strip()
            if raw:
                return truncate(raw.splitlines()[0], 20)
            text = (getattr(top_msg, "message", None) or "").strip()
            if text:
                return truncate(text.splitlines()[0], 20)

        return "Unknown Thread"

    async def _describe_source_for_display(
        source_id: int, parsed: ParsedLink, client: TelegramClient | None = None
    ) -> str:
        """Build source description, preferring the real topic name."""
        ub = client or userbot
        source_desc = await describe_source(ub, source_id, parsed)
        if not parsed.topic_id:
            return source_desc
        topic_name = await _resolve_topic_display_name(source_id, parsed.topic_id)
        return source_desc.replace(
            f'Topic "#{parsed.topic_id}"',
            f'Topic "{topic_name}"',
        )

    async def _resolve_chat_meta(
        client: TelegramClient, chat_id: int
    ) -> tuple[str, str, str]:
        """Resolve entity metadata: (kind, visibility, name)."""
        try:
            entity = await client.get_entity(chat_id)
            if isinstance(entity, types.Channel):
                kind = "Channel" if getattr(entity, "broadcast", False) else "Group"
                username = getattr(entity, "username", None)
                if username:
                    return kind, "Public", f"@{username}"
                title = getattr(entity, "title", None) or str(chat_id)
                return kind, "Private", title

            title = getattr(entity, "title", None)
            if title:
                return "Group", "", title
            first_name = getattr(entity, "first_name", None)
            if first_name:
                return "Group", "", first_name
        except Exception:
            pass
        return "Channel/Group", "", str(chat_id)

    async def _format_chat_topic_display(
        chat_id: int,
        topic_id: int | None,
        *,
        prefer_bot: bool = False,
        short: bool = False,
    ) -> str:
        """Format display string: Channel/Group + Topic."""
        clients = [bot, userbot] if prefer_bot else [userbot, bot]
        kind, visibility, name = "Channel/Group", "", str(chat_id)
        for client in clients:
            kind, visibility, name = await _resolve_chat_meta(client, chat_id)
            if name != str(chat_id):
                break

        if short:
            base = f"{kind[:1]}:{truncate(name, 12)}"
        else:
            vis_part = f"{visibility} " if visibility else ""
            base = f"{kind} | {vis_part}{name}"

        if topic_id:
            topic_name = await _resolve_topic_display_name(
                chat_id, topic_id, prefer_bot=prefer_bot
            )
            if short:
                base += f"/{truncate(topic_name, 8)}"
            else:
                base += f' + Topic "{topic_name}"'
        return base

    async def _ensure_userbot_joined_source_for_monitor(
        source_chat_id: int, source_topic_id: int | None
    ) -> tuple[bool, str | None, TelegramClient | None]:
        """Verify monitor prerequisite: UserBot has joined the source. Returns (ok, reason, active_userbot)."""
        active_ub = None
        if userbot_manager:
            active_ub, _ = await userbot_manager.resolve_accessible_userbot(source_chat_id)
        if not active_ub:
            active_ub = userbot

        try:
            entity = await active_ub.get_entity(source_chat_id)
        except (ValueError, errors.ChannelPrivateError):
            source_text = await _format_chat_topic_display(
                source_chat_id, source_topic_id
            )
            return (
                False,
                "❌ /monitor requires the UserBot to join the source first.\n"
                f"📌 Source: {source_text}\n"
                "Please have the UserBot join this source, then run /monitor again.",
                None,
            )
        except Exception as e:
            logger.warning("Failed to verify UserBot membership for source=%s err=%s", source_chat_id, e)
            source_text = await _format_chat_topic_display(
                source_chat_id, source_topic_id
            )
            return (
                False,
                "❌ Unable to verify UserBot access to the source. Please ensure the UserBot has joined.\n"
                f"📌 Source: {source_text}",
                None,
            )

        # Channel/supergroup uses participant check; other chats pass by default.
        if not isinstance(entity, types.Channel):
            return True, None, active_ub

        try:
            me = await active_ub.get_me()
            await active_ub(GetParticipantRequest(channel=entity, participant=me.id))
            return True, None, active_ub
        except errors.UserNotParticipantError:
            source_text = await _format_chat_topic_display(
                source_chat_id, source_topic_id
            )
            return (
                False,
                "❌ /monitor inactive: UserBot has not joined the source.\n"
                f"📌 Source: {source_text}\n"
                "Please have the UserBot join this channel/group, then run /monitor again.",
                None,
            )
        except errors.ChannelPrivateError:
            source_text = await _format_chat_topic_display(
                source_chat_id, source_topic_id
            )
            return (
                False,
                "❌ /monitor inactive: source is private and UserBot lacks access.\n"
                f"📌 Source: {source_text}\n"
                "Please have the UserBot join this source and retry.",
                None,
            )
        except Exception as e:
            logger.warning("GetParticipant check failed source=%s err=%s", source_chat_id, e)
            # In some cases participant lists are restricted; fall back to read probe.
            try:
                await active_ub.get_messages(source_chat_id, limit=1)
                return True, None, active_ub
            except Exception:
                source_text = await _format_chat_topic_display(
                    source_chat_id, source_topic_id
                )
                return (
                    False,
                    "❌ /monitor requires the UserBot to be able to read source messages, but it currently cannot.\n"
                    f"📌 Source: {source_text}\n"
                    "Please have the UserBot join this source and retry.",
                    None,
                )

    async def _stop_running_task(task: dict):
        """Stop a running task (sync / sync_restricted / monitor)."""
        tid = task["id"]
        if task["type"] in ("sync", "sync_restricted"):
            syncer.cancel(tid)
            restricted_syncer.cancel(tid)
            at = _sync_tasks.pop(tid, None)
            if at:
                at.cancel()
        else:
            await monitor_manager.stop_monitor(tid)

    async def _build_task_buttons(tasks: list) -> list:
        """Build single-column inline buttons for the task list."""
        buttons = []
        for t in tasks:
            emoji = "🔄" if t["type"] in ("sync", "sync_restricted") else "👁"
            status = STATUS_EMOJI.get(t["status"], "❓")
            src = await _format_chat_topic_display(
                t["source_chat_id"], t["source_topic_id"], short=True
            )
            label = f"{status}{emoji} #{t['id']} {src}"
            buttons.append([Button.inline(truncate(label, 48), data=f"task:{t['id']}")])
        buttons.append([Button.inline("🗑 Clear All Tasks", data="clear_all")])
        return buttons

    async def _resolve_private_fetch_target(parsed: ParsedLink,
                                            source_id: int,
                                            client: TelegramClient | None = None) -> FetchTarget | None:
        """Resolve a private-chat parsed link into the actual fetch chat/msg."""
        fetch_chat_id = source_id
        target_msg_id = parsed.msg_id
        ub = client or userbot
        if parsed.comment_id:
            if userbot_manager:
                await userbot_manager.ensure_connected(ub)
            linked_id = await resolve_linked_chat(ub, source_id)
            if not linked_id:
                return None
            fetch_chat_id = linked_id
            target_msg_id = parsed.comment_id
            logger.info("Comment link -> discussion group %s message %s", fetch_chat_id, parsed.comment_id)
        return FetchTarget(chat_id=fetch_chat_id, msg_id=target_msg_id)

    async def _pre_warm_bot_cache(
        parsed: ParsedLink, source_id: int, fetch_chat_id: int
    ):
        """Try to pre-warm Bot entity cache so Strategy 1 (Bot direct) can hit.

        While the handler still holds the original username string (parsed.chat_id),
        use it so the Bot resolves and caches access_hash with Telegram.
        """
        # Skip if already cached
        try:
            await bot.get_input_entity(fetch_chat_id)
            return
        except Exception:
            pass

        original_username = (
            parsed.chat_id if isinstance(parsed.chat_id, str) else None
        )
        if not original_username:
            return  # Private link (numeric ID only), no username available

        try:
            channel_entity = await bot.get_entity(original_username)
            logger.info("Bot pre-warm: resolved @%s", original_username)
        except Exception as e:
            logger.debug("Bot pre-warm @%s failed: %s", original_username, e)
            return

        try:
            await bot.get_input_entity(channel_entity)
            logger.info("Bot pre-warm: cached source peer @%s", original_username)
        except Exception as e:
            logger.debug("Bot pre-warm source peer failed @%s: %s", original_username, e)

        # Comment link: fetch_chat_id is the discussion group rather than the channel
        if parsed.comment_id and fetch_chat_id != source_id:
            try:
                await bot(GetFullChannelRequest(channel_entity))
                logger.info("Bot pre-warm: resolved discussion group (from @%s)", original_username)
            except Exception as e:
                logger.debug("Bot pre-warm discussion group failed: %s", e)
            try:
                discussion_entity = await bot.get_entity(fetch_chat_id)
                await bot.get_input_entity(discussion_entity)
                logger.info("Bot pre-warm: cached discussion peer %s", fetch_chat_id)
            except Exception as e:
                logger.debug("Bot pre-warm discussion peer failed %s: %s", fetch_chat_id, e)

    def _build_source_url(raw_text: str, parsed: ParsedLink, source_id: int) -> str:
        raw_link = extract_tg_link(raw_text)
        if raw_link:
            cleaned = re.sub(r'([?&])single\b(=[^&]*)?', '', raw_link)
            cleaned = cleaned.replace("?&", "?").rstrip("?&")
            if cleaned.startswith("http://") or cleaned.startswith("https://"):
                return cleaned
        if parsed.is_private:
            clean_id = str(source_id).replace("-100", "").lstrip("-")
            if parsed.topic_id:
                url = f"https://t.me/c/{clean_id}/{parsed.topic_id}/{parsed.msg_id}"
            else:
                url = f"https://t.me/c/{clean_id}/{parsed.msg_id}"
        else:
            if parsed.topic_id:
                url = f"https://t.me/{parsed.chat_id}/{parsed.topic_id}/{parsed.msg_id}"
            else:
                url = f"https://t.me/{parsed.chat_id}/{parsed.msg_id}"
        if parsed.comment_id:
            url += f"?comment={parsed.comment_id}"
        return url

    async def _append_link_to_target(target_chat_id: int, target_msg_id: int,
                                     base_text: str, source_url: str,
                                     is_media: bool = False):
        link_tag = f"[Source Link]({source_url})"
        max_len = 1024 if is_media else 4096
        base = base_text or ""
        if base:
            combined = f"{base}\n\n{link_tag}"
            if len(combined) > max_len:
                overflow = len(combined) - max_len
                cut_len = max(0, len(base) - overflow - 3)
                base = base[:cut_len] + "..."
                combined = f"{base}\n\n{link_tag}"
        else:
            combined = link_tag

        logger.info("Preparing to append source link in private chat: target_msg=%s is_media=%s source_url=%s",
                    target_msg_id, is_media, source_url)
        try:
            await bot.edit_message(
                target_chat_id, target_msg_id,
                text=combined,
                parse_mode="md",
                link_preview=False,
            )
            logger.info("Appended source link in private chat: target_msg=%s", target_msg_id)
        except errors.MessageNotModifiedError:
            pass
        except Exception as e:
            logger.warning("Failed to append Markdown source link in private chat (%s: %s), trying HTML fallback",
                           type(e).__name__, e)
            try:
                html_link = f'<a href="{html.escape(source_url)}">Source Link</a>'
                if base:
                    esc_base = html.escape(base)
                    html_combined = f"{esc_base}\n\n{html_link}"
                    if len(html_combined) > max_len:
                        overflow = len(html_combined) - max_len
                        cut_len = max(0, len(esc_base) - overflow - 3)
                        esc_base = esc_base[:cut_len] + "..."
                        html_combined = f"{esc_base}\n\n{html_link}"
                else:
                    html_combined = html_link

                await bot.edit_message(
                    target_chat_id, target_msg_id,
                    text=html_combined,
                    parse_mode="html",
                    link_preview=False,
                )
                logger.info("Appended source link via HTML fallback in private chat: target_msg=%s", target_msg_id)
            except Exception as e2:
                logger.warning("Failed to append source link in private chat: target_msg=%s, err=%s", target_msg_id, e2)

    async def _forward_private_message(event, fetch_chat_id: int, msg,
                                       parsed: ParsedLink,
                                       client: TelegramClient | None = None,
                                       source_url: str | None = None):
        """Unified forwarding logic after resolving a link in private chat."""
        ub = client or userbot
        reply_to_id = event.message.id
        kind = classify_message_kind(msg, single=parsed.single)
        if kind == "album":
            album_msgs = await collect_album_messages(
                ub, fetch_chat_id, msg, window=10)
            logger.info("Media album: %d items, grouped_id=%s",
                        len(album_msgs), msg.grouped_id)
            source_ids = [m.id for m in album_msgs]
            target_ids = await forwarder.forward_album(
                fetch_chat_id, source_ids, event.chat_id, mode="copy",
                target_topic_id=reply_to_id, caller="private", userbot=ub)
            if not target_ids:
                await event.reply("❌ Forwarding failed after trying all strategies")
                return

            if append_source_link and source_url and target_ids:
                # Find the index of the album item with a caption; default to the first item (index 0)
                caption_idx = 0
                for idx, m in enumerate(album_msgs):
                    if m.text:
                        caption_idx = idx
                        break
                target_msg_id = target_ids[caption_idx] if caption_idx < len(target_ids) else target_ids[0]
                base_text = album_msgs[caption_idx].text if caption_idx < len(album_msgs) else ""
                await _append_link_to_target(event.chat_id, target_msg_id, base_text or "", source_url, is_media=True)
            return

        if kind in ("media", "text"):
            if kind == "media":
                logger.info("Single media message")
            else:
                logger.info("Plain text message")
            target_id = await forwarder.forward_message(
                fetch_chat_id, msg.id, event.chat_id, mode="copy",
                target_topic_id=reply_to_id, caller="private", userbot=ub)
            if not target_id:
                await event.reply("❌ Forwarding failed after trying all strategies")
                return

            if append_source_link and source_url and target_id:
                is_media = (kind == "media")
                await _append_link_to_target(event.chat_id, target_id, msg.text or "", source_url, is_media=is_media)
            return

        await event.reply("❌ Message content is empty")

    async def _parse_private_link_and_source(
        event,
    ) -> tuple[ParsedLink, int] | None:
        link = extract_tg_link(event.raw_text)
        if not link:
            return None

        parsed = parse_link(link)
        if not parsed or not parsed.msg_id:
            await event.reply("❌ Failed to parse link; a message ID is required")
            return None

        source_id = await _resolve_chat_id_connected(parsed)
        if not source_id:
            await event.reply("❌ Unable to access this channel/group")
            return None

        return parsed, source_id

    async def _fetch_private_target_message(event, fetch_target: FetchTarget,
                                            client: TelegramClient | None = None):
        ub = client or userbot
        try:
            msg = await ub.get_messages(fetch_target.chat_id, ids=fetch_target.msg_id)
            if not msg:
                await event.reply("❌ Message not found")
                return None
            return msg
        except ValueError as e:
            if "input entity" in str(e):
                await event.reply("❌ UserBot has not joined this private channel/group and cannot access it")
            else:
                await event.reply(f"❌ Failed to fetch message: {e}")
            logger.warning("Private link resolution failed: %s", e)
        except errors.ChannelPrivateError:
            await event.reply("❌ This channel/group is private and UserBot has not joined")
        except Exception as e:
            logger.warning("Private link resolution failed: %s", e)
            await event.reply(f"❌ Failed to fetch message: {e}")
        return None

    # ------------------------------------------------------------------
    # Command handlers
    # ------------------------------------------------------------------

    @bot.on(events.NewMessage(pattern=r"/start(?:@\w+)?$"))
    async def on_start(event):
        logger.info("Received /start command from user=%s chat=%s", event.sender_id, event.chat_id)
        await event.reply(
            "🤖 Telegram Forward Bot\n\n"
            "Features:\n"
            "• Send a link in private chat -> Resolve restricted content\n"
            "• /sync <link> [target] -> Sync historical messages to current chat or target channel\n"
            "• /syncrestrictedmsg <link> [target] -> Resend restricted messages via Takeout export API\n"
            "• /takeout <link> [target] -> Resolve a single message/album via Takeout export API\n"
            "• /monitor <link> [target] -> Monitor new messages and forward (UserBot must join source first)\n"
            "• /list -> Manage all tasks\n"
            "• /settings -> View settings")

    @bot.on(events.NewMessage(pattern=r"/help(?:@\w+)?$"))
    async def on_help(event):
        await event.reply(
            "📖 Usage Instructions:\n\n"
            "/sync <link> [target] [--forward] — Sync source history to current chat or target\n"
            "/syncrestrictedmsg <link> [target] — Resend restricted messages via Takeout export API\n"
            "/takeout <link> [target] — Resolve a single message/album via Takeout export API\n"
            "/monitor <link> [target] [--forward] — Monitor new source messages (UserBot must join source first)\n"
            "/list — Manage all tasks (pause/resume/delete)\n"
            "/settings — View rate limit settings\n\n"
            "Target formats (optional; defaults to current chat):\n"
            "• @target_channel\n"
            "• https://t.me/target_channel or https://t.me/c/123456\n"
            "• -1001234567890 (numeric chat ID)\n\n"
            "Source link formats:\n"
            "• https://t.me/channel/123\n"
            "• https://t.me/c/123456/789\n"
            "• https://t.me/c/123456/3/962 (topic)")

    @bot.on(events.NewMessage(pattern=r"/sync(?:@\w+)?\s+"))
    async def on_sync(event):
        logger.info("Received /sync command from user=%s chat=%s", event.sender_id, event.chat_id)
        if not await _require_admin(event):
            return

        result = await _parse_source(event)
        if not result:
            return
        parsed = result.parsed
        source_id = result.source_id
        mode = result.mode

        args = extract_command_args(event.raw_text)
        target_token = args[1] if len(args) >= 2 else None
        target_res = await _resolve_target(event, target_token)
        if not target_res:
            return
        target_chat_id, target_topic_id = target_res
        notify_topic_id = get_target_topic_id(event)

        active_ub = None
        if userbot_manager:
            active_ub, err_msg = await userbot_manager.resolve_accessible_userbot(source_id)
            if not active_ub and parsed.is_private:
                await event.reply(f"❌ {err_msg or 'None of the configured UserBots have joined this private channel/group'}")
                return

        logger.info("Creating sync task: source=%s topic=%s -> target=%s target_topic=%s mode=%s (UserBot: %s)",
                     source_id, parsed.topic_id, target_chat_id, target_topic_id, mode,
                     getattr(active_ub, '_phone', 'default'))
        task_id = await models.create_task(
            db, "sync", source_id, target_chat_id, mode,
            source_topic_id=parsed.topic_id,
            target_topic_id=target_topic_id)

        rl = _get_dynamic_rate_limit(config)
        interval = rl.get("forward_interval", [2, 5])
        source_desc = await _format_chat_topic_display(source_id, parsed.topic_id)
        target_desc = await _format_chat_topic_display(
            target_chat_id, target_topic_id, prefer_bot=True
        )
        start_msg = await event.reply(
            f"🚀 Sync task #{task_id} created\n"
            f"📌 Source: {source_desc}\n"
            f"🎯 Target: {target_desc}\n"
            f"⏱ Interval: {interval[0]}-{interval[1]}s/msg\n"
            f"📋 Mode: {mode}")

        task = asyncio.create_task(syncer.start_sync(
            task_id, source_id, target_chat_id, mode,
            source_topic_id=parsed.topic_id,
            target_topic_id=target_topic_id,
            notify_chat_id=event.chat_id,
            notify_topic_id=notify_topic_id,
            notify_reply_to_msg_id=start_msg.id,
            userbot=active_ub))
        _sync_tasks[task_id] = task

    @bot.on(events.NewMessage(pattern=r"/syncrestrictedmsg(?:@\w+)?\s+"))
    async def on_sync_restricted(event):
        logger.info("Received /syncrestrictedmsg command from user=%s chat=%s", event.sender_id, event.chat_id)
        if not await _require_admin(event):
            return

        result = await _parse_source(event)
        if not result:
            return
        parsed = result.parsed
        source_id = result.source_id

        args = extract_command_args(event.raw_text)
        target_token = args[1] if len(args) >= 2 else None
        target_res = await _resolve_target(event, target_token)
        if not target_res:
            return
        target_chat_id, target_topic_id = target_res
        notify_topic_id = get_target_topic_id(event)

        active_ub = None
        if userbot_manager:
            active_ub, err_msg = await userbot_manager.resolve_accessible_userbot(source_id)
            if not active_ub and parsed.is_private:
                await event.reply(f"❌ {err_msg or 'None of the configured UserBots have joined this private channel/group'}")
                return

        logger.info(
            "Creating restricted sync task: source=%s topic=%s -> target=%s target_topic=%s (UserBot: %s)",
            source_id, parsed.topic_id, target_chat_id, target_topic_id,
            getattr(active_ub, '_phone', 'default')
        )
        task_id = await models.create_task(
            db, "sync_restricted", source_id, target_chat_id, "copy",
            source_topic_id=parsed.topic_id,
            target_topic_id=target_topic_id,
        )

        rl = _get_dynamic_rate_limit(config)
        interval = rl.get("forward_interval", [2, 5])
        source_desc = await _format_chat_topic_display(source_id, parsed.topic_id)
        target_desc = await _format_chat_topic_display(
            target_chat_id, target_topic_id, prefer_bot=True
        )
        start_msg = await event.reply(
            f"🔓 Restricted sync task #{task_id} created\n"
            f"📌 Source: {source_desc}\n"
            f"🎯 Target: {target_desc}\n"
            f"⏱ Interval: {interval[0]}-{interval[1]}s/msg\n"
            f"📋 Mode: Takeout + Copy (restricted messages only)"
        )

        task = asyncio.create_task(restricted_syncer.start_sync(
            task_id, source_id, target_chat_id,
            source_topic_id=parsed.topic_id,
            target_topic_id=target_topic_id,
            notify_chat_id=event.chat_id,
            notify_topic_id=notify_topic_id,
            notify_reply_to_msg_id=start_msg.id,
            userbot=active_ub,
        ))
        _sync_tasks[task_id] = task

    @bot.on(events.NewMessage(pattern=r"^/takeout(?:@\w+)?(?:\s+(.+))?$"))
    async def on_takeout(event):
        """Resolve a single link or replied message via the Takeout export API."""
        if event.is_private:
            if not allow_public and not is_admin(event.sender_id):
                await event.reply("⛔ Permission denied for this command")
                return
        else:
            if not await _require_admin(event):
                return

        args = extract_command_args(event.raw_text)
        link = extract_tg_link(event.raw_text)
        target_token = args[1] if (link and len(args) >= 2) else None
        if not link and event.is_reply:
            reply = await event.get_reply_message()
            if reply and reply.raw_text:
                link = extract_tg_link(reply.raw_text)
                target_token = args[0] if len(args) >= 1 else None

        if not link:
            await event.reply("❌ Please provide a valid Telegram message link, or reply to a message containing a link.\nFormat: `/takeout <link>`")
            return

        parsed = parse_link(link)
        if not parsed or not parsed.msg_id:
            await event.reply("❌ Failed to parse link; it must contain a message ID")
            return

        source_id = await _resolve_chat_id_connected(parsed)
        if not source_id:
            await event.reply("❌ Unable to access source channel/group")
            return

        fetch_target = await _resolve_private_fetch_target(parsed, source_id)
        if not fetch_target:
            await event.reply("❌ Unable to get discussion group entity; comment link cannot be resolved")
            return

        # Probe multiple UserBots in priority order (Round 1 local session cache, Round 2 dialogs refresh)
        active_ub = userbot
        if userbot_manager:
            active_ub, err_msg = await userbot_manager.resolve_accessible_userbot(
                fetch_target.chat_id, fetch_target.msg_id
            )
            if not active_ub:
                await event.reply(f"❌ {err_msg or 'None of the configured UserBots have joined this private channel/group'}")
                return

        phone = getattr(active_ub, "_phone", "default")
        ub_idx = getattr(active_ub, "_userbot_index", 1)
        source_desc = await _describe_source_for_display(source_id, parsed, client=active_ub)
        logger.info("Received /takeout command: user=%s chat=%s source=%s msg=%s (UserBot: #%d %s)",
                    event.sender_id, event.chat_id, source_desc, fetch_target.msg_id, ub_idx, phone)

        target_res = await _resolve_target(event, target_token)
        if not target_res:
            return
        target_chat_id, target_topic_id = target_res
        real_chat_id = SyncComponentBase._ensure_supergroup_id(fetch_target.chat_id)
        source_url = _build_source_url(link, parsed, source_id)

        try:
            logger.info("Starting Takeout session for UserBot #%d [%s]...", ub_idx, phone)
            async with active_ub.takeout() as takeout:
                logger.info("Takeout session established, fetching target message real_chat=%s msg_id=%s...",
                            real_chat_id, fetch_target.msg_id)
                msg = await takeout.get_messages(real_chat_id, ids=fetch_target.msg_id)
                if not msg:
                    await event.reply("❌ Message not found or unavailable via Takeout")
                    return

                kind = classify_message_kind(msg, single=parsed.single)
                if kind == "album":
                    album_msgs = await collect_album_messages(
                        takeout, real_chat_id, msg, window=10
                    )
                    logger.info("Takeout media album: %d items, grouped_id=%s",
                                len(album_msgs), msg.grouped_id)

                    if append_source_link and source_url:
                        caption_idx = 0
                        for idx, m in enumerate(album_msgs):
                            if m.text:
                                caption_idx = idx
                                break
                        base = album_msgs[caption_idx].text or ""
                        link_tag = f"[Source Link]({source_url})"
                        new_text = f"{base}\n\n{link_tag}" if base else link_tag
                        if len(new_text) > 1024:
                            overflow = len(new_text) - 1024
                            cut_len = max(0, len(base) - overflow - 3)
                            base = base[:cut_len] + "..."
                            new_text = f"{base}\n\n{link_tag}"
                        album_msgs[caption_idx].message = new_text
                        album_msgs[caption_idx]._text = new_text
                        album_msgs[caption_idx].entities = None

                    target_ids = await RestrictedSyncer._copy_album(
                        takeout, album_msgs, target_chat_id, target_topic_id
                    )
                    if not target_ids:
                        await event.reply("❌ Takeout album send failed")
                    else:
                        logger.info("✅ Takeout album sent successfully: %s", target_ids)
                    return

                if kind in ("media", "text"):
                    if append_source_link and source_url:
                        base = msg.text or ""
                        link_tag = f"[Source Link]({source_url})"
                        max_len = 1024 if is_file_media(msg) else 4096
                        new_text = f"{base}\n\n{link_tag}" if base else link_tag
                        if len(new_text) > max_len:
                            overflow = len(new_text) - max_len
                            cut_len = max(0, len(base) - overflow - 3)
                            base = base[:cut_len] + "..."
                            new_text = f"{base}\n\n{link_tag}"
                        msg.message = new_text
                        msg._text = new_text
                        msg.entities = None

                    target_id = await RestrictedSyncer._copy_single(
                        takeout, msg, target_chat_id, target_topic_id
                    )
                    if not target_id:
                        await event.reply("❌ Takeout message send failed")
                    else:
                        logger.info("✅ Takeout message sent successfully: %s", target_id)
                    return

                await event.reply("❌ Message content is empty")

        except errors.TakeoutInitDelayError as e:
            logger.warning("Takeout init delay: wait %s seconds", e.seconds)
            await event.reply(f"⚠️ Telegram Takeout initialization delay: wait {e.seconds}s, or confirm the export request in an official Telegram client.")
        except errors.ChatForwardsRestrictedError:
            logger.warning("Takeout still reports forwarding restricted")
            await event.reply("❌ Takeout forward failed: source is restricted or target chat cannot receive it")
        except errors.UserPrivacyRestrictedError:
            logger.warning("User privacy settings restrict private messages")
            await event.reply("❌ Send failed: target user's privacy settings do not allow messages from the UserBot")
        except errors.FloodWaitError as e:
            logger.warning("Takeout hit FloodWait: %ss", e.seconds)
            await event.reply(f"⏳ Hit Telegram rate limit; please retry after {e.seconds} seconds")
        except Exception as e:
            logger.error("Takeout execution error: %s", e, exc_info=True)
            await event.reply(f"❌ Takeout failed: {e}")

    @bot.on(events.NewMessage(pattern=r"/monitor(?:@\w+)?\s+"))
    async def on_monitor(event):
        logger.info("Received /monitor command from user=%s chat=%s", event.sender_id, event.chat_id)
        if not await _require_admin(event):
            return

        result = await _parse_source(event)
        if not result:
            return
        parsed = result.parsed
        source_id = result.source_id
        mode = result.mode

        args = extract_command_args(event.raw_text)
        target_token = args[1] if len(args) >= 2 else None
        target_res = await _resolve_target(event, target_token)
        if not target_res:
            return
        target_chat_id, target_topic_id = target_res
        ok, reason, active_ub = await _ensure_userbot_joined_source_for_monitor(
            source_id, parsed.topic_id
        )
        if not ok:
            await event.reply(reason)
            return

        logger.info("Creating monitor task: source=%s topic=%s -> target=%s target_topic=%s mode=%s (UserBot: %s)",
                     source_id, parsed.topic_id, target_chat_id, target_topic_id, mode,
                     getattr(active_ub, '_phone', 'default'))
        task_id = await models.create_task(
            db, "monitor", source_id, target_chat_id, mode,
            source_topic_id=parsed.topic_id,
            target_topic_id=target_topic_id)

        await monitor_manager.start_monitor(
            task_id, source_id, target_chat_id, mode,
            source_topic_id=parsed.topic_id,
            target_topic_id=target_topic_id,
            userbot=active_ub)

        source_desc = await _format_chat_topic_display(source_id, parsed.topic_id)
        target_desc = await _format_chat_topic_display(
            target_chat_id, target_topic_id, prefer_bot=True
        )
        logger.info("Monitor task #%s started", task_id)
        await event.reply(
            f"👁 Monitor task #{task_id} started\n"
            f"📌 Source: {source_desc}\n"
            f"🎯 Target: {target_desc}\n"
            "✅ Verified UserBot access to source\n"
            f"📋 Mode: {mode}")

    @bot.on(events.NewMessage(pattern=r"/list(?:@\w+)?$"))
    async def on_list(event):
        if not await _require_admin(event):
            return

        tasks = await models.get_all_active_tasks(db)
        if not tasks:
            await event.reply("📭 No active tasks")
            return

        buttons = await _build_task_buttons(tasks)
        await event.reply("📋 Task List (click to manage):", buttons=buttons)

    async def _show_task_detail(event, task_id: int):
        """Render task detail inline keyboard (shared logic)."""
        t = await models.get_task(db, task_id)
        if not t:
            await event.answer("Task not found", alert=True)
            return

        emoji = "🔄" if t["type"] in ("sync", "sync_restricted") else "👁"
        status = STATUS_EMOJI.get(t["status"], "❓")

        # Resolve full source/target info (channel/group + topic).
        src_desc = await _format_chat_topic_display(
            t["source_chat_id"], t["source_topic_id"]
        )
        tgt_desc = await _format_chat_topic_display(
            t["target_chat_id"], t["target_topic_id"], prefer_bot=True
        )

        source_link = build_source_link(t["source_chat_id"],
                                         t["source_topic_id"])

        text = (
            f"{emoji} Task #{t['id']}\n"
            f"Type: {t['type']} | Mode: {t['mode']}\n"
            f"Status: {status} {t['status']}\n"
            f"Source: {src_desc}\n"
            f"Target: {tgt_desc}")

        buttons = []
        if source_link:
            buttons.append([Button.url("🔗 Open Source", source_link)])

        action_row = []
        if t["status"] == "running":
            action_row.append(Button.inline("⏸ Pause", data=f"pause:{task_id}"))
        elif t["status"] in ("paused", "failed"):
            action_row.append(Button.inline("▶️ Resume", data=f"resume:{task_id}"))
        action_row.append(Button.inline("🗑 Delete", data=f"delete:{task_id}"))
        buttons.append(action_row)

        buttons.append([Button.inline("« Back to List", data="back_list")])
        await event.edit(text, buttons=buttons)

    @bot.on(events.CallbackQuery(pattern=rb"task:(\d+)"))
    async def on_task_detail(event):
        if not await _require_admin(event, alert=True):
            return
        task_id = int(event.pattern_match.group(1))
        await _show_task_detail(event, task_id)

    @bot.on(events.CallbackQuery(pattern=rb"pause:(\d+)"))
    async def on_pause(event):
        if not await _require_admin(event, alert=True):
            return

        task_id = int(event.pattern_match.group(1))
        t = await _get_task_or_alert(event, task_id)
        if not t:
            return

        if t["status"] == "running":
            await _stop_running_task(t)
        await models.update_task_status(db, task_id, "paused")
        logger.info("Task #%s paused", task_id)
        await event.answer(f"⏸ Task #{task_id} paused")
        await _show_task_detail(event, task_id)

    @bot.on(events.CallbackQuery(pattern=rb"resume:(\d+)"))
    async def on_resume(event):
        if not await _require_admin(event, alert=True):
            return

        task_id = int(event.pattern_match.group(1))
        t = await _get_task_or_alert(event, task_id)
        if not t:
            return

        if t["type"] == "monitor":
            ok, reason = await _ensure_userbot_joined_source_for_monitor(
                t["source_chat_id"], t["source_topic_id"]
            )
            if not ok:
                alert_text = truncate(reason.replace("\n", " "), 80) if reason else "UserBot has not joined the source; cannot resume"
                await event.answer(alert_text, alert=True)
                await _show_task_detail(event, task_id)
                return

            await models.update_task_status(db, task_id, "running")
            await monitor_manager.start_monitor(
                task_id, t["source_chat_id"], t["target_chat_id"],
                t["mode"], t["source_topic_id"], t["target_topic_id"])

            logger.info("Monitor task #%s resumed", task_id)
            await event.answer(f"▶️ Monitor task #{task_id} resumed")
            await _show_task_detail(event, task_id)

        elif t["type"] == "sync_restricted":
            await models.update_task_status(db, task_id, "running")
            start_msg_id = event.message_id
            task = asyncio.create_task(restricted_syncer.start_sync(
                task_id, t["source_chat_id"], t["target_chat_id"],
                source_topic_id=t["source_topic_id"],
                target_topic_id=t["target_topic_id"],
                notify_chat_id=t["target_chat_id"],
                notify_topic_id=t["target_topic_id"],
            ))
            _sync_tasks[task_id] = task
            logger.info("Restricted sync task #%s resumed", task_id)
            await event.answer(f"▶️ Restricted sync task #{task_id} resumed")
            await _show_task_detail(event, task_id)

        elif t["type"] == "sync":
            await models.update_task_status(db, task_id, "running")
            task = asyncio.create_task(syncer.start_sync(
                task_id, t["source_chat_id"], t["target_chat_id"],
                t["mode"],
                source_topic_id=t["source_topic_id"],
                target_topic_id=t["target_topic_id"],
                notify_chat_id=t["target_chat_id"],
                notify_topic_id=t["target_topic_id"],
            ))
            _sync_tasks[task_id] = task
            logger.info("Sync task #%s resumed", task_id)
            await event.answer(f"▶️ Sync task #{task_id} resumed")
            await _show_task_detail(event, task_id)

        else:
            await event.answer("Unknown task type; cannot resume", alert=True)

    @bot.on(events.CallbackQuery(pattern=rb"delete:(\d+)"))
    async def on_delete(event):
        if not await _require_admin(event, alert=True):
            return

        task_id = int(event.pattern_match.group(1))
        t = await _get_task_or_alert(event, task_id)
        if not t:
            return

        if t["status"] == "running":
            await _stop_running_task(t)

        await models.update_task_status(db, task_id, "completed")
        logger.info("Task #%s deleted", task_id)
        await event.answer(f"🗑 Task #{task_id} deleted")
        await _refresh_list(event)

    @bot.on(events.CallbackQuery(pattern=rb"clear_all"))
    async def on_clear_all(event):
        if not await _require_admin(event, alert=True):
            return

        tasks = await models.get_all_active_tasks(db)
        for t in tasks:
            if t["status"] == "running":
                await _stop_running_task(t)
            await models.update_task_status(db, t["id"], "completed")

        logger.info("Cleared all tasks, total %d", len(tasks))
        await event.answer(f"🗑 Cleared {len(tasks)} task(s)")
        await event.edit("📭 All tasks cleared", buttons=None)

    @bot.on(events.CallbackQuery(pattern=rb"back_list"))
    async def on_back_list(event):
        if not await _require_admin(event, alert=True):
            return
        await _refresh_list(event)

    async def _refresh_list(event):
        """Refresh task list inline keyboard."""
        tasks = await models.get_all_active_tasks(db)
        if not tasks:
            await event.edit("📭 No active tasks", buttons=None)
            return
        buttons = await _build_task_buttons(tasks)
        await event.edit("📋 Task List (click to manage):", buttons=buttons)

    def _get_filter_cfg() -> dict:
        return config.setdefault("forward_filter", {})

    def _sync_caption_runtime(caption_mode: str, custom_caption: str) -> None:
        for fwd in (forwarder, syncer.forwarder, monitor_manager.forwarder):
            fwd.caption_mode = caption_mode
            fwd.custom_caption = custom_caption
            fwd.media.caption_mode = caption_mode
            fwd.media.custom_caption = custom_caption

    def _save_filter_to_config_yaml(filter_cfg: dict) -> None:
        try:
            with open("config.yaml", encoding="utf-8") as f:
                disk_cfg = yaml.safe_load(f) or {}
            disk_cfg["forward_filter"] = dict(filter_cfg)
            with open("config.yaml", "w", encoding="utf-8") as f:
                yaml.safe_dump(disk_cfg, f, allow_unicode=True, sort_keys=False)
        except Exception as e:
            logger.warning("Failed to persist forward_filter to config.yaml: %s", e)

    def _render_settings_message() -> tuple[str, list]:
        rl = _get_dynamic_rate_limit(config)
        ff = _get_filter_cfg()
        allowed = [str(x).strip().lower() for x in (ff.get("allowed_types") or []) if str(x).strip()]
        caption_mode = str(ff.get("caption_mode", "original")).strip().lower()
        custom_caption = str(ff.get("custom_caption", "") or "")

        type_labels = [
            ("video", "🎬 Video"),
            ("document", "📄 File"),
            ("photo", "🖼 Photo"),
            ("text", "💬 Text"),
        ]
        selected_text = ", ".join(allowed) if allowed else "All (no filter)"
        cap_preview = custom_caption if custom_caption else "(empty)"

        tr = config.get("transfer", {})
        skip_dups = bool(config.get("skip_duplicates", True))
        text = (
            "⚙️ Current Settings:\n\n"
            "📌 Forward Filter:\n"
            f"• Selected items: {selected_text}\n"
            f"• Caption mode: {caption_mode}\n"
            f"• Custom caption: {cap_preview}\n"
            f"• Skip duplicates: {'✅ On' if skip_dups else '❌ Off'}\n"
            "  (Use `/setcaption <text>` to change custom caption)\n\n"
            "⏱ Rate Limit & Transfer:\n"
            f"• batch_size: {rl.get('batch_size', 100)}\n"
            f"• forward_interval: {rl.get('forward_interval', [5, 8])}s\n"
            f"• batch_pause_every: {rl.get('batch_pause_every', 30)}\n"
            f"• batch_pause_time: {rl.get('batch_pause_time', [60, 120])}s\n"
            f"• flood_wait_buffer: {rl.get('flood_wait_buffer', [8, 13])}s\n"
            f"• max_flood_wait: {rl.get('max_flood_wait', 60)}s\n"
            f"• max_retries: {rl.get('max_retries', 5)}\n"
            f"• fast_download_connections: {tr.get('fast_download_connections', 8)}\n"
            f"• max_download_size_mb: {tr.get('max_download_size_mb', 2048)} MB"
        )

        type_row = []
        for key, label in type_labels:
            mark = "✅ " if key in allowed else ""
            type_row.append(Button.inline(f"{mark}{label}", data=f"cfg_type:{key}"))

        all_mark = "✅ " if not allowed else ""
        cap_row = []
        for cmode, clabel in [("original", "📝 Original"), ("none", "🚫 No Caption"), ("custom", "✏️ Custom")]:
            mark = "✅ " if caption_mode == cmode else ""
            cap_row.append(Button.inline(f"{mark}{clabel}", data=f"cfg_cap:{cmode}"))

        buttons = [
            type_row[:2],
            type_row[2:],
            [Button.inline(f"{all_mark}🌐 All Types", data="cfg_type:all")],
            cap_row,
        ]
        return text, buttons

    @bot.on(events.NewMessage(pattern=r"/settings(?:@\w+)?$"))
    async def on_settings(event):
        if not await _require_admin(event):
            return

        text, buttons = _render_settings_message()
        await event.reply(text, buttons=buttons)

    @bot.on(events.CallbackQuery(pattern=rb"cfg_type:(\w+)"))
    async def on_cfg_type(event):
        if not await _require_admin(event, alert=True):
            return
        choice = event.pattern_match.group(1).decode()
        ff = _get_filter_cfg()
        if choice == "all":
            ff["allowed_types"] = []
        else:
            current = [str(x).strip().lower() for x in (ff.get("allowed_types") or []) if str(x).strip()]
            if choice in current:
                current = [x for x in current if x != choice]
            else:
                current.append(choice)
            ff["allowed_types"] = current
        _save_filter_to_config_yaml(ff)
        text, buttons = _render_settings_message()
        try:
            await event.edit(text, buttons=buttons)
        except errors.MessageNotModifiedError:
            pass
        await event.answer("Updated selected items")

    @bot.on(events.CallbackQuery(pattern=rb"cfg_cap:(\w+)"))
    async def on_cfg_cap(event):
        if not await _require_admin(event, alert=True):
            return
        cmode = event.pattern_match.group(1).decode()
        ff = _get_filter_cfg()
        ff["caption_mode"] = cmode
        custom_caption = str(ff.get("custom_caption", "") or "")
        _sync_caption_runtime(cmode, custom_caption)
        _save_filter_to_config_yaml(ff)
        text, buttons = _render_settings_message()
        try:
            await event.edit(text, buttons=buttons)
        except errors.MessageNotModifiedError:
            pass
        await event.answer(f"Caption mode: {cmode}")

    @bot.on(events.NewMessage(pattern=r"/setcaption(?:@\w+)?(?:\s+([\s\S]+))?$"))
    async def on_set_caption(event):
        if not await _require_admin(event):
            return
        new_caption = (event.pattern_match.group(1) or "").strip()
        ff = _get_filter_cfg()
        ff["custom_caption"] = new_caption
        if new_caption:
            ff["caption_mode"] = "custom"
        cmode = str(ff.get("caption_mode", "original")).strip().lower()
        _sync_caption_runtime(cmode, new_caption)
        _save_filter_to_config_yaml(ff)
        await event.reply(
            f"✅ Custom caption updated.\n"
            f"• Caption mode: `{cmode}`\n"
            f"• Custom caption: `{new_caption or '(empty)'}`"
        )

    @bot.on(events.NewMessage(func=lambda e: e.is_private))
    async def on_private_link(event):
        """Resolve link sent in private chat and return the content."""
        if event.raw_text.startswith("/"):
            return
        if not allow_public and not is_admin(event.sender_id):
            return

        parsed_source = await _parse_private_link_and_source(event)
        if not parsed_source:
            return
        parsed, source_id = parsed_source

        fetch_target = await _resolve_private_fetch_target(parsed, source_id)
        if not fetch_target:
            await event.reply("❌ Unable to get the channel's discussion group; comment message cannot be resolved")
            return

        # Probe multiple UserBots in order and authenticate
        active_ub = userbot
        if userbot_manager:
            active_ub, err_msg = await userbot_manager.resolve_accessible_userbot(
                fetch_target.chat_id, fetch_target.msg_id
            )
            if not active_ub:
                await event.reply(f"❌ {err_msg or 'None of the configured UserBots have joined this private channel/group'}")
                return

        source_desc = await _describe_source_for_display(source_id, parsed, client=active_ub)
        comment_info = f" comment={parsed.comment_id}" if parsed.comment_id else ""
        single_info = " [single]" if parsed.single else ""
        phone = getattr(active_ub, "_phone", "default")
        logger.info("Private resolve: user=%s source=%s msg=%s%s%s (UserBot: %s)",
                    event.sender_id, source_desc, parsed.msg_id,
                    comment_info, single_info, phone)

        # Pre-warm Bot entity cache so Strategy 1 hits when possible
        await _pre_warm_bot_cache(parsed, source_id, fetch_target.chat_id)

        source_url = _build_source_url(event.raw_text, parsed, source_id)
        msg = await _fetch_private_target_message(event, fetch_target, client=active_ub)
        if not msg:
            return
        await _forward_private_message(event, fetch_target.chat_id, msg, parsed, client=active_ub, source_url=source_url)

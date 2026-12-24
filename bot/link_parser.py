"""Telegram link parser: extract chat_id, msg_id, topic_id, etc. from various link formats."""
import logging
import re
from dataclasses import dataclass

from telethon import TelegramClient
from telethon.tl.types import Channel
from telethon.tl.functions.channels import GetFullChannelRequest

logger = logging.getLogger("tg_forward_bot.link_parser")


@dataclass
class ParsedLink:
    chat_id: int | str | None = None  # Numeric ID or username
    msg_id: int | None = None
    topic_id: int | None = None
    comment_id: int | None = None
    is_private: bool = False
    single: bool = False  # ?single flag: fetch only a single item from an album

    @property
    def has_topic(self) -> bool:
        return self.topic_id is not None


# Public channel/group: https://t.me/channel or https://t.me/channel/123
_PUBLIC_TOPIC_MSG_RE = re.compile(
    r"https?://t\.me/([a-zA-Z_]\w{3,})/(\d+)/(\d+)")
_PUBLIC_MSG_RE = re.compile(
    r"https?://t\.me/([a-zA-Z_]\w{3,})/(\d+)")
_PUBLIC_CHAT_RE = re.compile(
    r"https?://t\.me/([a-zA-Z_]\w{3,})/?$")

# Private channel: https://t.me/c/123456 or /c/123456/789 or /c/123456/3/962
_PRIVATE_RE = re.compile(
    r"https?://t\.me/c/(\d+)(?:/(\d+))?(?:/(\d+))?")


def parse_link(url: str) -> ParsedLink | None:
    """Parse a Telegram message link."""
    # Detect ?single flag
    is_single = "single" in url
    # Clean query params while preserving comment
    comment_id = None
    comment_match = re.search(r"[?&]comment=(\d+)", url)
    if comment_match:
        comment_id = int(comment_match.group(1))
    # Strip all query params and fragments, keep path only
    url = url.split("?")[0].split("#")[0]

    # Private channel link: /c/chat_id, /c/chat_id/msg_id, /c/chat_id/topic_id/msg_id
    m = _PRIVATE_RE.match(url)
    if m:
        chat_id = int(m.group(1))
        second = int(m.group(2)) if m.group(2) else None
        third = int(m.group(3)) if m.group(3) else None

        if second is not None and third is not None:
            # /c/chat_id/topic_id/msg_id
            return ParsedLink(
                chat_id=-1000000000000 - chat_id,
                topic_id=second, msg_id=third,
                comment_id=comment_id, is_private=True,
                single=is_single)
        elif second is not None:
            # /c/chat_id/msg_id (or topic-only case determined by caller)
            return ParsedLink(
                chat_id=-1000000000000 - chat_id,
                msg_id=second, comment_id=comment_id,
                is_private=True, single=is_single)
        else:
            # /c/chat_id (plain channel link)
            return ParsedLink(
                chat_id=-1000000000000 - chat_id,
                is_private=True, single=is_single)

    # Public channel/forum with topic & message ID: /channel/topic_id/msg_id
    m = _PUBLIC_TOPIC_MSG_RE.match(url)
    if m:
        return ParsedLink(
            chat_id=m.group(1),
            topic_id=int(m.group(2)),
            msg_id=int(m.group(3)),
            comment_id=comment_id,
            is_private=False, single=is_single)

    # Public channel with message ID: /channel/123
    m = _PUBLIC_MSG_RE.match(url)
    if m:
        return ParsedLink(
            chat_id=m.group(1),
            msg_id=int(m.group(2)),
            comment_id=comment_id,
            is_private=False, single=is_single)

    # Public channel plain link: /channel
    m = _PUBLIC_CHAT_RE.match(url)
    if m:
        return ParsedLink(
            chat_id=m.group(1),
            is_private=False, single=is_single)

    return None


async def resolve_chat_id(client: TelegramClient, parsed: ParsedLink) -> int | None:
    """Resolve a username to a full chat_id with -100 prefix."""
    if isinstance(parsed.chat_id, int):
        return parsed.chat_id
    try:
        entity = await client.get_entity(parsed.chat_id)
        # Channels and supergroups require -100 prefix
        if isinstance(entity, Channel):
            full_id = -1000000000000 - entity.id
            logger.info("Resolved %s -> channel ID %s", parsed.chat_id, full_id)
            return full_id
        logger.info("Resolved %s -> ID %s", parsed.chat_id, entity.id)
        return entity.id
    except Exception as e:
        logger.warning("Failed to resolve %s: %s", parsed.chat_id, e)
        return None


async def resolve_linked_chat(client: TelegramClient,
                              chat_id: int) -> int | None:
    """Get the linked discussion group ID for a channel (where comments live)."""
    try:
        entity = await client.get_entity(chat_id)
        if not isinstance(entity, Channel) or not entity.broadcast:
            return None
        full = await client(GetFullChannelRequest(entity))
        linked = full.full_chat.linked_chat_id
        if linked:
            full_id = -1000000000000 - linked
            logger.info("Linked discussion group for channel %s: %s", chat_id, full_id)
            return full_id
    except Exception as e:
        logger.warning("Failed to get linked discussion group for channel %s: %s", chat_id, e)
    return None

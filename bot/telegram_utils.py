"""Telegram entity resolution helpers.

Utilities for resolving chat names, topic names, building source links,
and other display-related helpers extracted from handlers.py.
"""

from __future__ import annotations

import logging

from telethon import TelegramClient
from telethon.tl.types import Channel
try:
    from telethon.tl.functions.channels import GetForumTopicsByIDRequest
except ImportError:
    from telethon.tl.functions.messages import GetForumTopicsByIDRequest
try:
    from telethon.tl.functions.channels import GetForumTopicsRequest
except ImportError:
    from telethon.tl.functions.messages import GetForumTopicsRequest

from bot.link_parser import ParsedLink

logger = logging.getLogger("tg_forward_bot.telegram_utils")


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def truncate(text: str, max_len: int) -> str:
    """Truncate *text* to *max_len* characters, replacing excess with an ellipsis."""
    if len(text) <= max_len:
        return text
    return text[: max(max_len - 1, 0)] + "\u2026"


# ---------------------------------------------------------------------------
# Entity resolution
# ---------------------------------------------------------------------------

async def resolve_chat_name(client: TelegramClient, chat_id: int) -> str:
    """Resolve chat_id to a human-readable name, e.g. '@username' or 'Group Title'."""
    try:
        entity = await client.get_entity(chat_id)
        if hasattr(entity, "username") and entity.username:
            return f"@{entity.username}"
        if hasattr(entity, "title") and entity.title:
            return entity.title
        if hasattr(entity, "first_name"):
            return entity.first_name
    except Exception:
        pass
    return str(chat_id)


async def resolve_topic_name(
    client: TelegramClient, chat_id: int, topic_id: int
) -> str:
    """Resolve topic_id to the forum topic title."""
    try:
        result = await client(
            GetForumTopicsByIDRequest(channel=chat_id, topics=[topic_id])
        )
        if result.topics:
            return result.topics[0].title
    except Exception:
        pass
    # GetForumTopicsByIDRequest may fail for the General topic (id=1);
    # fall back to searching GetForumTopicsRequest.
    if topic_id == 1:
        try:
            result = await client(GetForumTopicsRequest(
                channel=chat_id, offset_date=0, offset_id=0,
                offset_topic=0, limit=100,
            ))
            for t in result.topics:
                if getattr(t, "id", None) == 1:
                    return t.title
        except Exception:
            pass
    return f"#{topic_id}"


async def describe_source(
    client: TelegramClient, chat_id: int, parsed: ParsedLink
) -> str:
    """Get a description of the source, e.g. 'Channel | Public @xxx' / 'Private Group'."""
    try:
        entity = await client.get_entity(chat_id)
        parts: list[str] = []
        if isinstance(entity, Channel):
            if entity.broadcast:
                parts.append("Channel")
            else:
                parts.append("Group")
            if entity.username:
                parts.append(f"Public @{entity.username}")
            else:
                parts.append(f"Private {entity.title}")
        else:
            title = getattr(entity, "title", "")
            parts.append(f"Group {title}" if title else "Group")
        if parsed.topic_id:
            topic_name = await resolve_topic_name(
                client, chat_id, parsed.topic_id
            )
            parts.append(f"Topic \"{topic_name}\"")
        return " | ".join(parts)
    except Exception:
        kind = "Private" if parsed.is_private else "Public"
        return f"{kind} (ID: {chat_id})"


def get_target_topic_id(event) -> int | None:
    """Extract the current topic ID from a message event."""
    reply_to = getattr(event.message, "reply_to", None)
    if not reply_to:
        return None
    top_id = getattr(reply_to, "reply_to_top_id", None)
    if top_id:
        return top_id
    if getattr(reply_to, "forum_topic", False):
        return getattr(reply_to, "reply_to_msg_id", None)
    return None


def build_source_link(
    chat_id: int, topic_id: int | None = None
) -> str | None:
    """Build a source link from chat_id."""
    raw = str(chat_id)
    if raw.startswith("-100"):
        raw = raw[4:]
    elif raw.startswith("-"):
        raw = raw[1:]
    if topic_id:
        return f"https://t.me/c/{raw}/{topic_id}"
    return f"https://t.me/c/{raw}"

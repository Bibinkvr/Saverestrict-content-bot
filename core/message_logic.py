"""Message classification and grouping logic (shared by private resolve / sync / monitor)."""
from __future__ import annotations

from telethon import TelegramClient
from telethon.tl.types import (
    DocumentAttributeVideo,
    Message,
    MessageMediaDocument,
    MessageMediaPhoto,
)


def is_file_media(msg: Message | None) -> bool:
    """Only photos/documents are treated as media sendable via send_file."""
    if not msg:
        return False
    return isinstance(msg.media, (MessageMediaPhoto, MessageMediaDocument))


def classify_media_type(msg: Message | None) -> str:
    """Classify message media type: video | document | photo | text | empty."""
    if not msg:
        return "empty"
    if isinstance(msg.media, MessageMediaPhoto):
        return "photo"
    if isinstance(msg.media, MessageMediaDocument):
        doc = getattr(msg.media, "document", None)
        if doc:
            attrs = getattr(doc, "attributes", []) or []
            if any(isinstance(a, DocumentAttributeVideo) for a in attrs):
                return "video"
            mime_type = getattr(doc, "mime_type", "") or ""
            if mime_type.startswith("video/"):
                return "video"
        return "document"
    if getattr(msg, "text", None):
        return "text"
    return "empty"


def is_allowed_media_type(
    msg: Message | None, allowed_types: list[str] | set[str] | tuple[str, ...] | None
) -> bool:
    """Return True if msg matches allowed_types (empty/None allows all)."""
    if not allowed_types:
        return True
    normalized = set()
    for item in allowed_types:
        val = str(item).strip().lower()
        if not val:
            continue
        if val == "file":
            val = "document"
        normalized.add(val)
    if not normalized:
        return True
    return classify_media_type(msg) in normalized


def resolve_caption(
    original_text: str | None,
    caption_mode: str = "original",
    custom_caption: str = "",
) -> str:
    """Resolve output caption according to caption_mode ('original' | 'none' | 'custom')."""
    mode = (caption_mode or "original").strip().lower()
    if mode == "none":
        return ""
    if mode == "custom":
        return custom_caption or ""
    return original_text or ""


def is_album_candidate(msg: Message | None, single: bool = False) -> bool:
    """Whether the message should be handled as an album."""
    if not msg or single:
        return False
    return bool(getattr(msg, "grouped_id", None)) and is_file_media(msg)


def classify_message_kind(msg: Message | None, single: bool = False) -> str:
    """
    Unified message kind classification.
    Returns: album | media | text | empty
    """
    if not msg:
        return "empty"
    if is_album_candidate(msg, single=single):
        return "album"
    if is_file_media(msg):
        return "media"
    if msg.text:
        return "text"
    return "empty"


def normalize_messages(msgs) -> list[Message]:
    """Normalize Telethon single/list return values into a list, filtering None."""
    if not msgs:
        return []
    if isinstance(msgs, list):
        return [m for m in msgs if m]
    return [msgs] if msgs else []


def build_forward_units(messages: list[Message]) -> list[tuple[str, list[int]]]:
    """
    Split a message sequence into unified forwarding units:
    - ("single", [msg_id])
    - ("album",  [msg_id1, msg_id2, ...])
    """
    units: list[tuple[str, list[int]]] = []
    idx = 0
    while idx < len(messages):
        msg = messages[idx]
        if not is_album_candidate(msg):
            units.append(("single", [msg.id]))
            idx += 1
            continue

        gid = msg.grouped_id
        album_ids = [msg.id]
        j = idx + 1
        while j < len(messages):
            nxt = messages[j]
            if getattr(nxt, "grouped_id", None) != gid or not is_file_media(nxt):
                break
            album_ids.append(nxt.id)
            j += 1
        units.append(("album", album_ids))
        idx = j
    return units


async def collect_album_messages(client: TelegramClient, chat_id: int,
                                 anchor_msg: Message, window: int = 10) -> list[Message]:
    """Collect album messages sharing the same grouped_id around anchor_msg."""
    if not is_album_candidate(anchor_msg):
        return [anchor_msg] if anchor_msg else []

    search_ids = list(range(anchor_msg.id - window, anchor_msg.id + window + 1))
    nearby = await client.get_messages(chat_id, ids=search_ids)
    nearby_msgs = normalize_messages(nearby)
    album_msgs = [
        m for m in nearby_msgs
        if getattr(m, "grouped_id", None) == anchor_msg.grouped_id and is_file_media(m)
    ]
    return sorted(album_msgs, key=lambda m: m.id)


def has_platform_all_reason(reasons) -> bool:
    """Check whether restriction_reason contains an entry with platform='all'.

    Supports both Telethon objects and dicts.
    Shared by Forwarder.detect_restriction / RestrictedSyncer, etc.
    """
    for reason in reasons or []:
        platform = None
        if isinstance(reason, dict):
            platform = reason.get("platform")
        else:
            platform = getattr(reason, "platform", None)
        if isinstance(platform, str) and platform.lower() == "all":
            return True
    return False


def is_chat_globally_restricted(entity) -> bool:
    """Check whether a chat entity is globally restricted (restricted and reason.platform=all)."""
    if not entity or not getattr(entity, "restricted", False):
        return False
    reasons = getattr(entity, "restriction_reason", None) or []
    return has_platform_all_reason(reasons)


def detect_hard_restriction(
        chat_globally_restricted: bool,
        msg: Message | None = None,
) -> tuple[bool, str]:
    """Unified hard-restriction check: chat-level first, then message-level."""
    if chat_globally_restricted:
        return True, "chat.restricted+reason.platform_all"
    if is_restricted_message(msg):
        return True, "message.reason.platform_all"
    return False, ""


def is_restricted_message(msg: Message | None) -> bool:
    """Check whether a single message is globally restricted (restriction_reason.platform=all)."""
    if not msg:
        return False
    reasons = getattr(msg, "restriction_reason", None) or []
    return has_platform_all_reason(reasons)

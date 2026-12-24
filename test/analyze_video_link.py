#!/usr/bin/env python3
"""Telegram video/album link diagnostic and compatibility test tool.

Usage:
    python test/analyze_video_link.py "https://t.me/xxxx/26189"
    python test/analyze_video_link.py "https://t.me/xxxx/16658" --test-fwd
"""

import argparse
import asyncio
import os
import shutil
import sys
from pathlib import Path
import yaml

# Add project root to import path
project_root = Path(__file__).resolve().parents[2]
if not (project_root / "config.yaml").exists():
    project_root = Path.cwd()
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from telethon import TelegramClient
from telethon.tl.types import (
    MessageMediaDocument,
    DocumentAttributeVideo,
    DocumentAttributeFilename,
)
from bot.link_parser import parse_link

sys.stdout.reconfigure(encoding="utf-8")


def load_config():
    cfg_path = project_root / "config.yaml"
    if not cfg_path.exists():
        raise FileNotFoundError(f"Config file not found: {cfg_path}")
    with open(cfg_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


async def check_mp4_faststart(client: TelegramClient, doc) -> tuple[bool, str]:
    """Probe whether an MP4 file has FastStart (moov atom at head vs tail)."""
    if not doc or getattr(doc, "size", 0) == 0:
        return False, "Not a file or file is empty"

    # 1. Read first 128KB
    first_chunk = b""
    async for chunk in client.iter_download(doc, offset=0, request_size=131072):
        first_chunk += chunk
        if len(first_chunk) >= 131072:
            break

    if b"moov" in first_chunk:
        return True, "✅ FastStart OK (moov within first 128KB; supports streaming)"

    # 2. If not at head, read last 2MB
    offset = max(0, doc.size - 2 * 1024 * 1024)
    last_chunk = b""
    async for chunk in client.iter_download(doc, offset=offset, request_size=1048576):
        last_chunk += chunk
        if len(last_chunk) >= 2 * 1024 * 1024:
            break

    if b"moov" in last_chunk:
        pos = last_chunk.find(b"moov")
        dist = len(last_chunk) - pos
        return False, f"❌ No FastStart! moov is at the end of file ({dist/1024:.1f} KB from EOF). Without alt streams, clients must download the full {doc.size/1024/1024:.1f}MB to play!"

    return False, "⚠️ moov atom not found in first/last 2MB; may be non-standard MP4 or another container."


async def analyze_link(link: str, test_fwd: bool = False):
    parsed = parse_link(link)
    if not parsed or not parsed.msg_id:
        print(f"❌ Unable to parse link: {link}")
        return

    cfg = load_config()
    # Create temporary session to avoid locking the running main.py session
    temp_session_dir = project_root / "test" / "test" / "dumps"
    temp_session_dir.mkdir(parents=True, exist_ok=True)
    temp_session = temp_session_dir / "temp_analyzer"

    src_session = project_root / "sessions" / "userbot.session"
    if src_session.exists():
        shutil.copy(src_session, f"{temp_session}.session")

    client = TelegramClient(str(temp_session), cfg["api_id"], cfg["api_hash"])
    await client.connect()

    try:
        # 1. Fetch source channel entity
        channel_ref = parsed.chat_id
        try:
            entity = await client.get_entity(channel_ref)
        except Exception as e:
            print(f"❌ Unable to fetch channel entity [{channel_ref}]: {e}")
            return

        noforwards = getattr(entity, "noforwards", False)
        print("=" * 60)
        print("[1. Channel Info]")
        print(f"  Title: {getattr(entity, 'title', 'N/A')}")
        print(f"  Channel ID: {entity.id}")
        print(f"  Restricted (noforwards): {'🔴 Restricted (save/forward disabled)' if noforwards else '🟢 Unrestricted (native forward allowed)'}")
        print("=" * 60)

        # 2. Fetch message
        msg_id = parsed.msg_id
        msg = await client.get_messages(entity, ids=msg_id)
        if not msg:
            print(f"❌ Message ID not found: {msg_id}")
            return

        # Check if album
        album_msgs = [msg]
        if msg.grouped_id:
            surrounding = await client.get_messages(entity, ids=list(range(max(1, msg_id - 10), msg_id + 11)))
            album_msgs = [m for m in surrounding if m and m.grouped_id == msg.grouped_id]
            album_msgs.sort(key=lambda x: x.id)

        print("\n[2. Message Structure]")
        if len(album_msgs) > 1:
            print("  Type: Media Album (Media Group)")
            print(f"  Count: {len(album_msgs)} items")
            print(f"  Message IDs: {[m.id for m in album_msgs]}")
        else:
            print(f"  Type: Single message (ID: {msg_id})")

        # 3. Analyze each media item
        print("\n[3. Media & Alt-Stream Diagnostics]")
        for i, m in enumerate(album_msgs):
            prefix = f"  [Media #{i+1} - Msg {m.id}]"
            doc = getattr(m.media, "document", None)
            if not doc:
                if getattr(m.media, "photo", None):
                    print(f"{prefix} Photo")
                else:
                    print(f"{prefix} No file media or plain text")
                continue

            # Extract attributes
            size_mb = doc.size / 1024 / 1024
            video_attr = None
            filename_attr = None
            for a in doc.attributes:
                if isinstance(a, DocumentAttributeVideo):
                    video_attr = a
                elif isinstance(a, DocumentAttributeFilename):
                    filename_attr = a

            alt_docs = getattr(m.media, "alt_documents", None) or []
            print(f"{prefix}")
            print(f"    ├─ File size: {size_mb:.2f} MB ({doc.size} bytes)")
            print(f"    ├─ MIME type: {doc.mime_type}")
            if video_attr:
                print(f"    ├─ Video attrs: {video_attr.w}x{video_attr.h}, duration={video_attr.duration:.1f}s, supports_streaming={video_attr.supports_streaming}")
            if filename_attr:
                print(f"    ├─ ⚠️ Filename attr: '{filename_attr.file_name}' (desktop clients may treat as file attachment)")
            else:
                print("    ├─ Native video: no filename attribute (pure video stream)")

            # alt_documents streams
            print(f"    ├─ Alt streams (alt_documents): {len(alt_docs)} total")
            if alt_docs:
                for idx, alt in enumerate(alt_docs):
                    codec = "unknown"
                    res = ""
                    for a in alt.attributes:
                        if hasattr(a, "video_codec"):
                            codec = a.video_codec
                        if hasattr(a, "h"):
                            res = f"{a.w}x{a.h} "
                    print(f"    │    ├─ [{idx}] {res}{alt.mime_type} ({alt.size/1024/1024:.2f}MB, codec={codec})")

            # MP4 FastStart probe
            if doc.mime_type == "video/mp4":
                print("    └─ Probing MP4 FastStart structure...")
                is_fast, msg_fast = await check_mp4_faststart(client, doc)
                print(f"         {msg_fast}")

        # 4. Recommended strategy & compatibility prediction
        print("\n" + "=" * 60)
        print("[4. Strategy & Compatibility Prediction]")
        if not noforwards:
            print("  🟢 Best option: native author-less forward `forward_messages(..., drop_author=True)`")
            print("     - Preserves 100% of quality streams (Original / 720p / 480p, etc.)")
            print("     - Instant HLS playback even if the original file lacks FastStart")
            print("     - No forward header shown, matching Copy appearance")
            if len(album_msgs) > 1:
                print("     - Preserves album grouping without splitting")
        else:
            print("  🔴 Channel is restricted (`noforwards: True`); native forward unavailable.")
            print("  ⚠️ Using `send_file(msg.media)` (Copy mode):")
            print("     - Telegram clears `alt_documents` (all alt streams lost)")
            print("     - Clients fall back to requesting the original file")
            print("     - Large files without FastStart may buffer instead of streaming")

        # 5. Optional live test
        if test_fwd:
            print("\n[5. Live Forward Test (--test-fwd)]")
            if noforwards:
                print("  ❌ Channel is restricted; cannot test native forward.")
            else:
                test_ids = [m.id for m in album_msgs]
                print("  Testing forward_messages(drop_author=True) to Saved Messages ('me')...")
                try:
                    fwd_res = await client.forward_messages("me", test_ids, entity, drop_author=True)
                    if not isinstance(fwd_res, list):
                        fwd_res = [fwd_res]
                    print(f"  ✅ Forward succeeded! Returned {len(fwd_res)} message(s):")
                    for r in fwd_res:
                        r_alt = len(getattr(r.media, "alt_documents", None) or [])
                        print(f"     - Msg {r.id}: grouped_id={r.grouped_id}, fwd_from={r.fwd_from}, alt_documents={r_alt}")
                    # Auto cleanup
                    await client.delete_messages("me", [r.id for r in fwd_res])
                    print("  🧹 Cleaned up test messages.")
                except Exception as e:
                    print(f"  ❌ Forward test failed: {e}")

        print("=" * 60)

    finally:
        await client.disconnect()
        # Clean up temporary session files
        for f in temp_session_dir.glob("temp_analyzer.*"):
            try:
                f.unlink()
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(description="Telegram video/album link diagnostic and compatibility tool")
    parser.add_argument("link", help="Telegram message link (e.g. https://t.me/channel/26189)")
    parser.add_argument("--test-fwd", action="store_true", help="Run non-destructive drop_author forward test to Saved Messages (auto-deleted)")
    args = parser.parse_args()

    asyncio.run(analyze_link(args.link, test_fwd=args.test_fwd))


if __name__ == "__main__":
    main()

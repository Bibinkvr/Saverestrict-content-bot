import asyncio
import os
import yaml
from pathlib import Path

from telethon import TelegramClient

project_root = Path(__file__).resolve().parent.parent

def load_config(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}

async def _main():
    config_path = project_root / "config.yaml"
    if not config_path.exists():
        print("config.yaml not found")
        return

    cfg = load_config(config_path)
    api_id = cfg.get("api_id")
    api_hash = cfg.get("api_hash")
    phone = cfg.get("phone")

    if not api_id or not api_hash or not phone:
        print("Missing api_id, api_hash, or phone in config.yaml")
        return

    session_path = project_root / "sessions" / "userbot"
    out_dir = project_root / "test" / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Using UserBot session: {session_path}.session")
    
    chat_id = 3195694920
    target_ids = [118, 119, 120, 121, 122]

    async with TelegramClient(str(session_path), api_id, api_hash) as client:
        # Ensure logged in
        if not await client.is_user_authorized():
            await client.start(phone=phone)

        print("Starting Takeout session...")
        async with client.takeout() as takeout:
            print(f"Fetching chat_id={chat_id}, ids={target_ids}")
            # Note: channel_id may need -100 prefix for Telethon
            # or PeerChannel resolution
            real_chat_id = chat_id if str(chat_id).startswith("-100") else int(f"-100{chat_id}")
            
            try:
                messages = await takeout.get_messages(real_chat_id, ids=target_ids)
            except Exception as e:
                print(f"Failed to fetch messages: {e}")
                return
            
            # 1. Filter out None messages
            valid_msgs = [m for m in messages if m]
            
            # 2. Group by grouped_id preserving order
            batches = []
            grouped_dict = {}
            for msg in valid_msgs:
                if getattr(msg, 'grouped_id', None):
                    gid = msg.grouped_id
                    if gid not in grouped_dict:
                        grouped_dict[gid] = []
                        batches.append(grouped_dict[gid])
                    grouped_dict[gid].append(msg)
                else:
                    batches.append([msg])
            
            # 3. Forward each batch
            for batch in batches:
                is_album = len(batch) > 1
                desc = f"Album ({len(batch)} items)" if is_album else "Single message"
                first_id = batch[0].id
                
                print(f"\n=== Processing: {desc} | Start ID: {first_id} ===")
                
                # Check restriction warnings
                if getattr(batch[0], 'restriction_reason', None):
                    print(f"⚠️ Restriction detected on first item: {batch[0].restriction_reason[0].reason}")

                # Filter messages that have media
                media_msgs = [m for m in batch if getattr(m, 'media', None)]
                if not media_msgs:
                    print("❌ No usable media objects in this group (Media is Null).")
                    continue
                
                # --- Core send logic (mirrors forwarder.py _copy_album) ---
                if len(media_msgs) == 1:
                    m = media_msgs[0]
                    print(f"✅ Sending single media, type: {type(m.media).__name__}")
                    print(f"--> Text preview: {repr(m.text)[:30]}...")
                    try:
                        await takeout.send_file(
                            "me",
                            m.media,
                            caption=m.text or "",
                            formatting_entities=m.entities
                        )
                        print("🎉 Sent single item with formatting (Copy)!")
                    except Exception as e:
                        print(f"❌ Single Copy failed: {e}")
                        print("Consider falling back to local download + upload...")
                else:
                    # Album handling: pass media list to send as grouped album
                    files = [m.media for m in media_msgs]
                    captions = [m.text or "" for m in media_msgs]
                    print("✅ Sending grouped album...")
                    try:
                        # Telethon album send_file accepts a list of captions (without per-item formatting_entities)
                        await takeout.send_file(
                            "me",
                            files,
                            caption=captions
                        )
                        print("🎉 Sent native album successfully!")
                    except Exception as e:
                        print(f"❌ Album Copy failed: {e}")

if __name__ == "__main__":
    asyncio.run(_main())

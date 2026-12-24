"""Interactive UserBot login and session initialization helper script.

Used in an interactive terminal to perform one-time login, verification code input,
and dialog cache warmup for a new UserBot phone number, generating
sessions/userbot_<phone>.session so background daemons do not hit EOFError.
"""
import argparse
import asyncio
import os
import sys
import yaml
from telethon import TelegramClient

# Add project root to import path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.userbot_manager import UserBotManager


def load_config(path: str = "config.yaml") -> dict:
    if not os.path.exists(path):
        print(f"❌ Config file not found: {path}")
        sys.exit(1)
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


async def interactive_login(phone: str):
    config = load_config()
    api_id = config.get("api_id")
    api_hash = config.get("api_hash")

    if not api_id or not api_hash:
        print("❌ api_id or api_hash is missing in config.yaml!")
        sys.exit(1)

    os.makedirs("sessions", exist_ok=True)
    session_path = UserBotManager.get_session_path(phone, is_first=False)

    print("==================================================")
    print(f"📱 Initializing UserBot: {phone}")
    print(f"📁 Session file: {session_path}.session")
    print("==================================================")
    print("Note: If logging in for the first time, Telethon will prompt below for your verification code (and 2FA password).\n")

    client = TelegramClient(session_path, api_id, api_hash)
    try:
        await client.start(phone=phone)
        me = await client.get_me()
        first_name = getattr(me, "first_name", "") or ""
        username = getattr(me, "username", "") or ""
        print("\n🎉 Login successful!")
        print(f"👤 User: {first_name} (@{username}) | ID: {me.id} | Phone: {me.phone}")

        print("🔄 Fetching recent dialogs to warm up entity cache (access_hash)...")
        dialogs = await client.get_dialogs(limit=100)
        print(f"✅ Warmup complete; cached {len(dialogs)} dialog(s) in the local session database!")

        print("\n--------------------------------------------------")
        print("📝 Next steps:")
        print("Make sure this phone number is listed under `phones` in config.yaml:")
        print("phones:")
        print(f"  - \"{phone}\"")
        print("--------------------------------------------------")
    except Exception as e:
        print(f"\n❌ Login or initialization failed: {e}")
        sys.exit(1)
    finally:
        await client.disconnect()


def main():
    parser = argparse.ArgumentParser(description="Interactive Telegram UserBot login and session setup")
    parser.add_argument("--phone", "-p", help="Phone number with country code (e.g. +8613800138000)")
    args = parser.parse_args()

    phone = args.phone
    if not phone:
        phone = input("Enter UserBot phone number (international format, e.g. +8613800138000): ").strip()

    if not phone:
        print("❌ Phone number cannot be empty")
        sys.exit(1)

    asyncio.run(interactive_login(phone))


if __name__ == "__main__":
    main()

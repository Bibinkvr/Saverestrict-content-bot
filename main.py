import os
import sys
import asyncio
import logging
import yaml
from telethon import TelegramClient
from telethon.tl.functions.bots import SetBotCommandsRequest
from telethon.tl.types import BotCommand, BotCommandScopeDefault

from db.database import Database
from bot.handlers import register_handlers
from core.monitor import MonitorManager
from core.userbot_manager import UserBotManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("tg_forward_bot")

# ---------------------------------------------------------------------------
# Reconnect strategy constants
# ---------------------------------------------------------------------------
MAX_RECONNECT_ATTEMPTS = 20      # Max application-level reconnect attempts (20 x 30min = 10h)
RECONNECT_BASE_DELAY = 1800      # Reconnect delay (seconds) = 30 minutes
RECONNECT_MAX_DELAY = 1800       # Max delay (seconds) = 30 minutes


def load_config(path: str = "config.yaml") -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


async def _start_clients(bot: TelegramClient, userbot_manager: UserBotManager,
                         config: dict) -> None:
    """Start the Bot and all UserBot clients."""
    await bot.start(bot_token=config["bot_token"])
    logger.info("Bot client started")

    await userbot_manager.start()


async def _setup_bot(bot: TelegramClient, userbot_manager: UserBotManager,
                     db: Database, config: dict) -> MonitorManager:
    """Register command menu, handlers, and restore tasks. Returns MonitorManager instance."""
    # Set Bot command menu (overwrites existing commands)
    await bot(SetBotCommandsRequest(
        scope=BotCommandScopeDefault(),
        lang_code="",
        commands=[
            BotCommand(command="start", description="Get started"),
            BotCommand(command="help", description="Usage instructions"),
            BotCommand(command="sync", description="Sync historical messages to current chat"),
            BotCommand(command="syncrestrictedmsg", description="Resend restricted messages via Takeout export API"),
            BotCommand(command="takeout", description="Resolve a single message link via Takeout export API"),
            BotCommand(command="monitor", description="Monitor new messages (UserBot must join source first)"),
            BotCommand(command="list", description="Manage all tasks"),
            BotCommand(command="settings", description="View rate limit settings"),
        ],
    ))
    logger.info("Bot command menu updated")

    # Register Bot command handlers
    primary_ub = userbot_manager.primary_userbot
    monitor_manager = MonitorManager(bot, primary_ub, db, config, userbot_manager=userbot_manager)
    register_handlers(bot, primary_ub, db, config, monitor_manager, userbot_manager=userbot_manager)
    logger.info("Command handlers registered")

    # Restore previously running monitor tasks; auto-pause orphaned sync tasks
    from db import models as _models
    _running = await _models.get_tasks_by_status(db, "running")
    _paused_count = 0
    for _t in _running:
        if _t["type"] in ("sync", "sync_restricted"):
            await _models.update_task_status(db, _t["id"], "paused")
            _paused_count += 1
    if _paused_count:
        logger.info("Auto-paused %d orphaned sync task(s) (resume via /list)", _paused_count)
    await monitor_manager.restore_tasks()

    return monitor_manager


async def main():
    config = load_config()

    # Check cryptg acceleration module
    try:
        import cryptg
        logger.info("cryptg acceleration module loaded (C/Rust AES)")
    except ImportError:
        logger.warning("cryptg not found; falling back to slower pure-python pyaes (large file transfers may be slower)")

    # Ensure required directories exist
    os.makedirs("data", exist_ok=True)
    os.makedirs("sessions", exist_ok=True)

    # Initialize database
    db = Database("data/bot.db")
    await db.init()
    logger.info("Database initialized")

    # Initialize Bot client
    bot = TelegramClient(
        "sessions/bot", config["api_id"], config["api_hash"],
        connection_retries=10, retry_delay=5, timeout=30,
    )

    # Initialize multi-UserBot manager
    userbot_manager = UserBotManager(config)

    # === Initial startup ===
    await _start_clients(bot, userbot_manager, config)
    await _setup_bot(bot, userbot_manager, db, config)

    # === Run + reconnect loop ===
    reconnect_count = 0
    while True:
        try:
            logger.info("All services ready, waiting for messages...")
            await bot.run_until_disconnected()
        except (ConnectionError, OSError) as e:
            logger.error("Connection lost: %s", e)
        except Exception as e:
            logger.error("Unexpected exception: %s", e, exc_info=True)

        # run_until_disconnected() returned -> disconnected, start reconnect
        reconnect_count += 1
        if reconnect_count > MAX_RECONNECT_ATTEMPTS:
            logger.critical(
                "Failed %d consecutive reconnect attempts; exiting (handing off to systemd restart)",
                MAX_RECONNECT_ATTEMPTS,
            )
            sys.exit(1)

        delay = min(
            RECONNECT_BASE_DELAY * (2 ** (reconnect_count - 1)),
            RECONNECT_MAX_DELAY,
        )
        logger.warning(
            "Reconnect attempt %d/%d, waiting %d seconds...",
            reconnect_count, MAX_RECONNECT_ATTEMPTS, delay,
        )
        await asyncio.sleep(delay)

        try:
            await bot.connect()
            await userbot_manager.connect_all()
            reconnect_count = 0   # Reconnect succeeded, reset counter
            logger.info("Reconnected successfully")
        except Exception as e:
            logger.error("Reconnect failed: %s", e)
            # Loop back to top; reconnect_count already incremented, continue backoff


if __name__ == "__main__":
    asyncio.run(main())


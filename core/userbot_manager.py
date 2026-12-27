"""Multi-UserBot manager: manages multiple UserBot lifecycles and priority-order probing/routing."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import TYPE_CHECKING

from telethon import TelegramClient, errors

if TYPE_CHECKING:
    pass

logger = logging.getLogger("tg_forward_bot.userbot_manager")


class UserBotManager:
    """Manages multiple UserBot instances and probes private chat access in order."""

    def __init__(self, config: dict):
        self.config = config
        self.api_id = config.get("api_id")
        self.api_hash = config.get("api_hash")
        rl_cfg = (config or {}).get("rate_limit", {})
        self.access_check_delay_sec = max(0.0, float(rl_cfg.get("access_check_delay_ms", 0)) / 1000.0)

        # Normalize phone list, preserving configured order
        phones_cfg = config.get("phones")
        if isinstance(phones_cfg, list):
            self.phones: list[str] = [str(p).strip() for p in phones_cfg if str(p).strip()]
        elif config.get("phone"):
            self.phones = [str(config["phone"]).strip()]
        else:
            self.phones = []

        self.clients: list[TelegramClient] = []
        self._client_phone_map: dict[TelegramClient, str] = {}
        self._session_paths: list[str] = []
        self._connect_locks: dict[TelegramClient, asyncio.Lock] = {}
        self._connect_epochs: dict[TelegramClient, int] = {}

    @property
    def primary_userbot(self) -> TelegramClient:
        """Primary UserBot (first in the configured list), for backward compatibility."""
        if not self.clients:
            raise RuntimeError("No UserBot clients initialized")
        return self.clients[0]

    @staticmethod
    def get_session_path(phone: str, is_first: bool = False) -> str:
        """Compute session file path from phone number."""
        clean_phone = re.sub(r"[^\w]", "", phone)
        # If first account and legacy userbot.session exists, reuse it to avoid re-login
        if is_first and os.path.exists("sessions/userbot.session"):
            return "sessions/userbot"
        # Otherwise use a separate session file named by phone number
        return f"sessions/userbot_{clean_phone}"

    async def start(self) -> None:
        """Initialize and start all configured UserBots in order."""
        if not self.phones:
            logger.error("No phone or phones configured in config.yaml")
            raise ValueError("No UserBot phone numbers configured")

        os.makedirs("sessions", exist_ok=True)
        self.clients.clear()
        self._client_phone_map.clear()
        self._session_paths.clear()
        self._connect_locks.clear()
        self._connect_epochs.clear()

        for idx, phone in enumerate(self.phones):
            is_first = (idx == 0)
            session_path = self.get_session_path(phone, is_first=is_first)
            self._session_paths.append(session_path)

            logger.info("Starting UserBot #%d [%s] (Session: %s)...",
                        idx + 1, phone, session_path)
            client = TelegramClient(
                session_path,
                self.api_id,
                self.api_hash,
                connection_retries=10,
                retry_delay=5,
                timeout=30,
            )
            # Attach phone metadata for debugging and logging
            setattr(client, "_phone", phone)
            setattr(client, "_userbot_index", idx + 1)

            await client.start(phone=phone)
            me = await client.get_me()
            first_name = getattr(me, "first_name", "") or ""
            username = getattr(me, "username", "") or ""
            logger.info("UserBot #%d [%s] logged in: %s%s (ID: %s)",
                        idx + 1, phone, first_name,
                        f" (@{username})" if username else "", me.id)

            # Warm up session dialogs at startup to cache access_hash for joined chats
            try:
                dialogs = await client.get_dialogs(limit=50)
                logger.info("UserBot #%d [%s] warmup complete, cached %d dialog(s)",
                            idx + 1, phone, len(dialogs))
            except Exception as e:
                logger.warning("UserBot #%d [%s] warmup failed (non-fatal): %s",
                               idx + 1, phone, e)

            self.clients.append(client)
            self._client_phone_map[client] = phone
            self._connect_locks[client] = asyncio.Lock()
            self._connect_epochs[client] = 0

        logger.info("All UserBot clients started (%d total)", len(self.clients))

    def _get_client_label(self, client: TelegramClient, idx: int | None = None) -> str:
        """Build unified UserBot log label (e.g. '#2 [+8613148368821]')."""
        if idx is None:
            try:
                idx = self.clients.index(client)
            except ValueError:
                ub_idx = getattr(client, "_userbot_index", None)
                idx = (ub_idx - 1) if isinstance(ub_idx, int) and ub_idx > 0 else None
        phone = self._client_phone_map.get(client) or getattr(client, "_phone", None)
        if idx is not None and phone:
            return f"#{idx + 1} [{phone}]"
        if idx is not None:
            return f"#{idx + 1}"
        return f"[{phone}]" if phone else "#?"

    @staticmethod
    def _is_client_connected(client: TelegramClient) -> bool:
        is_conn = getattr(client, "is_connected", None)
        return bool(is_conn()) if callable(is_conn) else True

    @staticmethod
    def _is_connection_error(exc: Exception) -> bool:
        return isinstance(exc, (ConnectionError, OSError, asyncio.TimeoutError))

    async def ensure_connected(
        self,
        client: TelegramClient,
        *,
        force_reconnect: bool = False,
        expected_epoch: int | None = None,
    ) -> tuple[bool, str | None]:
        """Ensure the specified UserBot is connected; lock per client to prevent duplicate connects."""
        if not force_reconnect and self._is_client_connected(client):
            return True, None

        lock = self._connect_locks.setdefault(client, asyncio.Lock())
        label = self._get_client_label(client)
        async with lock:
            cur_epoch = self._connect_epochs.get(client, 0)
            if force_reconnect:
                # Reuse new connection if another coroutine already reconnected while waiting
                if expected_epoch is not None and cur_epoch != expected_epoch and self._is_client_connected(client):
                    logger.debug("UserBot %s connection already refreshed by concurrent request, skipping", label)
                    return True, None
                logger.warning("UserBot %s connection error detected, disconnecting and forcing reconnect...", label)
                try:
                    await client.disconnect()
                except Exception:
                    pass
            else:
                if self._is_client_connected(client):
                    return True, None
                logger.info("UserBot %s disconnected, auto-reconnecting...", label)

            try:
                await client.connect()
                self._connect_epochs[client] = cur_epoch + 1
                logger.info("UserBot %s auto-reconnected successfully", label)
                return True, None
            except Exception as e:
                err_desc = f"{type(e).__name__}: {e}"
                logger.error("UserBot %s auto-reconnect failed: %s", label, err_desc)
                return False, err_desc

    async def _probe_client_access(
        self,
        idx: int,
        client: TelegramClient,
        int_chat_id: int,
        msg_id: int | None,
        *,
        refresh_dialogs: bool,
    ) -> tuple[bool, str | None]:
        """Probe readability of target chat for a single UserBot; reconnect and retry once on connection error."""
        label = self._get_client_label(client, idx)
        ok, conn_err = await self.ensure_connected(client)
        if not ok:
            return False, conn_err

        for attempt in range(2):
            epoch = self._connect_epochs.get(client, 0)
            try:
                if refresh_dialogs:
                    logger.debug("Round 2 probe: UserBot %s refreshing recent dialogs...", label)
                    await client.get_dialogs(limit=30)
                else:
                    logger.debug("Round 1 probe: UserBot %s checking local session cache...", label)

                await client.get_input_entity(int_chat_id)

                if not refresh_dialogs:
                    logger.info("UserBot %s local session hit chat_id=%s, verifying readability...",
                                label, int_chat_id)

                if msg_id:
                    msg = await client.get_messages(int_chat_id, ids=msg_id)
                    if not refresh_dialogs:
                        if msg is None:
                            # Empty message may be deleted; no permission error means chat itself is accessible
                            logger.info("UserBot %s can access chat %s (target msg %s not found)",
                                        label, int_chat_id, msg_id)
                        else:
                            logger.info("UserBot %s read msg_id=%s successfully", label, msg_id)
                else:
                    await client.get_entity(int_chat_id)

                if refresh_dialogs:
                    logger.info("✅ UserBot %s matched and verified after refresh chat_id=%s; selected",
                                label, int_chat_id)
                else:
                    logger.info("✅ UserBot %s verified; selected as active client (stopping probe)", label)
                return True, None

            except (ValueError, errors.ChannelPrivateError,
                    errors.ChatAdminRequiredError, errors.UserNotParticipantError) as e:
                if refresh_dialogs:
                    logger.debug("UserBot %s still inaccessible after refresh (%s)", label, type(e).__name__)
                else:
                    logger.info("UserBot %s has no access to chat_id=%s (%s), probing next...",
                                label, int_chat_id, type(e).__name__)
                return False, None
            except Exception as e:
                if self._is_connection_error(e) and attempt == 0:
                    logger.warning("UserBot %s connection error during probe (%s), reconnecting and retrying...", label, e)
                    ok, conn_err = await self.ensure_connected(
                        client, force_reconnect=True, expected_epoch=epoch
                    )
                    if ok:
                        continue
                    return False, conn_err

                if self._is_connection_error(e):
                    err_desc = f"{type(e).__name__}: {e}"
                    logger.warning("UserBot %s still has connection error after reconnect chat_id=%s: %s",
                                   label, int_chat_id, err_desc)
                    return False, err_desc

                if refresh_dialogs:
                    logger.debug("UserBot %s still inaccessible after refresh: %s", label, e)
                else:
                    logger.warning("UserBot %s probe error chat_id=%s: %s, probing next...",
                                   label, int_chat_id, e)
                return False, None

        return False, None

    async def resolve_accessible_userbot(
        self,
        chat_id: int | str,
        msg_id: int | None = None,
    ) -> tuple[TelegramClient | None, str | None]:
        """Probe which UserBot can access the specified chat_id in configured order.

        Returns (client, error_message).
        If probing succeeds, returns (client, None);
        if no UserBot can access it, returns (None, error_description).
        """
        if not self.clients:
            return None, "No UserBot clients available"

        # Public username (e.g. "channel_name") or non-numeric chat_id defaults to primary UserBot
        int_chat_id: int | None = None
        if not (isinstance(chat_id, str) and not chat_id.startswith("-100")):
            if isinstance(chat_id, (int, str)) and str(chat_id).lstrip("-").isdigit():
                int_chat_id = int(chat_id)

        if int_chat_id is None:
            logger.debug("Public/non-numeric chat %s handled directly by primary UserBot", chat_id)
            primary = self.primary_userbot
            ok, conn_err = await self.ensure_connected(primary)
            if not ok:
                return None, f"Primary UserBot connection failed, please retry later ({conn_err})"
            return primary, None

        logger.info("Probing UserBots in order for chat_id=%s (msg_id=%s) (%d candidate(s))...",
                    int_chat_id, msg_id, len(self.clients))

        conn_failures: list[str] = []
        failed_conn_indices: set[int] = set()

        # -------------------------------------------------------------
        # Round 1 probe: check local session cache in configured order
        # -------------------------------------------------------------
        for idx, client in enumerate(self.clients):
            if idx > 0 and self.access_check_delay_sec > 0:
                await asyncio.sleep(self.access_check_delay_sec)
            accessible, conn_err = await self._probe_client_access(
                idx, client, int_chat_id, msg_id, refresh_dialogs=False
            )
            if accessible:
                return client, None
            if conn_err:
                failed_conn_indices.add(idx)
                conn_failures.append(f"{self._get_client_label(client, idx)}: {conn_err}")

        # -------------------------------------------------------------
        # Round 2 probe (fallback): refresh dialogs for each client in order
        # -------------------------------------------------------------
        logger.info("Round 1 probe missed all; refreshing get_dialogs and retrying in order...")
        for idx, client in enumerate(self.clients):
            if idx in failed_conn_indices:
                continue
            accessible, conn_err = await self._probe_client_access(
                idx, client, int_chat_id, msg_id, refresh_dialogs=True
            )
            if accessible:
                return client, None
            if conn_err:
                conn_failures.append(f"{self._get_client_label(client, idx)}: {conn_err}")

        if conn_failures:
            logger.warning("❌ Failed to probe private chat_id=%s (connection errors: %s)",
                           int_chat_id, "; ".join(conn_failures))
            return None, "Some UserBots had connection or reconnect errors; temporarily unable to access this private channel/group, please retry later"

        logger.warning("❌ None of the configured UserBots (%d) can access private chat_id=%s",
                       len(self.clients), int_chat_id)
        return None, "None of the configured UserBots have joined or have access to this private channel/group"

    async def connect_all(self) -> None:
        """Reconnect all UserBots."""
        for client in self.clients:
            await self.ensure_connected(client)

    async def disconnect_all(self) -> None:
        """Disconnect all UserBots."""
        for idx, client in enumerate(self.clients):
            try:
                await client.disconnect()
            except Exception:
                pass

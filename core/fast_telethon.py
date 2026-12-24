"""FastTelethon: safe multi-connection concurrent transfer engine.

Community best practices:
1. Uses Telethon's official _borrow_exported_sender / _return_exported_sender pool.
2. Strict try...finally sender release to prevent connection leaks and hung tasks.
3. Supports configurable concurrent connections (default 4) to avoid DC rate limits & FLOOD_PREMIUM_WAIT.
4. Zero-division guards and size-threshold routing for small/empty files (<10MB falls back to native).
5. Random-seek atomic writes and progress tracking with elapsed time & average throughput (MB/s).
"""

import asyncio
import logging
import os
import time

from telethon import TelegramClient, errors, functions, helpers, types, utils
from telethon.network import MTProtoSender

logger = logging.getLogger("tg_forward_bot.fast_telethon")

PART_SIZE = 512 * 1024  # 512 KB part size (max allowed by Telegram MTProto)
MIN_PARALLEL_FILE_SIZE = 10 * 1024 * 1024  # 10 MB (below this, concurrent handshake overhead isn't worth it)
MIN_CONNECTIONS = 1
DEFAULT_CONNECTIONS = 4


def clamp_connections(n: int) -> int:
    """Enforce minimum connection count (>= 1); upper bound is controlled by config."""
    try:
        val = int(n)
    except (ValueError, TypeError):
        val = DEFAULT_CONNECTIONS
    return max(MIN_CONNECTIONS, val)


async def _acquire_senders(client: TelegramClient, dc_id: int, count: int) -> tuple[list, any]:
    """Acquire count usable MTProtoSenders for the given dc_id.

    1. If dc_id == client.session.dc_id (same DC, e.g. uploading to home DC):
       - Telegram forbids ExportAuthorizationRequest to the same DC.
       - Reuse client.session.auth_key to open count independent MTProtoSender connections.
    2. If dc_id != client.session.dc_id (remote DC, e.g. downloading from another DC):
       - First connection borrows via client._borrow_exported_sender(dc_id) to export/import auth.
       - Remaining count - 1 connections reuse the borrowed sender's auth_key.
    """
    is_same_dc = (dc_id == client.session.dc_id)
    senders = []
    borrowed_sender = None

    try:
        if is_same_dc:
            dc = await client._get_dc(dc_id)
            for _ in range(count):
                sender = MTProtoSender(client.session.auth_key, loggers=client._log)
                await sender.connect(client._connection(
                    dc.ip_address,
                    dc.port,
                    dc.id,
                    loggers=client._log,
                    proxy=client._proxy,
                    local_addr=client._local_addr,
                ))
                senders.append(sender)
        else:
            borrowed_sender = await client._borrow_exported_sender(dc_id)
            senders.append(borrowed_sender)

            if count > 1 and getattr(borrowed_sender, "auth_key", None):
                dc = await client._get_dc(dc_id)
                for _ in range(count - 1):
                    sender = MTProtoSender(borrowed_sender.auth_key, loggers=client._log)
                    await sender.connect(client._connection(
                        dc.ip_address,
                        dc.port,
                        dc.id,
                        loggers=client._log,
                        proxy=client._proxy,
                        local_addr=client._local_addr,
                    ))
                    senders.append(sender)

        return senders, borrowed_sender
    except Exception:
        for s in senders:
            if s is not borrowed_sender:
                try:
                    await s.disconnect()
                except Exception:
                    pass
        if borrowed_sender:
            try:
                await client._return_exported_sender(borrowed_sender)
            except Exception:
                pass
        raise


async def _release_senders(client: TelegramClient, senders: list, borrowed_sender) -> None:
    """Disconnect all extra senders and return borrowed_sender."""
    for s in senders:
        if s is not borrowed_sender:
            try:
                await s.disconnect()
            except Exception as e:
                logger.debug("[FastTelethon] Error disconnecting extra sender: %s", e)
    if borrowed_sender:
        try:
            await client._return_exported_sender(borrowed_sender)
        except Exception as e:
            logger.debug("[FastTelethon] Error returning borrowed sender: %s", e)


async def fast_download_file(
    client: TelegramClient,
    location,
    out_file_path: str,
    file_size: int | None = None,
    connection_count: int = DEFAULT_CONNECTIONS,
    progress_callback=None,
) -> str:
    """Download a Telegram media file concurrently across multiple connections.

    :param client: TelegramClient instance (typically UserBot)
    :param location: Target message or media object (Message / Document / InputDocumentFileLocation, etc.)
    :param out_file_path: Local destination file path
    :param file_size: Total file size in bytes (auto-resolved if omitted)
    :param connection_count: Concurrent connection count (recommended: 4, range: 2-8)
    :param progress_callback: Progress callback (current_bytes, total_bytes)
    :return: Local file path once written
    """
    start_time = time.monotonic()

    # 1. Fast pre-check if file_size was provided
    if file_size is not None and file_size <= 0:
        raise ValueError("Invalid or empty file size; aborting concurrent download")
    if file_size is not None and file_size < MIN_PARALLEL_FILE_SIZE:
        raise ValueError(
            f"File size ({file_size / (1024 * 1024):.2f} MB) is below concurrent threshold "
            f"({MIN_PARALLEL_FILE_SIZE / (1024 * 1024)} MB); use native single-connection download"
        )

    # 2. Resolve target location and DC
    dc_id, input_location = utils.get_input_location(location)
    if dc_id is None:
        dc_id = client.session.dc_id

    # 3. Resolve file_size from location if not provided
    if file_size is None:
        if hasattr(location, "size") and location.size:
            file_size = location.size
        elif hasattr(location, "document") and getattr(location.document, "size", None):
            file_size = location.document.size
        elif hasattr(location, "media"):
            doc = getattr(location.media, "document", None)
            if doc and getattr(doc, "size", None):
                file_size = doc.size

    if not file_size or file_size <= 0:
        raise ValueError("Unable to resolve file size or file is empty; skipping concurrent download")

    if file_size < MIN_PARALLEL_FILE_SIZE:
        raise ValueError(
            f"File size ({file_size / (1024 * 1024):.2f} MB) is below concurrent threshold "
            f"({MIN_PARALLEL_FILE_SIZE / (1024 * 1024)} MB); use native single-connection download"
        )

    # 3. Compute part count and active connections
    part_count = (file_size + PART_SIZE - 1) // PART_SIZE
    if part_count == 0:
        raise ValueError("Part count is 0; aborting download")

    active_connections = min(clamp_connections(connection_count), part_count)

    # 4. Ensure local directory exists and pre-allocate file
    os.makedirs(os.path.dirname(os.path.abspath(out_file_path)), exist_ok=True)
    with open(out_file_path, "wb") as f:
        f.truncate(file_size)

    # 5. Prepare concurrent task queue
    queue = asyncio.Queue()
    for part_idx in range(part_count):
        offset = part_idx * PART_SIZE
        limit = min(PART_SIZE, file_size - offset)
        queue.put_nowait((part_idx, offset, limit))

    senders = []
    borrowed_sender = None
    file_lock = asyncio.Lock()
    downloaded_bytes = 0
    progress_lock = asyncio.Lock()

    logger.debug(
        "[FastTelethon] Starting concurrent download: DC=%s, size=%.2f MB, parts=%d, connections=%d",
        dc_id, file_size / (1024 * 1024), part_count, active_connections,
    )

    try:
        senders, borrowed_sender = await _acquire_senders(client, dc_id, active_connections)

        with open(out_file_path, "r+b") as fh:
            async def worker(sender):
                nonlocal downloaded_bytes
                while True:
                    try:
                        part_idx, offset, limit = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break

                    res = None
                    last_err = None
                    for attempt in range(3):
                        try:
                            # limit must be 512KB-aligned
                            res = await sender.send(
                                functions.upload.GetFileRequest(
                                    location=input_location,
                                    offset=offset,
                                    limit=PART_SIZE,
                                )
                            )
                            break
                        except errors.FloodWaitError as fe:
                            if fe.seconds <= 5:
                                logger.warning("[FastTelethon] DC=%s rate-limit wait %ss", dc_id, fe.seconds)
                                await asyncio.sleep(fe.seconds)
                            else:
                                raise
                        except Exception as e:
                            last_err = e
                            if attempt == 2:
                                raise
                            await asyncio.sleep(0.5 * (attempt + 1))

                    if not res or not getattr(res, "bytes", None):
                        raise RuntimeError(
                            f"Part #{part_idx} download failed or returned empty data: {last_err}"
                        )

                    chunk_data = res.bytes[:limit]
                    async with file_lock:
                        fh.seek(offset)
                        fh.write(chunk_data)

                    async with progress_lock:
                        downloaded_bytes += len(chunk_data)
                        if progress_callback:
                            try:
                                progress_callback(downloaded_bytes, file_size)
                            except Exception:
                                pass

                    queue.task_done()

            # Run all workers concurrently
            tasks = [asyncio.create_task(worker(s)) for s in senders]
            await asyncio.gather(*tasks)

    finally:
        await _release_senders(client, senders, borrowed_sender)

    elapsed = max(0.001, time.monotonic() - start_time)
    speed_mb = (file_size / (1024 * 1024)) / elapsed
    logger.info(
        "[FastTelethon] Download complete: size=%.2f MB, elapsed=%.2fs, avg_speed=%.2f MB/s",
        file_size / (1024 * 1024), elapsed, speed_mb,
    )
    return out_file_path


async def fast_upload_file(
    client: TelegramClient,
    file_path: str,
    connection_count: int = DEFAULT_CONNECTIONS,
    progress_callback=None,
) -> types.InputFileBig | types.InputFile:
    """Upload a local file to Telegram concurrently across multiple connections.

    :param client: TelegramClient instance (typically Bot or UserBot)
    :param file_path: Local file path
    :param connection_count: Concurrent connection count (recommended: 4, range: 2-8)
    :param progress_callback: Progress callback (current_bytes, total_bytes)
    :return: InputFileBig or InputFile for send_file
    """
    start_time = time.monotonic()

    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"File not found: {file_path}")

    file_size = os.path.getsize(file_path)
    if file_size <= 0:
        raise ValueError("File is empty; cannot perform concurrent upload")

    if file_size < MIN_PARALLEL_FILE_SIZE:
        raise ValueError(
            f"File size ({file_size / (1024 * 1024):.2f} MB) is below concurrent threshold "
            f"({MIN_PARALLEL_FILE_SIZE / (1024 * 1024)} MB); use native single-connection upload"
        )

    # 1. Basic part calculations
    part_count = (file_size + PART_SIZE - 1) // PART_SIZE
    is_large = file_size > 10 * 1024 * 1024  # >10MB uses SaveBigFilePartRequest
    file_id = helpers.generate_random_long()
    file_name = os.path.basename(file_path)
    dc_id = client.session.dc_id
    active_connections = min(clamp_connections(connection_count), part_count)

    # 2. Prepare part queue
    queue = asyncio.Queue()
    for part_idx in range(part_count):
        offset = part_idx * PART_SIZE
        limit = min(PART_SIZE, file_size - offset)
        queue.put_nowait((part_idx, offset, limit))

    senders = []
    borrowed_sender = None
    file_read_lock = asyncio.Lock()
    uploaded_bytes = 0
    progress_lock = asyncio.Lock()

    logger.debug(
        "[FastTelethon] Starting concurrent upload: DC=%s, size=%.2f MB, parts=%d, connections=%d, is_large=%s",
        dc_id, file_size / (1024 * 1024), part_count, active_connections, is_large,
    )

    try:
        senders, borrowed_sender = await _acquire_senders(client, dc_id, active_connections)

        with open(file_path, "rb") as fh:
            async def worker(sender):
                nonlocal uploaded_bytes
                while True:
                    try:
                        part_idx, offset, limit = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break

                    # Read part
                    async with file_read_lock:
                        fh.seek(offset)
                        chunk_data = fh.read(limit)

                    if not chunk_data:
                        raise RuntimeError(f"Read empty data for part #{part_idx} (offset={offset})")

                    # Build request
                    if is_large:
                        req = functions.upload.SaveBigFilePartRequest(
                            file_id=file_id,
                            file_part=part_idx,
                            file_total_parts=part_count,
                            bytes=chunk_data,
                        )
                    else:
                        req = functions.upload.SaveFilePartRequest(
                            file_id=file_id,
                            file_part=part_idx,
                            bytes=chunk_data,
                        )

                    # Send request with retries
                    for attempt in range(3):
                        try:
                            await sender.send(req)
                            break
                        except errors.FloodWaitError as fe:
                            if fe.seconds <= 5:
                                logger.warning("[FastTelethon] Upload part rate-limit wait %ss", fe.seconds)
                                await asyncio.sleep(fe.seconds)
                            else:
                                raise
                        except Exception as e:
                            err_str = str(e)
                            if "FLOOD_PREMIUM_WAIT" in err_str:
                                logger.error(
                                    "[FastTelethon] Hit Telegram server FLOOD_PREMIUM_WAIT limit: %s",
                                    err_str,
                                )
                                raise
                            if attempt == 2:
                                raise
                            await asyncio.sleep(0.5 * (attempt + 1))

                    async with progress_lock:
                        uploaded_bytes += len(chunk_data)
                        if progress_callback:
                            try:
                                progress_callback(uploaded_bytes, file_size)
                            except Exception:
                                pass

                    queue.task_done()

            # Run all workers concurrently
            tasks = [asyncio.create_task(worker(s)) for s in senders]
            await asyncio.gather(*tasks)

    finally:
        await _release_senders(client, senders, borrowed_sender)

    elapsed = max(0.001, time.monotonic() - start_time)
    speed_mb = (file_size / (1024 * 1024)) / elapsed
    logger.info(
        "[FastTelethon] Upload complete: size=%.2f MB, elapsed=%.2fs, avg_speed=%.2f MB/s",
        file_size / (1024 * 1024), elapsed, speed_mb,
    )

    if is_large:
        return types.InputFileBig(id=file_id, parts=part_count, name=file_name)
    return types.InputFile(id=file_id, parts=part_count, name=file_name, md5_checksum="")

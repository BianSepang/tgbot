"""Torrent and magnet link download handler backed by aria2c RPC."""

import asyncio
import logging
import os
import tempfile
import urllib.parse

import aiohttp
from pyrogram import Client

from core.handler import command
from core.message import SafeMessage
from plugins.download import _monitor_download
from utils.aria2_client import (
    DownloadEntry,
    add_magnet,
    add_torrent,
    get_chat_state,
    health_check,
    is_available,
    refresh_status_message,
)
from utils.fileio import file_exists, remove_file
from utils.ytdl_utils import validate_url

logger = logging.getLogger(__name__)

_TORRENT_MAX_SIZE: int = 10 * 1024 * 1024  # 10 MB limit for .torrent files


def _is_magnet(uri: str) -> bool:
    """Returns ``True`` when *uri* looks like a valid magnet link.

    Args:
        uri: Input string to test.

    Returns:
        ``True`` if the string starts with ``magnet:?`` and contains a
        BitTorrent info-hash parameter.
    """
    return uri.startswith("magnet:?") and "xt=urn:btih:" in uri.lower()


def _is_torrent_url(url: str) -> bool:
    """Returns ``True`` when *url* points to a ``.torrent`` file over HTTP(S).

    Args:
        url: URL string to test.

    Returns:
        ``True`` if the URL passes ``validate_url`` and the path ends with
        ``.torrent``.
    """
    if not validate_url(url):
        return False
    parsed = urllib.parse.urlparse(url)
    return parsed.path.lower().endswith(".torrent")


async def _download_torrent_file(url: str) -> str:
    """Downloads a remote ``.torrent`` file to a temporary path.

    Uses ``aiohttp`` for a fully non-blocking download.  The response body
    is limited to ``_TORRENT_MAX_SIZE`` bytes to prevent abuse.

    Args:
        url: HTTP/HTTPS URL pointing to a ``.torrent`` file.

    Returns:
        Absolute path to the downloaded temporary ``.torrent`` file.

    Raises:
        ValueError: If the response exceeds the size limit or is empty.
        aiohttp.ClientError: On network-level failures.
    """
    async with aiohttp.ClientSession() as session, session.get(url) as resp:
        resp.raise_for_status()
        data = await resp.read()
        if not data:
            raise ValueError("Empty response when downloading .torrent file")
        if len(data) > _TORRENT_MAX_SIZE:
            raise ValueError(f".torrent file exceeds {_TORRENT_MAX_SIZE // (1024 * 1024)} MB limit")

    # Write to a temp file using asyncio.to_thread to avoid blocking.
    fd, tmp_path = await asyncio.to_thread(tempfile.mkstemp, suffix=".torrent")

    def _write_and_close() -> None:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)

    await asyncio.to_thread(_write_and_close)
    return tmp_path


@command(
    "aria",
    category="Media",
    description=(
        "Download a torrent or magnet link via aria2c. "
        "Supports magnet URIs, .torrent file URLs, and .torrent document attachments."
    ),
    plugin="download",
    usage="<magnet:|torrent-url>",
)
async def aria_command(client: Client, message: SafeMessage) -> None:
    """Starts an aria2c download from a magnet link, torrent URL, or document attachment.

    The file is saved to the configured download directory and its local path
    is sent as a reply on completion. Use ``/upload`` to forward the file to
    Telegram or Google Drive afterwards.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    if not is_available():
        await message.reply_text(
            "❌ **aria2c is not installed.** The `/aria` command is unavailable."
        )
        return

    if not message.from_user:
        await message.reply_text("❌ Unable to determine your user identity for this request.")
        return

    chat_id = message.chat.id
    user_id = message.from_user.id

    # --- Determine input type ---
    gid: str | None = None
    initial_name: str = "Fetching metadata…"
    source_url: str = ""
    tmp_torrent: str | None = None

    try:
        # Case 0: User replied to a message containing a .torrent document.
        replied = message.reply_to_message
        replied_doc = replied.document if replied is not None else None
        replied_doc_name = replied_doc.file_name if replied_doc is not None else ""
        if (
            replied is not None
            and replied_doc is not None
            and replied_doc_name.lower().endswith(".torrent")
        ):
            if not await health_check():
                await message.reply_text(
                    "❌ **aria2c daemon is unresponsive and could not be restarted.**"
                    " Please try again later."
                )
                return

            fd, tmp_torrent = await asyncio.to_thread(tempfile.mkstemp, suffix=".torrent")
            await asyncio.to_thread(os.close, fd)
            downloaded_path = await replied.download(file_name=tmp_torrent)
            if not downloaded_path or not await file_exists(downloaded_path):
                await message.reply_text("❌ Failed to download the replied `.torrent` file.")
                return

            gid = await add_torrent(downloaded_path)
            initial_name = os.path.splitext(replied_doc_name)[0] or "Fetching metadata…"
            source_url = f"attachment:{replied_doc_name}"

        # Case 1: Document attachment with /aria as caption.
        elif message.document is not None:
            doc_name = message.document.file_name or ""
            if not doc_name.lower().endswith(".torrent"):
                await message.reply_text(
                    "❌ **Invalid attachment.** Only `.torrent` files are supported."
                )
                return

            if not await health_check():
                await message.reply_text(
                    "❌ **aria2c daemon is unresponsive and could not be restarted.**"
                    " Please try again later."
                )
                return

            fd, tmp_torrent = await asyncio.to_thread(tempfile.mkstemp, suffix=".torrent")
            await asyncio.to_thread(os.close, fd)
            downloaded_path = await message.download(file_name=tmp_torrent)
            if not downloaded_path or not await file_exists(downloaded_path):
                await message.reply_text("❌ Failed to download the attached .torrent file.")
                return

            gid = await add_torrent(downloaded_path)
            initial_name = os.path.splitext(doc_name)[0] or "Fetching metadata…"
            source_url = f"attachment:{doc_name}"

        # Case 2: Command argument (magnet link or torrent URL).
        elif len(message.command) >= 2:
            arg = message.command[1]

            if _is_magnet(arg):
                if not await health_check():
                    await message.reply_text(
                        "❌ **aria2c daemon is unresponsive and could not be restarted.**"
                        " Please try again later."
                    )
                    return

                gid = await add_magnet(arg)
                source_url = arg

            elif _is_torrent_url(arg):
                if not await health_check():
                    await message.reply_text(
                        "❌ **aria2c daemon is unresponsive and could not be restarted.**"
                        " Please try again later."
                    )
                    return

                try:
                    tmp_torrent = await _download_torrent_file(arg)
                except (aiohttp.ClientError, ValueError) as exc:
                    await message.reply_text(f"❌ **Failed to download .torrent file:**\n`{exc}`")
                    return

                gid = await add_torrent(tmp_torrent)
                parsed = urllib.parse.urlparse(arg)
                basename = os.path.basename(parsed.path)
                initial_name = os.path.splitext(basename)[0] if basename else "Fetching metadata…"
                source_url = arg

            else:
                await message.reply_text(
                    "❌ **Invalid input.** Expected a magnet link or `.torrent` URL.\n\n"
                    "**Usage:** `/aria <magnet-link|torrent-url>`\n\n"
                    "**Examples:**\n"
                    "• `/aria magnet:?xt=urn:btih:...`\n"
                    "• `/aria https://example.com/file.torrent`\n"
                    "• Send a `.torrent` file with `/aria` as the caption\n\n"
                    "Use /upload to send the downloaded file to Telegram or Google Drive."
                )
                return

        else:
            await message.reply_text(
                "**Usage:** `/aria <magnet-link|torrent-url>`\n\n"
                "**Examples:**\n"
                "• `/aria magnet:?xt=urn:btih:...`\n"
                "• `/aria https://example.com/file.torrent`\n"
                "• Send a `.torrent` file with `/aria` as the caption\n\n"
                "Use /upload to send the downloaded file to Telegram or Google Drive."
            )
            return

    except Exception as exc:
        logger.error("Failed to add torrent/magnet: %s", exc, exc_info=True)
        await message.reply_text(f"❌ **Failed to add download:**\n`{exc}`")
        return

    finally:
        # Clean up the temporary .torrent file regardless of outcome.
        if tmp_torrent and await file_exists(tmp_torrent):
            try:
                await remove_file(tmp_torrent)
            except OSError:
                pass

    if gid is None:
        await message.reply_text("❌ **Failed to add download:** no GID returned.")
        return

    entry: DownloadEntry = {
        "gid": gid,
        "url": source_url,
        "user_id": user_id,
        "command_message_id": message.id,
        "status": "pending",
        "filename": initial_name,
        "progress_pct": 0.0,
        "speed": 0.0,
        "error_msg": "",
        "started_at": 0.0,
        "total_bytes": 0.0,
        "downloaded_bytes": 0.0,
        "bt_seeders": 0,
        "bt_leechers": 0,
    }

    state = get_chat_state(chat_id)
    async with state.lock:
        state.entries[gid] = entry
        if state.status_message is not None:
            try:
                await state.status_message.delete()
            except Exception:
                pass
            state.status_message = None
        state.last_edit = 0.0
        await refresh_status_message(
            client,
            chat_id,
            state,
            reply_to_message_id=message.id,
        )

    # Spawn a per-GID monitoring task using the shared monitor from download.py.
    state.tasks[gid] = asyncio.create_task(
        _monitor_download(client, chat_id, gid),
    )
    logger.info(
        "command=torrent queued gid=%s source=%s user_id=%d chat_id=%d msg_id=%d",
        gid,
        source_url,
        user_id,
        chat_id,
        message.id,
    )

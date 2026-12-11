"""Download and cancel command handlers backed by aria2c RPC."""

import asyncio
import logging
import os
import tempfile
import time
import urllib.parse
from pathlib import Path

import aiohttp
from pyrogram.client import Client
from pyrogram.types import ReplyParameters

from core.config import ADMIN_IDS
from core.handler import command
from core.message import SafeMessage
from utils.aria2_client import (
    ChatDownloadState,
    DownloadEntry,
    add_magnet,
    add_torrent,
    add_uri,
    bt_name_from_aria2,
    cleanup_download_status_entry,
    cleanup_file,
    dirpath_from_aria2,
    filename_from_aria2,
    filepath_from_aria2,
    get_chat_state,
    health_check,
    is_available,
    refresh_chat_status_panel,
    refresh_status_message,
    remove_download,
    tell_status,
)
from utils.direct_link_generator import match_generator, resolve_direct_link
from utils.download_upload import is_html_file
from utils.fileio import file_exists, remove_file
from utils.torrent_utils import download_torrent_file, is_magnet, is_torrent_url
from utils.ytdl_utils import validate_url

logger = logging.getLogger(__name__)

STATUS_POLL_INTERVAL_SECONDS: float = 3.0
_STALL_TIMEOUT_SECONDS: float = 1800.0  # 30 minutes


async def _monitor_download(
    client: Client,
    chat_id: int,
    gid: str,
) -> None:
    """Polls aria2c for a single download and drives its lifecycle.

    Updates the ``DownloadEntry`` in the chat state and refreshes the
    consolidated status panel. On completion the downloaded file is left in
    the configured download directory and the user is notified of its local
    path.

    Args:
        client: Active bot client.
        chat_id: Chat where the download was requested.
        gid: aria2c download GID.

    Returns:
        None
    """
    state = get_chat_state(chat_id)
    file_path: str | None = None
    aria2_status: str = ""
    _download_succeeded: bool = False
    _entry_user_id: int = 0
    _entry_url: str = ""
    _last_progress_time: float = time.time()
    _prev_completed: int = 0
    _panel_shown: bool = False
    _cmd_msg_id_for_panel: int | None = None

    try:
        while True:
            try:
                status = await tell_status(gid)
            except Exception:
                logger.warning("[%s] tell_status failed, retrying…", gid)
                await asyncio.sleep(STATUS_POLL_INTERVAL_SECONDS)
                continue

            aria2_status = str(status.get("status", ""))

            async with state.lock:
                entry = state.entries.get(gid)
                if entry is None:
                    return  # Removed externally (e.g. /cancel).

                # Capture identity context on first poll for use in terminal logs.
                if not _entry_url:
                    _entry_user_id = entry["user_id"]
                    _entry_url = entry["url"]
                    _cmd_msg_id_for_panel = entry["command_message_id"]

                # Update filename once aria2c allocates the file.
                # Prefer the BT torrent name over the generic filename.
                bt_name = bt_name_from_aria2(status)
                if bt_name:
                    display_name = bt_name
                else:
                    new_name = filename_from_aria2(status)
                    display_name = new_name if new_name and new_name != "download" else ""

                if display_name:
                    entry["filename"] = display_name
                    # Reveal the panel on the first poll where a real name is known.
                    if not _panel_shown:
                        entry["panel_ready"] = True
                        _panel_shown = True
                        state.last_edit = 0.0  # Force immediate panel creation.

                # Populate BT peer counts only for BT downloads.
                # aria2 reports `connections` for all download types (HTTP included),
                # but `numSeeders` is BT-only — use it as the gate so HTTP downloads
                # never produce a non-zero leecher count from plain connections.
                num_seeders_raw = status.get("numSeeders", "")
                if num_seeders_raw:
                    connections_raw = status.get("connections", "")
                    s = int(num_seeders_raw)
                    c = int(connections_raw) if connections_raw else 0
                    entry["bt_seeders"] = s
                    entry["bt_leechers"] = max(0, c - s)

                total = int(status.get("totalLength", 0))
                completed = int(status.get("completedLength", 0))
                speed = int(status.get("downloadSpeed", 0))
                pct = (completed * 100.0 / total) if total > 0 else 0.0

                # Track progress for stall detection.
                if completed > _prev_completed:
                    _last_progress_time = time.time()
                    _prev_completed = completed

                entry["progress_pct"] = pct
                entry["speed"] = float(speed)
                entry["total_bytes"] = float(total)
                entry["downloaded_bytes"] = float(completed)

                match aria2_status:
                    case "active" | "waiting":
                        if entry["started_at"] <= 0:
                            entry["started_at"] = time.time()
                        entry["status"] = "downloading"
                    case "paused":
                        entry["status"] = "downloading"
                    case "complete" | "seeding":
                        # Don't render "Complete" in the panel — the dedicated
                        # completion reply message covers this state.
                        entry["progress_pct"] = 100.0
                    case "error":
                        err_msg = (
                            str(status.get("errorMessage", ""))
                            or f"error code {status.get('errorCode', '?')}"
                        )
                        entry["status"] = "error"
                        entry["error_msg"] = err_msg
                        entry["panel_ready"] = True  # Always show errors.
                    case "removed":
                        entry["status"] = "cancelled"

                # Only refresh the panel when the entry is visible and the
                # operation has not silently completed (cleanup handles that).
                if entry["panel_ready"] and aria2_status not in {"complete", "seeding"}:
                    await refresh_status_message(
                        client, chat_id, state, reply_to_message_id=_cmd_msg_id_for_panel
                    )

            # Stall detection — cancel if no bytes have been downloaded for
            # _STALL_TIMEOUT_SECONDS.  This catches dead magnets with zero
            # seeders and stuck torrents alike.
            if (
                aria2_status in {"active", "waiting", "paused"}
                and time.time() - _last_progress_time > _STALL_TIMEOUT_SECONDS
            ):
                timeout_mins = int(_STALL_TIMEOUT_SECONDS // 60)
                logger.warning(
                    "[%s] stall timeout — no progress for %d minutes, "
                    "cancelling. url=%s user_id=%d chat_id=%d",
                    gid,
                    timeout_mins,
                    _entry_url,
                    _entry_user_id,
                    chat_id,
                )
                async with state.lock:
                    entry = state.entries.get(gid)
                    if entry is not None:
                        entry["status"] = "error"
                        entry["error_msg"] = (
                            f"Download stalled — no progress for {timeout_mins} minutes"
                        )
                        entry["panel_ready"] = True  # Ensure stall error is visible.
                    await refresh_status_message(
                        client, chat_id, state, reply_to_message_id=_cmd_msg_id_for_panel
                    )
                try:
                    await remove_download(gid)
                except Exception:
                    pass
                break

            # Terminal states — break out of the poll loop.
            # Exception: when aria2 reports "complete" for a magnet metadata-fetch
            # it immediately spawns a new GID for the actual content download,
            # listed in the `followedBy` array.  In that case we pivot to the new
            # GID and keep monitoring rather than treating the metadata-fetch as a
            # successful download.
            if aria2_status in {"complete", "seeding", "error", "removed"}:
                followed_by: list[str] = status.get("followedBy", [])  # type: ignore[assignment]
                if aria2_status == "complete" and followed_by:
                    new_gid = followed_by[0]
                    logger.info(
                        "[%s] metadata-fetch complete; pivoting to content GID %s",
                        gid,
                        new_gid,
                    )
                    async with state.lock:
                        entry = state.entries.pop(gid, None)
                        task_handle = state.tasks.pop(gid, None)
                        if entry is None:
                            return  # Cancelled externally during pivot.
                        # Re-key the entry under the new GID and reset progress.
                        entry["gid"] = new_gid
                        entry["status"] = "pending"
                        entry["filename"] = "⏳ Fetching metadata…"
                        entry["progress_pct"] = 0.0
                        entry["speed"] = 0.0
                        entry["downloaded_bytes"] = 0.0
                        entry["total_bytes"] = 0.0
                        entry["started_at"] = 0.0
                        entry["bt_seeders"] = 0
                        entry["bt_leechers"] = 0
                        entry["error_msg"] = ""
                        entry["panel_ready"] = False  # Re-hide until real name resolves.
                        state.entries[new_gid] = entry
                        if task_handle is not None:
                            state.tasks[new_gid] = task_handle
                        state.last_edit = 0.0
                        await refresh_status_message(client, chat_id, state)
                    gid = new_gid
                    # Reset stall timer and panel flag — the new GID starts fresh.
                    _last_progress_time = time.time()
                    _prev_completed = 0
                    _panel_shown = False
                    await asyncio.sleep(STATUS_POLL_INTERVAL_SECONDS)
                    continue
                break

            await asyncio.sleep(STATUS_POLL_INTERVAL_SECONDS)

        # --- Post-download handling ---
        async with state.lock:
            if state.entries.get(gid) is None:
                return

        if aria2_status in {"complete", "seeding"}:
            result_path = await dirpath_from_aria2(status)
            is_dir = False
            if result_path is not None:
                is_dir = await asyncio.to_thread(os.path.isdir, result_path)
                path_exists = is_dir or await file_exists(result_path)
            else:
                path_exists = False
            if result_path is not None and path_exists:
                _cmd_msg_id: int | None = None

                async with state.lock:
                    _cmd_entry = state.entries.get(gid)
                    if _cmd_entry is not None:
                        _cmd_msg_id = _cmd_entry["command_message_id"]

                if not is_dir and await is_html_file(Path(result_path)):
                    # The link served an HTML page (error/challenge/landing
                    # page) instead of a file. Delete it and tell the user
                    # with a persistent message — the panel entry alone is
                    # cleaned up right after and would vanish unexplained.
                    await cleanup_file(result_path, logger)
                    logger.info(
                        "command=download aborted gid=%s path=%s url=%s "
                        "user_id=%d chat_id=%d reason=html_content",
                        gid,
                        result_path,
                        _entry_url,
                        _entry_user_id,
                        chat_id,
                    )
                    # No panel update here: cleanup deletes the panel right
                    # after, so it would only flash for a split second.
                    abort_text = (
                        "❌ **Download aborted:** the link returned an HTML page, "
                        "not a file. The downloaded HTML file was deleted."
                    )
                    try:
                        await client.send_message(
                            chat_id,
                            abort_text,
                            reply_parameters=(
                                ReplyParameters(message_id=_cmd_msg_id)
                                if _cmd_msg_id is not None
                                else None
                            ),
                        )
                    except Exception:
                        await client.send_message(chat_id, abort_text)
                else:
                    _download_succeeded = True
                    rel_path = os.path.relpath(result_path)
                    if is_dir:
                        file_count = len(status.get("files", []))
                        completion_text = (
                            f"✅ **Downloaded:** `{rel_path}/` — {file_count} file(s)"
                        )
                    else:
                        completion_text = f"✅ **Downloaded:** `{rel_path}`"
                    logger.info(
                        "command=download complete gid=%s path=%s url=%s user_id=%d chat_id=%d",
                        gid,
                        rel_path,
                        _entry_url,
                        _entry_user_id,
                        chat_id,
                    )
                    try:
                        await client.send_message(
                            chat_id,
                            completion_text,
                            reply_parameters=(
                                ReplyParameters(message_id=_cmd_msg_id)
                                if _cmd_msg_id is not None
                                else None
                            ),
                        )
                    except Exception:
                        await client.send_message(
                            chat_id,
                            completion_text,
                        )
            else:
                async with state.lock:
                    if gid in state.entries:
                        state.entries[gid]["status"] = "error"
                        state.entries[gid]["error_msg"] = "File not found after download"
                        state.entries[gid]["panel_ready"] = True  # Show the error.
                    state.last_edit = 0.0
                    await refresh_status_message(
                        client, chat_id, state, reply_to_message_id=_cmd_msg_id_for_panel
                    )

    except asyncio.CancelledError:
        logger.info(
            "command=download cancelled gid=%s url=%s user_id=%d chat_id=%d",
            gid,
            _entry_url,
            _entry_user_id,
            chat_id,
        )
        async with state.lock:
            if gid in state.entries:
                state.entries[gid]["status"] = "cancelled"
            await refresh_status_message(
                client, chat_id, state, reply_to_message_id=_cmd_msg_id_for_panel
            )
        if not _download_succeeded:
            try:
                await remove_download(gid)
            except Exception:
                pass

    except Exception as exc:
        logger.error(
            "command=download error gid=%s url=%s user_id=%d chat_id=%d error=%s",
            gid,
            _entry_url,
            _entry_user_id,
            chat_id,
            exc,
            exc_info=True,
        )
        async with state.lock:
            if gid in state.entries:
                state.entries[gid]["status"] = "error"
                state.entries[gid]["error_msg"] = str(exc)[:100]
                state.entries[gid]["panel_ready"] = True  # Ensure unexpected errors are visible.
            await refresh_status_message(
                client, chat_id, state, reply_to_message_id=_cmd_msg_id_for_panel
            )

    finally:
        # Preserve successfully downloaded files so the user can /upload them.
        # Only cleanup partial downloads from error or cancellation.
        if not _download_succeeded:
            if file_path is None:
                try:
                    final_status = await tell_status(gid)
                    file_path = await filepath_from_aria2(final_status)
                except Exception:
                    pass
            if file_path and await file_exists(file_path):
                await cleanup_file(file_path, logger)

        await cleanup_download_status_entry(
            client,
            chat_id,
            state,
            entry_id=gid,
        )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@command(
    "download",
    category="Media",
    description=(
        "Download a file via aria2c. Supports HTTP/HTTPS URLs, magnet links, "
        ".torrent file URLs, and .torrent file attachments. "
        "Use /upload to send the result to Telegram or Google Drive."
    ),
    plugin="download",
    usage="<url|magnet:|torrent-url|.torrent attachment>",
    aliases=["dl"],
)
async def download_command(client: Client, message: SafeMessage) -> None:
    """Starts an aria2c download from a URL, magnet link, torrent URL, or .torrent attachment.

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
            "❌ **aria2c is not installed.** The `/download` command is unavailable."
        )
        return

    if not message.from_user:
        await message.reply_text("❌ Unable to determine your user identity for this request.")
        return

    chat_id = message.chat_id
    user_id = message.from_user.id

    _USAGE = (
        "**Usage:** `/download <url|magnet-link|torrent-url>`\n\n"
        "**Supported inputs:**\n"
        "• `/download https://example.com/file.zip`\n"
        "• `/download magnet:?xt=urn:btih:...`\n"
        "• `/download https://example.com/file.torrent`\n"
        "• Send a `.torrent` file with `/download` as caption\n"
        "• Reply to a `.torrent` file with `/download`\n\n"
        "Use /upload to send the downloaded file to Telegram or Google Drive."
    )

    # --- Phase 1: Detect input type (no I/O) ---
    input_kind: str = ""  # "url" | "magnet" | "torrent_url" | "replied_doc" | "attached_doc"
    replied = message.reply_to_message
    replied_doc = replied.document if replied is not None else None
    replied_doc_name = (replied_doc.file_name or "") if replied_doc is not None else ""

    if (
        replied is not None
        and replied_doc is not None
        and replied_doc_name.lower().endswith(".torrent")
    ):
        input_kind = "replied_doc"
    elif message.document is not None:
        doc_name = message.document.file_name or ""
        if not doc_name.lower().endswith(".torrent"):
            await message.reply_text(
                "❌ **Invalid attachment.** Only `.torrent` files are supported."
            )
            return
        input_kind = "attached_doc"
    elif len(message.command) >= 2:
        arg = message.command[1]
        if is_magnet(arg):
            input_kind = "magnet"
        elif is_torrent_url(arg):
            input_kind = "torrent_url"
        elif validate_url(arg):
            input_kind = "url"
        else:
            await message.reply_text(
                "❌ **Invalid input.** Could not recognise the provided argument.\n\n" + _USAGE
            )
            return
    else:
        await message.reply_text(_USAGE)
        return

    # --- Phase 2: Single health check gate ---
    if not await health_check():
        await message.reply_text(
            "❌ **aria2c daemon is unresponsive and could not be restarted.**"
            " Please try again later."
        )
        return

    # --- Phase 3: Process the validated input ---
    gid: str | None = None
    initial_name: str = "Fetching metadata…"
    source_url: str = ""
    tmp_torrent: str | None = None

    try:
        if input_kind == "url":
            url_arg = message.command[1]
            generator = match_generator(url_arg)
            resolve_notice: SafeMessage | None = None
            if generator is not None:
                resolve_notice = await message.reply_text(
                    f"🔗 **Direct link detected** via `{generator.name}`"
                    " — generating direct link…"
                )
            resolved = await resolve_direct_link(url_arg, generator=generator)
            gid = await add_uri(
                resolved["direct_url"],
                headers=resolved["headers"],
                out=resolved["filename"],
            )
            parsed = urllib.parse.urlparse(resolved["direct_url"])
            initial_name = (
                resolved["filename"]
                or os.path.basename(parsed.path)
                or os.path.basename(urllib.parse.urlparse(url_arg).path)
                or "download"
            )
            source_url = url_arg
            if resolve_notice is not None:
                if resolved["generator"] is None:
                    await resolve_notice.edit_text(
                        "⚠️ Could not generate a direct link — trying the original URL."
                    )
                else:
                    await resolve_notice.edit_text("✅ Direct link generated — downloading…")

        elif input_kind == "magnet":
            mag_arg = message.command[1]
            gid = await add_magnet(mag_arg)
            source_url = mag_arg

        elif input_kind == "torrent_url":
            turl_arg = message.command[1]
            try:
                tmp_torrent = await download_torrent_file(turl_arg)
            except (aiohttp.ClientError, ValueError) as exc:
                await message.reply_text(f"❌ **Failed to download .torrent file:**\n`{exc}`")
                return
            gid = await add_torrent(tmp_torrent)
            parsed = urllib.parse.urlparse(turl_arg)
            basename = os.path.basename(parsed.path)
            initial_name = os.path.splitext(basename)[0] if basename else "Fetching metadata…"
            source_url = turl_arg

        elif input_kind == "replied_doc":
            fd, tmp_torrent = await asyncio.to_thread(tempfile.mkstemp, suffix=".torrent")
            await asyncio.to_thread(os.close, fd)
            downloaded_path = await replied.download(file_name=tmp_torrent)  # type: ignore[union-attr]
            if not downloaded_path or not await file_exists(downloaded_path):
                await message.reply_text("❌ Failed to download the replied `.torrent` file.")
                return
            gid = await add_torrent(downloaded_path)
            initial_name = os.path.splitext(replied_doc_name)[0] or "Fetching metadata…"
            source_url = f"attachment:{replied_doc_name}"

        elif input_kind == "attached_doc":
            doc_name = message.document.file_name or ""  # type: ignore[union-attr]
            fd, tmp_torrent = await asyncio.to_thread(tempfile.mkstemp, suffix=".torrent")
            await asyncio.to_thread(os.close, fd)
            downloaded_path = await message.download(file_name=tmp_torrent)
            if not downloaded_path or not await file_exists(downloaded_path):
                await message.reply_text("❌ Failed to download the attached .torrent file.")
                return
            gid = await add_torrent(downloaded_path)
            initial_name = os.path.splitext(doc_name)[0] or "Fetching metadata…"
            source_url = f"attachment:{doc_name}"

    except Exception as exc:
        logger.error("aria2 add failed: %s", exc, exc_info=True)
        await message.reply_text(f"❌ **Failed to add download:**\n`{exc}`")
        return

    finally:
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
        "panel_ready": False,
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

    state.tasks[gid] = asyncio.create_task(_monitor_download(client, chat_id, gid))
    logger.info(
        "command=download queued gid=%s source=%s user_id=%d chat_id=%d msg_id=%d filename=%s",
        gid,
        source_url,
        user_id,
        chat_id,
        message.id,
        initial_name,
    )


async def _reap_task(task: asyncio.Task[None]) -> None:
    """Awaits a cancelled task and suppresses all exceptions.

    Used as a fire-and-forget wrapper so the monitor task's ``finally``
    block runs to completion without blocking the caller.

    Args:
        task: The already-cancelled ``asyncio.Task`` to await.

    Returns:
        None
    """
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


@command(
    "cancel",
    category="Media",
    description="Cancel an active download, upload, or ytdl job. Use /cancel <id> or /cancel all",
    plugin="download",
    usage="<id|all>",
)
async def cancel_command(client: Client, message: SafeMessage) -> None:
    """Cancels one or all active aria2c downloads or generic media jobs.

    Accepts a full or partial GID / short operation ID (prefix match) or the
    keyword ``all`` to cancel every active operation the user owns. Admins may
    cancel any operation in the chat.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    if len(message.command) < 2:
        await message.reply_text(
            "**Usage:** `/cancel <id>` or `/cancel all`\n\n"
            "The ID is shown in the download, upload, or ytdl status message.",
        )
        return

    chat_id = message.chat_id
    state = get_chat_state(chat_id)
    user_id = message.from_user.id if message.from_user else 0
    is_admin = user_id in ADMIN_IDS
    arg = message.command[1]

    # --- /cancel all ---
    if arg.lower() == "all":
        await _cancel_all(client, message, chat_id, state, user_id, is_admin)
        return

    full_gid_dl: str = ""
    entry_status: str = ""
    generic_match_id: str = ""
    generic_match_kind: str = ""
    generic_task: asyncio.Task[None] | None = None
    generic_cancel_event: asyncio.Event | None = None
    async with state.lock:
        download_matches = [
            (full_gid, entry)
            for full_gid, entry in state.entries.items()
            if full_gid.startswith(arg)
        ]
        generic_matches = [
            (operation_id, operation)
            for operation_id, operation in state.generic_tasks.items()
            if not operation.task.done() and operation_id.startswith(arg)
        ]

        total_matches = len(download_matches) + len(generic_matches)
        if total_matches > 1:
            lines = [
                *[
                    f"• `{gid[:8]}` — download — {entry['filename']}"
                    for gid, entry in download_matches
                ],
                *[
                    f"• `{operation_id}` — {operation.kind}"
                    for operation_id, operation in generic_matches
                ],
            ]
            match_text = "\n".join(lines)
            await message.reply_text(
                f"⚠️ ID `{arg}` matches **{total_matches}** active operations."
                f" Please be more specific:\n\n{match_text}"
            )
            return

        if download_matches:
            full_gid_dl, entry = download_matches[0]
            if entry["user_id"] != user_id and not is_admin:
                await message.reply_text("❌ You can only cancel your own downloads.")
                return
            entry_status = entry["status"]
        elif generic_matches:
            generic_match_id, generic_entry = generic_matches[0]
            if generic_entry.user_id != user_id and not is_admin:
                await message.reply_text("❌ You can only cancel your own operations.")
                return
            generic_match_kind = generic_entry.kind
            generic_task = generic_entry.task
            generic_cancel_event = generic_entry.cancel_event

    if download_matches:
        # Only call remove_download while aria2c is still processing the GID.
        # Once the download is complete, the GID is finalised and RPC removal
        # would return an error.
        if entry_status != "complete" and is_available():
            try:
                await remove_download(full_gid_dl)
            except Exception as exc:
                await message.reply_text(f"❌ **Failed to cancel download:**\n`{exc}`")
                return

        # Reply immediately — user sees confirmation without waiting for cleanup.
        await message.reply_text(f"🚫 Download `{full_gid_dl[:8]}` cancelled.")
        logger.info(
            "command=cancel gid=%s user_id=%d chat_id=%d kind=download",
            full_gid_dl,
            user_id,
            chat_id,
        )

        # Fire-and-forget task teardown so the monitor's finally block still runs.
        dl_task = state.tasks.get(full_gid_dl)
        if dl_task is not None and not dl_task.done():
            dl_task.cancel()
            asyncio.create_task(_reap_task(dl_task))
        else:
            # No live task: update state directly (fast path).
            async with state.lock:
                if full_gid_dl in state.entries:
                    state.entries[full_gid_dl]["status"] = "cancelled"
            await refresh_chat_status_panel(client, chat_id, state, force=True)
        return

    if generic_task is None:
        await message.reply_text(
            f"❌ No active download, upload, or ytdl job with ID `{arg}` in this chat."
        )
        return

    if generic_cancel_event is not None:
        generic_cancel_event.set()
    if not generic_task.done():
        generic_task.cancel()
        asyncio.create_task(_reap_task(generic_task))
        kind_label = "Upload" if generic_match_kind == "upload" else "YTDL"
        logger.info(
            "command=cancel id=%s user_id=%d chat_id=%d kind=%s",
            generic_match_id,
            user_id,
            chat_id,
            generic_match_kind,
        )
        await message.reply_text(f"🚫 {kind_label} `{generic_match_id}` cancelled.")
        return

    kind_label = "Upload" if generic_match_kind == "upload" else "YTDL"
    await message.reply_text(f"❌ {kind_label} `{generic_match_id}` is no longer active.")


async def _cancel_all(
    client: Client,
    message: SafeMessage,
    chat_id: int,
    state: ChatDownloadState,
    user_id: int,
    is_admin: bool,
) -> None:
    """Cancels all active operations in a chat owned by the user (or all if admin).

    Args:
        client: Active bot client.
        message: Incoming command message.
        chat_id: Target chat identifier.
        state: Per-chat download state.
        user_id: ID of the requesting user.
        is_admin: Whether the user is a bot admin.

    Returns:
        None
    """
    async with state.lock:
        download_targets = [
            gid for gid, entry in state.entries.items() if is_admin or entry["user_id"] == user_id
        ]
        generic_targets = [
            (operation_id, operation)
            for operation_id, operation in state.generic_tasks.items()
            if not operation.task.done() and (is_admin or operation.user_id == user_id)
        ]

    if not download_targets and not generic_targets:
        await message.reply_text("ℹ️ No active operations to cancel.")
        return

    cancelled_gids: list[str] = []
    if download_targets and is_available():
        rpc_results = await asyncio.gather(
            *[remove_download(gid) for gid in download_targets],
            return_exceptions=True,
        )
        for gid, result in zip(download_targets, rpc_results, strict=False):
            if isinstance(result, BaseException):
                logger.warning("Failed to cancel GID %s via RPC: %s", gid, result)
            else:
                cancelled_gids.append(gid)
    else:
        cancelled_gids = list(download_targets)

    cancelled_generic = 0
    for _, operation in generic_targets:
        if operation.cancel_event is not None:
            operation.cancel_event.set()
        operation.task.cancel()
        asyncio.create_task(_reap_task(operation.task))
        cancelled_generic += 1

    total_cancelled = len(cancelled_gids) + cancelled_generic
    if total_cancelled == 0:
        await message.reply_text("❌ No active operations could be cancelled.")
        return

    logger.info(
        "command=cancel_all user_id=%d chat_id=%d is_admin=%s downloads=%d generic=%d",
        user_id,
        chat_id,
        is_admin,
        len(cancelled_gids),
        cancelled_generic,
    )
    await message.reply_text(f"🚫 Cancelled {total_cancelled} operation(s).")

    # Fire-and-forget task teardown for GIDs with a live monitor task.
    live_tasks: list[asyncio.Task[None]] = []
    no_task_gids: list[str] = []
    for gid in cancelled_gids:
        task = state.tasks.get(gid)
        if task is not None and not task.done():
            task.cancel()
            live_tasks.append(task)
        else:
            no_task_gids.append(gid)

    for task in live_tasks:
        asyncio.create_task(_reap_task(task))

    # Update state for GIDs whose monitor task is already gone.
    if no_task_gids:
        async with state.lock:
            for gid in no_task_gids:
                if gid in state.entries:
                    state.entries[gid]["status"] = "cancelled"
        await refresh_chat_status_panel(client, chat_id, state, force=True)

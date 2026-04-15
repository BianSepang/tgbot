"""Download and cancel command handlers backed by aria2c RPC."""

import asyncio
import logging
import os
import time
import urllib.parse

from pyrogram import Client

from core.config import ADMIN_IDS
from core.handler import command
from core.message import SafeMessage
from utils.aria2_client import (
    ChatDownloadState,
    DownloadEntry,
    add_uri,
    bt_name_from_aria2,
    dirpath_from_aria2,
    filename_from_aria2,
    filepath_from_aria2,
    get_chat_state,
    health_check,
    is_available,
    remove_download,
    tell_status,
)
from utils.download_upload import (
    StatusEntry,
    build_panel_text,
    cleanup_file,
)
from utils.fileio import file_exists
from utils.ytdl_utils import validate_url

logger = logging.getLogger(__name__)

STATUS_POLL_INTERVAL_SECONDS: float = 3.0
STATUS_EDIT_INTERVAL_SECONDS: float = 5.0
_PANEL_HEADER: str = "📋 **Downloads**"


def _entry_to_status(entry: DownloadEntry) -> StatusEntry:
    """Converts a ``DownloadEntry`` to a generic ``StatusEntry`` for panel rendering.

    Args:
        entry: aria2c download entry containing current progress data.

    Returns:
        A ``StatusEntry`` populated from the download entry fields.
    """
    started = entry["started_at"]
    elapsed = time.time() - started if started > 0 else 0.0
    total = entry["total_bytes"]
    downloaded = entry["downloaded_bytes"]
    speed = entry["speed"]
    eta = (total - downloaded) / speed if speed > 0 and total > downloaded else 0.0
    return StatusEntry(
        id=entry["gid"][:8],
        filename=entry["filename"],
        status=entry["status"],
        progress_pct=entry["progress_pct"],
        current_bytes=downloaded,
        total_bytes=total,
        speed=speed,
        eta=eta,
        elapsed=elapsed,
        error_msg=entry["error_msg"],
        bt_seeders=entry["bt_seeders"],
        bt_leechers=entry["bt_leechers"],
    )


async def _refresh_status_message(
    client: Client,
    chat_id: int,
    state: ChatDownloadState,
    reply_to_message_id: int | None = None,
) -> None:
    """Rebuilds and edits the consolidated status message for a chat.

    Rate-limits edits to one every ``STATUS_EDIT_INTERVAL_SECONDS``.
    Creates a new status message when the previous one is missing.

    Must be called while ``state.lock`` is held by the caller.

    Args:
        client: Active bot client.
        chat_id: Target chat identifier.
        state: Per-chat download state.
        reply_to_message_id: When set, the new status message is sent as a
            reply to this message ID.  Only used when creating a fresh
            status message (``state.status_message is None``).

    Returns:
        None
    """
    now = time.time()
    if now - state.last_edit < STATUS_EDIT_INTERVAL_SECONDS:
        return

    entries = [_entry_to_status(e) for e in state.entries.values()]
    text = build_panel_text(entries, _PANEL_HEADER)
    if state.status_message is not None:
        await state.status_message.edit_text(text)
    else:
        state.status_message = SafeMessage(
            await client.send_message(
                chat_id,
                text,
                reply_to_message_id=reply_to_message_id,  # pyright: ignore[reportArgumentType]
            )
        )
    state.last_edit = now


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

                # Populate BT peer counts (0 for non-BT downloads).
                num_seeders_raw = status.get("numSeeders", "")
                connections_raw = status.get("connections", "")
                if num_seeders_raw or connections_raw:
                    s = int(num_seeders_raw) if num_seeders_raw else 0
                    c = int(connections_raw) if connections_raw else 0
                    entry["bt_seeders"] = s
                    entry["bt_leechers"] = max(0, c - s)

                total = int(status.get("totalLength", 0))
                completed = int(status.get("completedLength", 0))
                speed = int(status.get("downloadSpeed", 0))
                pct = (completed * 100.0 / total) if total > 0 else 0.0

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
                        entry["status"] = "complete"
                        entry["progress_pct"] = 100.0
                    case "error":
                        err_msg = (
                            str(status.get("errorMessage", ""))
                            or f"error code {status.get('errorCode', '?')}"
                        )
                        entry["status"] = "error"
                        entry["error_msg"] = err_msg
                    case "removed":
                        entry["status"] = "cancelled"

                await _refresh_status_message(client, chat_id, state)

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
                        state.entries[new_gid] = entry
                        if task_handle is not None:
                            state.tasks[new_gid] = task_handle
                        state.last_edit = 0.0
                        await _refresh_status_message(client, chat_id, state)
                    gid = new_gid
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
            if result_path is not None:
                is_dir = await asyncio.to_thread(os.path.isdir, result_path)
                path_exists = is_dir or await file_exists(result_path)
            else:
                path_exists = False
            if result_path is not None and path_exists:
                _download_succeeded = True
                _cmd_msg_id: int | None = None

                async with state.lock:
                    state.last_edit = 0.0  # Force immediate final render.
                    await _refresh_status_message(client, chat_id, state)
                    _cmd_entry = state.entries.get(gid)
                    if _cmd_entry is not None:
                        _cmd_msg_id = _cmd_entry["command_message_id"]

                rel_path = os.path.relpath(result_path)
                is_dir = await asyncio.to_thread(os.path.isdir, result_path)
                if is_dir:
                    file_count = len(status.get("files", []))
                    completion_text = f"✅ **Downloaded:** `{rel_path}/` — {file_count} file(s)"
                else:
                    completion_text = f"✅ **Downloaded:** `{rel_path}`"
                try:
                    await client.send_message(
                        chat_id,
                        completion_text,
                        reply_to_message_id=_cmd_msg_id,  # pyright: ignore[reportArgumentType]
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
                    state.last_edit = 0.0
                    await _refresh_status_message(client, chat_id, state)

    except asyncio.CancelledError:
        async with state.lock:
            if gid in state.entries:
                state.entries[gid]["status"] = "cancelled"
            await _refresh_status_message(client, chat_id, state)
        if not _download_succeeded:
            try:
                await remove_download(gid)
            except Exception:
                pass

    except Exception as exc:
        logger.error("[%s] monitor error: %s", gid, exc, exc_info=True)
        async with state.lock:
            if gid in state.entries:
                state.entries[gid]["status"] = "error"
                state.entries[gid]["error_msg"] = str(exc)[:100]
            await _refresh_status_message(client, chat_id, state)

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

        # Remove finished entry and task handle; if last, finalize the panel.
        final_msg: SafeMessage | None = None
        async with state.lock:
            state.entries.pop(gid, None)
            state.tasks.pop(gid, None)
            if state.entries:
                # Force an immediate edit so the list reflects the removal.
                state.last_edit = 0.0
                try:
                    await _refresh_status_message(client, chat_id, state)
                except ConnectionError:
                    pass
            elif state.status_message is not None:
                final_msg = state.status_message
                state.status_message = None
                try:
                    await final_msg.edit_text(
                        f"{_PANEL_HEADER} — all downloads finished.",
                    )
                except ConnectionError:
                    final_msg = None  # Skip the deferred delete below.

        if final_msg is not None:
            try:
                await asyncio.sleep(5.0)
                await final_msg.delete()
            except (ConnectionError, asyncio.CancelledError):
                pass


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@command(
    "download",
    category="Media",
    description=(
        "Download a file via aria2c to the configured download directory. "
        "Use /upload to send it to Telegram or Google Drive afterwards."
    ),
    plugin="download",
    usage="<url>",
    aliases=["dl"],
)
async def download_command(client: Client, message: SafeMessage) -> None:
    """Starts an aria2c download for the given URL.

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

    if len(message.command) < 2:
        await message.reply_text(
            "**Usage:** `/download <url>`\n\n"
            "**Example:**\n"
            "• `/download https://example.com/file.zip`",
        )
        return

    url = message.command[1]
    if not validate_url(url):
        await message.reply_text("❌ **Invalid URL.** Only public HTTP/HTTPS URLs are supported.")
        return

    if not message.from_user:
        await message.reply_text("❌ Unable to determine your user identity for this request.")
        return

    chat_id = message.chat.id
    user_id = message.from_user.id

    if not await health_check():
        await message.reply_text(
            "❌ **aria2c daemon is unresponsive and could not be restarted.**"
            " Please try again later."
        )
        return

    try:
        gid = await add_uri(url)
    except Exception as exc:
        logger.error("aria2.addUri failed: %s", exc, exc_info=True)
        await message.reply_text(f"❌ **Failed to add download:**\n`{exc}`")
        return

    # Derive an initial filename from the URL.
    parsed = urllib.parse.urlparse(url)
    initial_name = os.path.basename(parsed.path) or "download"

    entry: DownloadEntry = {
        "gid": gid,
        "url": url,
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
        # Delete the existing status message so the new one becomes a reply
        # to the /download command, keeping the status anchored to the request.
        if state.status_message is not None:
            try:
                await state.status_message.delete()
            except Exception:
                pass
            state.status_message = None
        # Force immediate send for the new addition.
        state.last_edit = 0.0
        await _refresh_status_message(
            client,
            chat_id,
            state,
            reply_to_message_id=message.id,
        )

    # Spawn a per-GID monitoring task and store the handle for cancellation.
    state.tasks[gid] = asyncio.create_task(_monitor_download(client, chat_id, gid))
    logger.info(
        "Download queued: gid=%s url=%s user=%d chat=%d",
        gid,
        url,
        user_id,
        chat_id,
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
    description="Cancel an active download or upload. Use /cancel <id> or /cancel all",
    plugin="download",
    usage="<id|all>",
)
async def cancel_command(client: Client, message: SafeMessage) -> None:
    """Cancels one or all active aria2c downloads or /upload operations.

    Accepts a full or partial GID / upload ID (prefix match) or the keyword
    ``all`` to cancel every download the user owns.  Admins may cancel any
    download.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    if not is_available():
        await message.reply_text(
            "❌ **aria2c is not installed.** The `/cancel` command is unavailable."
        )
        return

    if len(message.command) < 2:
        await message.reply_text(
            "**Usage:** `/cancel <id>` or `/cancel all`\n\n"
            "The ID is shown in the download or upload status message.",
        )
        return

    chat_id = message.chat.id
    state = get_chat_state(chat_id)
    user_id = message.from_user.id if message.from_user else 0
    is_admin = user_id in ADMIN_IDS
    arg = message.command[1]

    # --- /cancel all ---
    if arg.lower() == "all":
        await _cancel_all(client, message, chat_id, state, user_id, is_admin)
        return

    # --- /cancel <gid> (prefix match against aria2 downloads) ---
    full_gid_dl: str = ""
    entry_status: str = ""
    async with state.lock:
        matches = [
            (full_gid, entry)
            for full_gid, entry in state.entries.items()
            if full_gid.startswith(arg)
        ]

        if len(matches) > 1:
            lines = "\n".join(f"• `{g[:8]}` — {e['filename']}" for g, e in matches)
            await message.reply_text(
                f"⚠️ GID `{arg}` matches **{len(matches)}** downloads."
                f" Please be more specific:\n\n{lines}"
            )
            return

        if matches:
            full_gid_dl, entry = matches[0]
            if entry["user_id"] != user_id and not is_admin:
                await message.reply_text("❌ You can only cancel your own downloads.")
                return
            entry_status = entry["status"]

    if matches:
        # Only call remove_download while aria2c is still processing the GID.
        # Once the download is complete, the GID is finalised and RPC removal
        # would return an error.
        if entry_status != "complete":
            try:
                await remove_download(full_gid_dl)
            except Exception as exc:
                await message.reply_text(f"❌ **Failed to cancel download:**\n`{exc}`")
                return

        # Reply immediately — user sees confirmation without waiting for cleanup.
        await message.reply_text(f"🚫 Download `{full_gid_dl[:8]}` cancelled.")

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
                state.last_edit = 0.0
                await _refresh_status_message(client, chat_id, state)
        return

    # --- /cancel <upload_id> (prefix match against active /upload operations) ---
    from plugins.upload import cancel_upload, get_active_upload_ids

    upload_ids = get_active_upload_ids(chat_id)
    upload_matches = [uid for uid in upload_ids if uid.startswith(arg)]

    if not upload_matches:
        await message.reply_text(f"❌ No active download or upload with ID `{arg}` in this chat.")
        return

    if len(upload_matches) > 1:
        ul_lines = "\n".join(f"• `{uid}`" for uid in upload_matches)
        await message.reply_text(
            f"⚠️ ID `{arg}` matches **{len(upload_matches)}** uploads."
            f" Be more specific:\n\n{ul_lines}"
        )
        return

    upload_id = upload_matches[0]
    cancelled = await cancel_upload(chat_id, upload_id)
    if cancelled:
        await message.reply_text(f"🚫 Upload `{upload_id}` cancelled.")
    else:
        await message.reply_text(f"❌ Upload `{upload_id}` is no longer active.")


async def _cancel_all(
    client: Client,
    message: SafeMessage,
    chat_id: int,
    state: ChatDownloadState,
    user_id: int,
    is_admin: bool,
) -> None:
    """Cancels all downloads in a chat owned by the user (or all if admin).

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
        targets = [
            gid for gid, entry in state.entries.items() if is_admin or entry["user_id"] == user_id
        ]

    if not targets:
        await message.reply_text("ℹ️ No active downloads to cancel.")
        return

    # Cancel all GIDs via aria2c RPC concurrently.
    rpc_results = await asyncio.gather(
        *[remove_download(gid) for gid in targets],
        return_exceptions=True,
    )

    cancelled_gids: list[str] = []
    for gid, result in zip(targets, rpc_results, strict=False):
        if isinstance(result, BaseException):
            logger.warning("Failed to cancel GID %s via RPC: %s", gid, result)
        else:
            cancelled_gids.append(gid)

    if not cancelled_gids:
        errors = ", ".join(str(r) for r in rpc_results if isinstance(r, BaseException))
        await message.reply_text(f"❌ **Failed to cancel all downloads:**\n`{errors}`")
        return

    # Reply immediately with the count of successfully cancelled downloads.
    await message.reply_text(f"🚫 Cancelled {len(cancelled_gids)} download(s).")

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
            state.last_edit = 0.0
            await _refresh_status_message(client, chat_id, state)

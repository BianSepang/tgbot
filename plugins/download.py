"""Download and cancel command handlers backed by aria2c RPC."""

import asyncio
import logging
import os
import time

import aiofiles.os
import urllib.parse

from pyrogram import Client
from pyrogram.types import (
    Message,
)

from core.config import ADMIN_IDS
from core.handler import command
from utils.aria2_client import (
    Aria2Status,
    ChatDownloadState,
    DownloadEntry,
    add_uri,
    build_status_text,
    get_chat_state,
    health_check,
    is_available,
    remove_download,
    tell_status,
)
from utils.download_upload import (
    cleanup_file,
    safe_edit_status_message,
)
from utils.ytdl_utils import validate_url

logger = logging.getLogger(__name__)

STATUS_POLL_INTERVAL_SECONDS: float = 3.0
STATUS_EDIT_INTERVAL_SECONDS: float = 5.0

os.makedirs("downloads", exist_ok=True)


def _filename_from_aria2(status: Aria2Status) -> str:
    """Extracts the download filename from an aria2c status response.

    Falls back to parsing the first URI when no local path is available yet.

    Args:
        status: ``Aria2Status`` dict returned by ``tell_status``.

    Returns:
        A human-readable filename string.
    """
    files = status.get("files")
    if isinstance(files, list) and files:
        first = files[0]
        if isinstance(first, dict):
            path = first.get("path")
            if isinstance(path, str) and path:
                return os.path.basename(path)
            # File not allocated yet — try the URI.
            uris = first.get("uris")
            if isinstance(uris, list) and uris:
                uri_entry = uris[0]
                if isinstance(uri_entry, dict):
                    uri = uri_entry.get("uri")
                    if isinstance(uri, str):
                        parsed = urllib.parse.urlparse(uri)
                        return os.path.basename(parsed.path) or "download"
    return "download"


async def _filepath_from_aria2(status: Aria2Status) -> str | None:
    """Extracts the absolute file path from an aria2c status response.

    Args:
        status: ``Aria2Status`` dict returned by ``tell_status``.

    Returns:
        Absolute file path string, or ``None`` when unavailable.
    """
    files = status.get("files")
    if isinstance(files, list) and files:
        first = files[0]
        if isinstance(first, dict):
            path = first.get("path")
            if isinstance(path, str) and path and await aiofiles.os.path.exists(path):
                return path
    return None


async def _refresh_status_message(
    client: Client,
    chat_id: int,
    state: ChatDownloadState,
    reply_to_message_id: int | None = None,
) -> None:
    """Rebuilds and edits the consolidated status message for a chat.

    Rate-limits edits to one every ``STATUS_EDIT_INTERVAL_SECONDS``.
    Creates a new status message when the previous one is missing.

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

    text = build_status_text(state)
    if state.status_message is not None:
        await safe_edit_status_message(state.status_message, text)
    else:
        state.status_message = await client.send_message(
            chat_id,
            text,
            reply_to_message_id=reply_to_message_id,  # pyright: ignore[reportArgumentType]
        )
    state.last_edit = now


async def _monitor_download(
    client: Client,
    chat_id: int,
    gid: str,
) -> None:
    """Polls aria2c for a single download and drives its lifecycle.

    Updates the ``DownloadEntry`` in the chat state, refreshes the
    consolidated status message, and uploads the completed file to Telegram.

    Args:
        client: Active bot client.
        chat_id: Chat where the download was requested.
        gid: aria2c download GID.

    Returns:
        None
    """
    state = get_chat_state(chat_id)
    file_path: str | None = None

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
                new_name = _filename_from_aria2(status)
                if new_name and new_name != "download":
                    entry["filename"] = new_name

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
                    case "complete":
                        entry["status"] = "uploading"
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
            if aria2_status in {"complete", "error", "removed"}:
                break

            await asyncio.sleep(STATUS_POLL_INTERVAL_SECONDS)

        # --- Post-download handling ---
        async with state.lock:
            entry = state.entries.get(gid)
            if entry is None:
                return

        if aria2_status == "complete":
            file_path = await _filepath_from_aria2(status)
            if file_path and await aiofiles.os.path.exists(file_path):
                async with state.lock:
                    if gid in state.entries:
                        state.entries[gid]["status"] = "uploading"
                    await _refresh_status_message(client, chat_id, state)

                _upload_start = time.time()
                _upload_tracker = {"last_bytes": 0, "last_tick": _upload_start}

                async def _on_upload_progress(
                    current: int,
                    total: int,
                ) -> None:
                    now = time.time()
                    tick_delta = now - _upload_tracker["last_tick"]
                    if tick_delta > 0:
                        speed = (current - _upload_tracker["last_bytes"]) / tick_delta
                    else:
                        speed = 0.0

                    # Force immediate refresh on the first real tick.
                    first_tick = _upload_tracker["last_bytes"] == 0 and current > 0

                    _upload_tracker["last_bytes"] = current
                    _upload_tracker["last_tick"] = now

                    elapsed = now - _upload_start
                    pct = (current * 100.0 / total) if total > 0 else 0.0
                    remaining = total - current
                    eta = remaining / speed if speed > 0 else 0.0

                    async with state.lock:
                        entry = state.entries.get(gid)
                        if entry is None:
                            return
                        entry["upload_pct"] = pct
                        entry["upload_speed"] = speed
                        entry["upload_elapsed"] = elapsed
                        entry["upload_eta"] = eta
                        entry["upload_current_bytes"] = float(current)
                        if first_tick:
                            state.last_edit = 0.0
                        await _refresh_status_message(
                            client,
                            chat_id,
                            state,
                        )

                safe_name = os.path.basename(file_path).replace("/", "_")

                # Read the originating command message ID before the upload
                # so we can reply to it once the file is sent.
                _cmd_msg_id: int | None = None
                async with state.lock:
                    _cmd_entry = state.entries.get(gid)
                    if _cmd_entry is not None:
                        _cmd_msg_id = _cmd_entry["command_message_id"]

                try:
                    await client.send_document(
                        chat_id=chat_id,
                        document=file_path,
                        file_name=safe_name,
                        caption=f"📥 **{safe_name}**",
                        reply_to_message_id=_cmd_msg_id,  # pyright: ignore[reportArgumentType]
                        progress=_on_upload_progress,
                    )
                except Exception:
                    # Original command message is gone or unreachable — send
                    # the file as a plain (non-reply) message.
                    await client.send_document(
                        chat_id=chat_id,
                        document=file_path,
                        file_name=safe_name,
                        caption=f"📥 **{safe_name}**",
                        progress=_on_upload_progress,
                    )

                async with state.lock:
                    if gid in state.entries:
                        state.entries[gid]["status"] = "complete"
                    await _refresh_status_message(client, chat_id, state)
            else:
                async with state.lock:
                    if gid in state.entries:
                        state.entries[gid]["status"] = "error"
                        state.entries[gid]["error_msg"] = (
                            "File not found after download"
                        )
                    await _refresh_status_message(client, chat_id, state)

    except asyncio.CancelledError:
        _was_uploading: bool = False
        async with state.lock:
            if gid in state.entries:
                _was_uploading = state.entries[gid].get("status") == "uploading"
                state.entries[gid]["status"] = "cancelled"
            await _refresh_status_message(client, chat_id, state)
        # Only attempt aria2c cleanup for downloads that were still active.
        # During the uploading phase the GID is already complete in aria2c;
        # calling remove_download would return HTTP 400.
        if not _was_uploading:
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
        # Resolve file path from aria2c if not already known, so partial
        # downloads are cleaned up even on cancellation.
        if file_path is None:
            try:
                final_status = await tell_status(gid)
                file_path = await _filepath_from_aria2(final_status)
            except Exception:
                pass

        # Cleanup downloaded file.
        if file_path and await aiofiles.os.path.exists(file_path):
            await cleanup_file(file_path, logger)

        # Remove finished entry and task handle; if last, finalize the status message.
        final_msg: Message | None = None
        async with state.lock:
            state.entries.pop(gid, None)
            state.tasks.pop(gid, None)
            if state.entries:
                # Force an immediate edit so the list reflects the removal.
                state.last_edit = 0.0
                await _refresh_status_message(client, chat_id, state)
            elif state.status_message is not None:
                final_msg = state.status_message
                state.status_message = None
                await safe_edit_status_message(
                    final_msg,
                    "📋 **Downloads** — all downloads finished.",
                )

        if final_msg is not None:
            await asyncio.sleep(5.0)
            await final_msg.delete()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@command(
    "download",
    category="Media",
    description="Download a file via aria2c. Use /download <url>",
    plugin="download",
    usage="<url>",
    aliases=["dl"],
)
async def download_command(client: Client, message: Message) -> None:
    """Starts an aria2c download for the given URL.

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
        await message.reply_text(
            "❌ **Invalid URL.** Only public HTTP/HTTPS URLs are supported."
        )
        return

    if not message.from_user:
        await message.reply_text(
            "❌ Unable to determine your user identity for this request."
        )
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
        "upload_pct": 0.0,
        "upload_speed": 0.0,
        "upload_elapsed": 0.0,
        "upload_eta": 0.0,
        "upload_current_bytes": 0.0,
    }

    state = get_chat_state(chat_id)
    async with state.lock:
        state.entries[gid] = entry
        # Delete the existing status message so the new one becomes a reply
        # to the /download command, keeping the status anchored to the
        # request that triggered it.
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
    description="Cancel an active download. Use /cancel <gid> or /cancel all",
    plugin="download",
    usage="<gid|all>",
)
async def cancel_command(client: Client, message: Message) -> None:
    """Cancels one or all active aria2c downloads.

    Accepts a full or partial GID (prefix match against active entries) or
    the keyword ``all`` to cancel every download the user owns.  Admins may
    cancel any download.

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
            "**Usage:** `/cancel <gid>` or `/cancel all`\n\n"
            "The GID is shown in the download status message.",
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
            entry_status: str = entry["status"]

    if matches:
        # 1. Cancel via aria2c RPC — only needed while the download is still
        #    active. During the uploading phase aria2c already considers the
        #    GID complete and returns HTTP 400 on remove/forceRemove.
        if entry_status != "uploading":
            try:
                await remove_download(full_gid_dl)
            except Exception as exc:
                await message.reply_text(f"❌ **Failed to cancel download:**\n`{exc}`")
                return

        # 2. Reply immediately — user sees confirmation without waiting for cleanup.
        await message.reply_text(f"🚫 Download `{full_gid_dl[:8]}` cancelled.")

        # 3. Fire-and-forget task teardown so the monitor's finally block still runs.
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
    from plugins.upload import cancel_upload, get_active_upload_ids  # noqa: PLC0415

    upload_ids = get_active_upload_ids(chat_id)
    upload_matches = [uid for uid in upload_ids if uid.startswith(arg)]

    if not upload_matches:
        await message.reply_text(
            f"❌ No active download or upload with ID `{arg}` in this chat."
        )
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
    message: Message,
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
            gid
            for gid, entry in state.entries.items()
            if is_admin or entry["user_id"] == user_id
        ]

    if not targets:
        await message.reply_text("ℹ️ No active downloads to cancel.")
        return

    # 1. Cancel all GIDs via aria2c RPC concurrently.
    rpc_results = await asyncio.gather(
        *[remove_download(gid) for gid in targets],
        return_exceptions=True,
    )

    cancelled_gids: list[str] = []
    for gid, result in zip(targets, rpc_results):
        if isinstance(result, BaseException):
            logger.warning("Failed to cancel GID %s via RPC: %s", gid, result)
        else:
            cancelled_gids.append(gid)

    if not cancelled_gids:
        errors = ", ".join(
            str(r) for r in rpc_results if isinstance(r, BaseException)
        )
        await message.reply_text(
            f"❌ **Failed to cancel all downloads:**\n`{errors}`"
        )
        return

    # 2. Reply immediately with the count of successfully cancelled downloads.
    await message.reply_text(f"🚫 Cancelled {len(cancelled_gids)} download(s).")

    # 3. Fire-and-forget task teardown for GIDs with a live monitor task.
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

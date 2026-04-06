"""Upload command handler — sends files to Telegram or Google Drive."""

import asyncio
import logging
import mimetypes
import os
import time
import uuid
from pathlib import Path

import aiofiles.os
from pyrogram import Client

from core.config import GDRIVE_SERVICE_ACCOUNT_FILE, UPLOAD_MODE
from core.filters import admin_filter
from core.handler import command
from core.message import SafeMessage
from utils.aria2_client import (
    Aria2Status,
    add_uri,
    filename_from_aria2,
    filepath_from_aria2,
    get_option,
    is_available,
    remove_download,
    tell_status,
)
from utils.download_upload import (
    StatusEntry,
    build_panel_text,
    cleanup_file,
    format_duration,
    format_size,
)
from utils.gdrive_client import DriveFileResult, set_public_permission, upload_to_drive
from utils.ytdl_utils import validate_url

logger = logging.getLogger(__name__)

# Path to the downloads directory, resolved at import time.
_DOWNLOADS_DIR: Path = Path("downloads").resolve()

os.makedirs("downloads", exist_ok=True)

_STATUS_EDIT_INTERVAL_SECONDS: float = 5.0
_URL_POLL_INTERVAL_SECONDS: float = 3.0
_STATUS_HEADER: str = "📋 **Uploads**"

# Maps chat_id → {upload_id: (task, status_msg)} for active /upload operations.
_active_uploads: dict[int, dict[str, tuple[asyncio.Task[None], SafeMessage]]] = {}


def _media_file_name(message: SafeMessage) -> str | None:
    """Extracts a suitable filename from a media message.

    Tries each media type in priority order and falls back to a
    unique-ID-based name when no explicit filename is present.

    Args:
        message: Telegram message that may contain media.

    Returns:
        A filename string, or ``None`` when the message has no downloadable media.
    """
    if message.document:
        return message.document.file_name or f"{message.document.file_unique_id}"
    if message.video:
        return message.video.file_name or f"{message.video.file_unique_id}.mp4"
    if message.audio:
        return message.audio.file_name or f"{message.audio.file_unique_id}.mp3"
    if message.voice:
        return f"{message.voice.file_unique_id}.ogg"
    if message.animation:
        return message.animation.file_name or f"{message.animation.file_unique_id}.gif"
    if message.photo:
        return f"{message.photo.file_unique_id}.jpg"
    if message.video_note:
        return f"{message.video_note.file_unique_id}.mp4"
    return None


def _detect_tg_media_type(file_path: Path) -> str:
    """Detects the Telegram send method for a file using MIME type inference.

    Used when ``upload_mode = "smart"`` is configured to select the most
    appropriate ``send_*`` API call.

    Args:
        file_path: Path to the file to classify.

    Returns:
        One of ``"video"``, ``"audio"``, ``"photo"``, or ``"document"``.
    """
    mime, _ = mimetypes.guess_type(str(file_path))
    if mime:
        if mime.startswith("video/"):
            return "video"
        if mime.startswith("audio/"):
            return "audio"
        if mime.startswith("image/"):
            return "photo"
    return "document"


def get_active_upload_ids(chat_id: int) -> list[str]:
    """Returns a list of active upload IDs for the given chat.

    Args:
        chat_id: Telegram chat identifier.

    Returns:
        List of short hex upload ID strings.
    """
    return list(_active_uploads.get(chat_id, {}).keys())


async def cancel_upload(chat_id: int, upload_id: str) -> bool:
    """Cancels an active /upload operation by its short ID.

    Args:
        chat_id: Telegram chat identifier.
        upload_id: Short hex upload ID shown in the status message.

    Returns:
        ``True`` if the upload was found and its task cancelled, ``False`` otherwise.
    """
    entry = _active_uploads.get(chat_id, {}).get(upload_id)
    if entry is None:
        return False
    task, _ = entry
    if not task.done():
        task.cancel()
    return True


@command(
    "upload",
    category="Media",
    description=(
        "Upload a file to Telegram (default) or Google Drive with -gd flag. "
        "Supports reply to file, local path in downloads/, or URL."
    ),
    plugin="upload",
    usage="[-gd|-tg] [reply to file | <path in downloads/> | <https://url>]",
    extra_filters=admin_filter,
)
async def upload_command(client: Client, message: SafeMessage) -> None:
    """Dispatches a /upload request to a tracked asyncio Task.

    Parses ``-gd`` / ``-tg`` destination flags from any position in the
    argument list (flexible flag handling), generates a short upload ID,
    spawns ``_run_upload`` as a cancellable task, and registers it in
    ``_active_uploads`` so the user can stop it with ``/cancel``.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    all_args = message.command[1:] if len(message.command) > 1 else []

    # Parse destination flag from any position in the argument list.
    dest: str = "tg"
    filtered_args: list[str] = []
    for arg in all_args:
        if arg.lower() == "-gd":
            dest = "gd"
        elif arg.lower() == "-tg":
            dest = "tg"
        else:
            filtered_args.append(arg)

    # Validate Google Drive configuration early when -gd is requested.
    if dest == "gd" and GDRIVE_SERVICE_ACCOUNT_FILE is None:
        await message.reply_text(
            "❌ **Google Drive is not configured.**\n\n"
            "Add a `[gdrive]` section with `service_account_file` and `folder_id` "
            "to `config.toml`, then restart the bot."
        )
        return

    reply = message.reply_to_message
    if reply is None and not filtered_args:
        await message.reply_text(
            "**Usage:**\n"
            "• Reply to a file with `/upload` → uploads to Telegram\n"
            "• `/upload downloads/filename.ext` → uploads to Telegram\n"
            "• `/upload https://example.com/file.zip` → downloads then uploads to Telegram\n"
            "• `/upload -gd` _(with any of the above)_ → uploads to Google Drive\n"
            "• `/upload -tg` _(with any of the above)_ → uploads to Telegram (explicit)\n"
        )
        return

    chat_id = message.chat.id
    upload_id = uuid.uuid4().hex[:8]
    cancel_event = asyncio.Event()
    status_msg = await message.reply_text(f"⏳ **Preparing...** | ID: `{upload_id}`")
    task: asyncio.Task[None] = asyncio.create_task(
        _run_upload(client, message, upload_id, status_msg, cancel_event, dest, filtered_args)
    )
    _active_uploads.setdefault(chat_id, {})[upload_id] = (task, status_msg)
    await task


async def _run_upload(
    client: Client,
    message: SafeMessage,
    upload_id: str,
    status_msg: SafeMessage,
    cancel_event: asyncio.Event,
    dest: str,
    args: list[str],
) -> None:
    """Performs the full upload pipeline for a single /upload invocation.

    Handles three file-source modes (Telegram reply, URL via aria2c, local
    path), tracks real-time progress using the unified status panel, and
    uploads to either Telegram or Google Drive depending on ``dest``.

    Args:
        client: Active bot client.
        message: Originating command message.
        upload_id: Short hex ID shown in the status panel for ``/cancel``.
        status_msg: Pre-created status message to edit throughout the job.
        cancel_event: Async event signalling the Drive upload to abort after
            its current chunk.
        dest: Upload destination — ``"tg"`` for Telegram or ``"gd"`` for
            Google Drive.
        args: Remaining command arguments after flag stripping (path or URL).

    Returns:
        None
    """
    reply = message.reply_to_message
    chat_id = message.chat.id

    file_path: Path | None = None
    file_name: str = ""
    temp_downloaded: bool = False
    gid: str | None = None
    op_start: float = time.time()
    _cancel_footer = f"_Use `/cancel {upload_id}` to stop_"

    status_entry: StatusEntry = {
        "id": upload_id,
        "filename": "preparing…",
        "status": "pending",
        "progress_pct": 0.0,
        "current_bytes": 0.0,
        "total_bytes": 0.0,
        "speed": 0.0,
        "eta": 0.0,
        "elapsed": 0.0,
        "error_msg": "",
    }

    # Rate-limited state for the TG-reply download progress callback.
    _dl_last_edit: float = 0.0
    _dl_last_bytes: int = 0
    _dl_last_tick: float = op_start

    async def _tg_dl_progress(current: int, total: int) -> None:
        """Updates the status panel during a Telegram-reply download.

        Rate-limited to one edit per ``_STATUS_EDIT_INTERVAL_SECONDS``.
        The first tick always goes through immediately.

        Args:
            current: Bytes downloaded so far.
            total: Total file size in bytes.

        Returns:
            None
        """
        nonlocal _dl_last_edit, _dl_last_bytes, _dl_last_tick

        now = time.time()
        if (
            _dl_last_edit != 0.0
            and now - _dl_last_edit < _STATUS_EDIT_INTERVAL_SECONDS
            and current < total
        ):
            return
        _dl_last_edit = now

        tick_delta = now - _dl_last_tick
        elapsed = now - op_start
        speed = (
            (current - _dl_last_bytes) / tick_delta
            if tick_delta > 0
            else (current / elapsed if elapsed > 0 else 0.0)
        )
        _dl_last_bytes = current
        _dl_last_tick = now

        pct = current * 100.0 / total if total > 0 else 0.0
        eta = (total - current) / speed if speed > 0 and total > current else 0.0

        status_entry["status"] = "downloading"
        status_entry["progress_pct"] = pct
        status_entry["current_bytes"] = float(current)
        status_entry["total_bytes"] = float(total)
        status_entry["speed"] = speed
        status_entry["eta"] = eta
        status_entry["elapsed"] = elapsed
        await status_msg.edit_text(
            build_panel_text([status_entry], _STATUS_HEADER) + f"\n\n{_cancel_footer}"
        )

    try:
        # ── Determine file source ───────────────────────────────────────────
        if reply is not None:
            media_name = _media_file_name(reply)
            if media_name is None:
                await status_msg.edit_text("❌ The replied message contains no downloadable media.")
                return

            file_name = media_name
            status_entry["filename"] = file_name
            dest_path = str(_DOWNLOADS_DIR / file_name)

            status_entry["status"] = "downloading"
            await status_msg.edit_text(
                build_panel_text([status_entry], _STATUS_HEADER) + f"\n\n{_cancel_footer}"
            )
            downloaded = await reply.download(file_name=dest_path, progress=_tg_dl_progress)
            file_path = Path(str(downloaded))
            temp_downloaded = True

        else:
            path_arg = " ".join(args)

            if path_arg.lower().startswith(("http://", "https://")):
                # ── URL mode via aria2c ───────────────────────────────────────
                if not validate_url(path_arg):
                    await status_msg.edit_text(
                        "❌ **Invalid URL.** Only public HTTP/HTTPS URLs are permitted."
                    )
                    return

                if not is_available():
                    await status_msg.edit_text(
                        "❌ **aria2c is not available.** URL downloads require the "
                        "aria2c daemon to be running."
                    )
                    return

                url_dl_start: float = time.time()

                try:
                    gid = await add_uri(path_arg)

                    # Resolve initial filename from aria2c RPC.
                    try:
                        opts = await get_option(gid)
                        out_name = opts.get("out", "").strip()
                        if out_name:
                            file_name = out_name
                        else:
                            init_st = await tell_status(gid)
                            resolved = filename_from_aria2(init_st)
                            if resolved and resolved != "download":
                                file_name = resolved
                    except Exception:
                        pass

                    status_entry["filename"] = file_name or path_arg.split("/")[-1]
                    status_entry["status"] = "downloading"
                    await status_msg.edit_text(
                        build_panel_text([status_entry], _STATUS_HEADER) + f"\n\n{_cancel_footer}"
                    )

                    last_poll_status: Aria2Status = {}  # type: ignore[assignment]
                    aria2_state: str = ""
                    url_last_edit: float = 0.0

                    while True:
                        try:
                            last_poll_status = await tell_status(gid)
                        except Exception:
                            await asyncio.sleep(_URL_POLL_INTERVAL_SECONDS)
                            continue

                        aria2_state = str(last_poll_status.get("status", ""))
                        total_url = int(last_poll_status.get("totalLength", 0))
                        completed_url = int(last_poll_status.get("completedLength", 0))
                        speed_url = int(last_poll_status.get("downloadSpeed", 0))

                        # Update filename once aria2c allocates the file.
                        updated_name = filename_from_aria2(last_poll_status)
                        if updated_name and updated_name != "download":
                            file_name = updated_name
                            status_entry["filename"] = file_name

                        if aria2_state in {"complete", "error", "removed"}:
                            break

                        if total_url > 0:
                            pct_url = completed_url * 100.0 / total_url
                            eta_url = (
                                (total_url - completed_url) / speed_url if speed_url > 0 else 0.0
                            )
                            elapsed_url = time.time() - url_dl_start
                            now = time.time()
                            if now - url_last_edit >= _STATUS_EDIT_INTERVAL_SECONDS:
                                url_last_edit = now
                                status_entry["status"] = "downloading"
                                status_entry["progress_pct"] = pct_url
                                status_entry["current_bytes"] = float(completed_url)
                                status_entry["total_bytes"] = float(total_url)
                                status_entry["speed"] = float(speed_url)
                                status_entry["eta"] = eta_url
                                status_entry["elapsed"] = elapsed_url
                                await status_msg.edit_text(
                                    build_panel_text([status_entry], _STATUS_HEADER)
                                    + f"\n\n{_cancel_footer}"
                                )

                        await asyncio.sleep(_URL_POLL_INTERVAL_SECONDS)

                    # Handle terminal states.
                    if aria2_state == "error":
                        err_msg = (
                            str(last_poll_status.get("errorMessage", ""))
                            or f"error code {last_poll_status.get('errorCode', '?')}"
                        )
                        await status_msg.edit_text(f"❌ **Download failed:** `{err_msg}`")
                        return

                    if aria2_state == "removed":
                        await status_msg.edit_text("❌ **Download was cancelled.**")
                        return

                    # Locate the downloaded file.
                    aria2_dl_path = await filepath_from_aria2(last_poll_status)
                    if aria2_dl_path is None:
                        fresh_status = await tell_status(gid)
                        aria2_dl_path = await filepath_from_aria2(fresh_status)

                    if aria2_dl_path is None:
                        await status_msg.edit_text("❌ **Downloaded file could not be located.**")
                        return

                    file_path = Path(aria2_dl_path)
                    file_name = file_path.name
                    temp_downloaded = True

                except Exception as url_exc:
                    if gid is not None:
                        try:
                            await remove_download(gid)
                        except Exception:
                            pass
                    raise url_exc

            else:
                # ── Local path mode ───────────────────────────────────────────
                requested = (_DOWNLOADS_DIR.parent / path_arg).resolve()

                if not requested.is_relative_to(_DOWNLOADS_DIR):
                    await status_msg.edit_text(
                        "❌ **Invalid path.** Only files inside the `downloads/` "
                        "directory are permitted."
                    )
                    return

                if not await aiofiles.os.path.isfile(str(requested)):
                    await status_msg.edit_text(f"❌ **File not found:** `{path_arg}`")
                    return

                file_path = requested
                file_name = requested.name

        # Update with the resolved filename before uploading.
        status_entry["filename"] = file_name

        # ── Upload to destination ────────────────────────────────────────────
        if dest == "gd":
            # ── Google Drive ──────────────────────────────────────────────────
            gd_start: float = time.time()
            gd_last_edit: float = 0.0
            gd_last_bytes: int = 0
            gd_last_tick: float = gd_start

            status_entry["status"] = "uploading"
            status_entry["progress_pct"] = 0.0
            status_entry["current_bytes"] = 0.0
            status_entry["total_bytes"] = 0.0
            status_entry["speed"] = 0.0
            status_entry["eta"] = 0.0
            status_entry["elapsed"] = 0.0
            await status_msg.edit_text(
                build_panel_text([status_entry], _STATUS_HEADER) + f"\n\n{_cancel_footer}"
            )

            async def _gd_progress(current: int, total: int) -> None:
                """Updates the status panel during a Google Drive upload.

                Args:
                    current: Bytes uploaded so far.
                    total: Total file size in bytes.

                Returns:
                    None
                """
                nonlocal gd_last_edit, gd_last_bytes, gd_last_tick

                now = time.time()
                if now - gd_last_edit < _STATUS_EDIT_INTERVAL_SECONDS and current < total:
                    return
                gd_last_edit = now

                tick_delta = now - gd_last_tick
                gd_elapsed = now - gd_start
                speed = (
                    (current - gd_last_bytes) / tick_delta
                    if tick_delta > 0
                    else (current / gd_elapsed if gd_elapsed > 0 else 0.0)
                )
                gd_last_bytes = current
                gd_last_tick = now

                pct = current * 100.0 / total if total > 0 else 0.0
                eta = (total - current) / speed if speed > 0 and total > current else 0.0

                status_entry["status"] = "uploading"
                status_entry["progress_pct"] = pct
                status_entry["current_bytes"] = float(current)
                status_entry["total_bytes"] = float(total)
                status_entry["speed"] = speed
                status_entry["eta"] = eta
                status_entry["elapsed"] = gd_elapsed
                await status_msg.edit_text(
                    build_panel_text([status_entry], _STATUS_HEADER) + f"\n\n{_cancel_footer}"
                )

            result: DriveFileResult = await upload_to_drive(
                file_path=file_path,
                file_name=file_name,
                progress_callback=_gd_progress,
                cancel_event=cancel_event,
            )

            # Fire a final progress update to ensure the bar renders at 100%.
            _final_size = int(result.get("size") or 0)
            if _final_size > 0:
                asyncio.create_task(_gd_progress(_final_size, _final_size))

            await status_msg.edit_text("⬆️ **Upload complete. Finalising...**")
            await set_public_permission(result["id"])

            size_bytes = int(result.get("size") or 0)
            link = result.get("webViewLink", "")
            elapsed_total = time.time() - gd_start
            success_lines = [
                "✅ **Uploaded to Google Drive!**",
                "",
                f"📄 **File:** `{result['name']}`",
                f"📦 **Size:** {format_size(size_bytes)}",
                f"⏱ **Time:** {format_duration(elapsed_total, style='compact')}",
                f"🔗 **Link:** {link}",
            ]
            await status_msg.edit_text("\n".join(success_lines))

        else:
            # ── Telegram ──────────────────────────────────────────────────────
            tg_up_start: float = time.time()
            tg_up_last_edit: float = 0.0
            tg_up_last_bytes: int = 0
            tg_up_last_tick: float = tg_up_start

            status_entry["status"] = "uploading"
            status_entry["progress_pct"] = 0.0
            status_entry["current_bytes"] = 0.0
            status_entry["total_bytes"] = 0.0
            status_entry["speed"] = 0.0
            status_entry["eta"] = 0.0
            status_entry["elapsed"] = 0.0
            await status_msg.edit_text(
                build_panel_text([status_entry], _STATUS_HEADER) + f"\n\n{_cancel_footer}"
            )

            async def _tg_up_progress(current: int, total: int) -> None:
                """Updates the status panel during a Telegram upload.

                Args:
                    current: Bytes uploaded so far.
                    total: Total file size in bytes.

                Returns:
                    None
                """
                nonlocal tg_up_last_edit, tg_up_last_bytes, tg_up_last_tick

                now = time.time()
                if now - tg_up_last_edit < _STATUS_EDIT_INTERVAL_SECONDS and current < total:
                    return
                tg_up_last_edit = now

                tick_delta = now - tg_up_last_tick
                tg_elapsed = now - tg_up_start
                speed = (
                    (current - tg_up_last_bytes) / tick_delta
                    if tick_delta > 0
                    else (current / tg_elapsed if tg_elapsed > 0 else 0.0)
                )
                tg_up_last_bytes = current
                tg_up_last_tick = now

                pct = current * 100.0 / total if total > 0 else 0.0
                eta = (total - current) / speed if speed > 0 and total > current else 0.0

                status_entry["status"] = "uploading"
                status_entry["progress_pct"] = pct
                status_entry["current_bytes"] = float(current)
                status_entry["total_bytes"] = float(total)
                status_entry["speed"] = speed
                status_entry["eta"] = eta
                status_entry["elapsed"] = tg_elapsed
                await status_msg.edit_text(
                    build_panel_text([status_entry], _STATUS_HEADER) + f"\n\n{_cancel_footer}"
                )

            safe_name = file_name.replace("/", "_")
            caption = f"📤 **{safe_name}**"
            media_type = _detect_tg_media_type(file_path) if UPLOAD_MODE == "smart" else "document"

            match media_type:
                case "video":
                    try:
                        await client.send_video(
                            chat_id=chat_id,
                            video=str(file_path),
                            file_name=safe_name,
                            caption=caption,
                            reply_to_message_id=message.id,  # pyright: ignore[reportArgumentType]
                            progress=_tg_up_progress,
                        )
                    except Exception:
                        await client.send_video(
                            chat_id=chat_id,
                            video=str(file_path),
                            file_name=safe_name,
                            caption=caption,
                            progress=_tg_up_progress,
                        )
                case "audio":
                    try:
                        await client.send_audio(
                            chat_id=chat_id,
                            audio=str(file_path),
                            file_name=safe_name,
                            caption=caption,
                            reply_to_message_id=message.id,  # pyright: ignore[reportArgumentType]
                            progress=_tg_up_progress,
                        )
                    except Exception:
                        await client.send_audio(
                            chat_id=chat_id,
                            audio=str(file_path),
                            file_name=safe_name,
                            caption=caption,
                            progress=_tg_up_progress,
                        )
                case "photo":
                    try:
                        await client.send_photo(
                            chat_id=chat_id,
                            photo=str(file_path),
                            caption=caption,
                            reply_to_message_id=message.id,  # pyright: ignore[reportArgumentType]
                            progress=_tg_up_progress,
                        )
                    except Exception:
                        await client.send_photo(
                            chat_id=chat_id,
                            photo=str(file_path),
                            caption=caption,
                            progress=_tg_up_progress,
                        )
                case _:
                    try:
                        await client.send_document(
                            chat_id=chat_id,
                            document=str(file_path),
                            file_name=safe_name,
                            caption=caption,
                            reply_to_message_id=message.id,  # pyright: ignore[reportArgumentType]
                            progress=_tg_up_progress,
                        )
                    except Exception:
                        await client.send_document(
                            chat_id=chat_id,
                            document=str(file_path),
                            file_name=safe_name,
                            caption=caption,
                            progress=_tg_up_progress,
                        )

            elapsed_total = time.time() - tg_up_start
            success_lines = [
                "✅ **Uploaded to Telegram!**",
                "",
                f"📄 **File:** `{safe_name}`",
                f"⏱ **Time:** {format_duration(elapsed_total, style='compact')}",
            ]
            await status_msg.edit_text("\n".join(success_lines))

    except asyncio.CancelledError:
        # Best-effort cleanup for URL downloads still in progress.
        if gid is not None:
            try:
                await remove_download(gid)
            except Exception:
                pass
        # Signal the Drive upload coroutine to abort after its current chunk.
        cancel_event.set()
        await status_msg.edit_text("🚫 **Upload cancelled.**")
        await asyncio.sleep(1)
        await status_msg.delete()
        # Do not re-raise — let the finally block run cleanly.
    except Exception as exc:
        logger.error("Unexpected upload error: %s", exc, exc_info=True)
        await status_msg.edit_text(
            f"❌ **Upload failed:** `{str(exc)[:300]}`",
        )
    finally:
        if temp_downloaded and file_path is not None:
            await cleanup_file(file_path, logger)
        # Deregister from the active uploads registry.
        chat_uploads = _active_uploads.get(chat_id)
        if chat_uploads is not None:
            chat_uploads.pop(upload_id, None)
            if not chat_uploads:
                _active_uploads.pop(chat_id, None)

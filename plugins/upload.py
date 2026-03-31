"""Google Drive upload command handler."""

import asyncio
import logging
import os
import threading
import time
import uuid
from pathlib import Path

import aiofiles.os
from googleapiclient.errors import HttpError  # type: ignore[import-untyped]
from pyrogram import Client
from pyrogram.types import Message

from core.filters import admin_filter
from core.handler import command
from utils.download_upload import (
    build_progress_bar,
    cleanup_file,
    format_duration,
    format_size,
    safe_edit_status_message,
)
from utils.aria2_client import (
    Aria2Status,
    add_uri,
    get_option,
    is_available,
    remove_download,
    tell_status,
)
from utils.gdrive_client import DriveFileResult, set_public_permission, upload_to_drive
from utils.ytdl_utils import validate_url

logger = logging.getLogger(__name__)

# Path to the downloads directory, resolved at import time.
_DOWNLOADS_DIR: Path = Path("downloads").resolve()

os.makedirs("downloads", exist_ok=True)

_GDRIVE_UPLOAD_INTERVAL_SECONDS: float = 5.0
_URL_POLL_INTERVAL_SECONDS: float = 3.0

# Maps chat_id → {upload_id: (task, status_msg)} for active /upload operations.
_active_uploads: dict[int, dict[str, tuple[asyncio.Task[None], Message]]] = {}


def _media_file_name(message: Message) -> str | None:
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
        True if the upload was found and its task cancelled, ``False`` otherwise.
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
    description="Upload a file to Google Drive (reply to a file, provide a local path, or pass a URL).",
    plugin="upload",
    usage="[reply to file | <path in downloads/> | <https://url>]",
    aliases=["gd"],
    extra_filters=admin_filter,
)
async def upload_command(client: Client, message: Message) -> None:
    """Dispatches a /upload request to a tracked asyncio Task.

    Performs pre-flight configuration and argument checks, generates a short
    upload ID, spawns ``_run_upload`` as a cancellable task, and registers
    it in ``_active_uploads`` so the user can stop it with ``/cancel``.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    from core.config import GDRIVE_SERVICE_ACCOUNT_FILE

    if GDRIVE_SERVICE_ACCOUNT_FILE is None:
        await message.reply_text(
            "❌ **Google Drive is not configured.**\n\n"
            "Add a `[gdrive]` section with `service_account_file` and `folder_id` "
            "to `config.toml`, then restart the bot."
        )
        return

    reply = message.reply_to_message
    args = message.command[1:] if len(message.command) > 1 else []

    if reply is None and not args:
        await message.reply_text(
            "**Usage:**\n"
            "• Reply to a file message with `/upload`\n"
            "• `/upload downloads/filename.ext`\n"
            "• `/upload https://example.com/file.zip`\n\n"
            "**Alias:** `/gd`"
        )
        return

    chat_id = message.chat.id
    upload_id = uuid.uuid4().hex[:8]
    cancel_event = threading.Event()
    status_msg = await message.reply_text(f"⏳ **Preparing...** | ID: `{upload_id}`")
    task: asyncio.Task[None] = asyncio.create_task(
        _run_upload(client, message, upload_id, status_msg, cancel_event)
    )
    _active_uploads.setdefault(chat_id, {})[upload_id] = (task, status_msg)
    await task


async def _run_upload(
    client: Client,
    message: Message,
    upload_id: str,
    status_msg: Message,
    cancel_event: threading.Event,
) -> None:
    """Performs the full upload pipeline for a single /upload invocation.

    Handles three file-source modes (Telegram reply, URL via aria2c, local
    path), tracks real-time progress, uploads to Google Drive, sets the
    public share permission, and replies with the shareable link.

    Registers a ``/cancel {upload_id}`` footer in every progress update so
    the user always knows how to stop the operation.

    Args:
        client: Active bot client.
        message: Originating command message.
        upload_id: Short hex ID shown in the status message for ``/cancel``.
        status_msg: Pre-created status message to edit throughout the job.
        cancel_event: Threading event; set in the ``CancelledError`` handler
            to signal the Drive upload thread to abort after its current chunk.

    Returns:
        None
    """
    reply = message.reply_to_message
    args = message.command[1:] if len(message.command) > 1 else []
    chat_id = message.chat.id

    file_path: Path | None = None
    file_name: str = ""
    temp_downloaded: bool = False
    gid: str | None = None  # aria2c GID for URL-mode; used in cancel cleanup.
    upload_start: float = 0.0
    _cancel_footer = f"_Use `/cancel {upload_id}` to stop_"

    try:
        # ── Determine file source ───────────────────────────────────────────
        if reply is not None:
            media_name = _media_file_name(reply)
            if media_name is None:
                await status_msg.edit_text(
                    "❌ The replied message contains no downloadable media."
                )
                return

            file_name = media_name
            dest_path = str(_DOWNLOADS_DIR / file_name)

            tg_dl_start: float = time.time()
            tg_last_edit: float = 0.0
            tg_last_bytes: int = 0
            tg_last_tick: float = tg_dl_start

            async def _tg_progress(current: int, total: int) -> None:
                """Edits the status message with real-time Telegram download progress.

                Rate-limited to once per ``_GDRIVE_UPLOAD_INTERVAL_SECONDS``,
                with the first tick always allowed through immediately.

                Args:
                    current: Bytes downloaded so far.
                    total: Total file size in bytes.

                Returns:
                    None
                """
                nonlocal tg_last_edit, tg_last_bytes, tg_last_tick

                now = time.time()
                if (
                    tg_last_edit != 0.0
                    and now - tg_last_edit < _GDRIVE_UPLOAD_INTERVAL_SECONDS
                    and current < total
                ):
                    return
                tg_last_edit = now

                percentage = current * 100.0 / total if total else 0.0
                bar = build_progress_bar(percentage)
                elapsed = now - tg_dl_start

                tick_delta = now - tg_last_tick
                speed = (
                    (current - tg_last_bytes) / tick_delta
                    if tick_delta > 0
                    else (current / elapsed if elapsed > 0 else 0.0)
                )
                tg_last_bytes = current
                tg_last_tick = now

                eta = (total - current) / speed if speed > 0 else 0.0

                lines = [
                    "⬇️ **Downloading from Telegram...**",
                    "",
                    f"{bar} **{percentage:.1f}%**",
                    f"**Size:** {format_size(current)} / {format_size(total)}",
                    f"**Speed:** {format_size(speed)}/s",
                    f"**ETA:** {format_duration(eta, style='compact')}",
                    f"**Elapsed:** {format_duration(elapsed, style='compact')}",
                    _cancel_footer,
                ]
                await safe_edit_status_message(status_msg, "\n".join(lines))

            await status_msg.edit_text(
                f"⬇️ **Downloading from Telegram...**\n\n{_cancel_footer}"
            )
            downloaded = await reply.download(file_name=dest_path, progress=_tg_progress)
            file_path = Path(str(downloaded))
            temp_downloaded = True
        else:
            path_arg = " ".join(args)

            if path_arg.lower().startswith(("http://", "https://")):
                # ── URL mode ─────────────────────────────────────────────────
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

                # Derive filename from the URL path.
                parsed_url = urllib.parse.urlparse(path_arg)
                url_basename = urllib.parse.unquote(
                    os.path.basename(parsed_url.path.rstrip("/"))
                )
                file_name = url_basename or "download"

                url_dl_start: float = time.time()

                try:
                    gid = await add_uri(path_arg)

                    # Resolve filename from aria2c RPC — honours Content-Disposition.
                    try:
                        opts = await get_option(gid)
                        out_name = opts.get("out", "").strip()
                        if out_name:
                            file_name = out_name
                        else:
                            init_status = await tell_status(gid)
                            init_files = init_status.get("files") or []
                            if init_files:
                                raw_path = str(init_files[0].get("path", ""))
                                file_name = Path(raw_path).name if raw_path else ""
                    except Exception:  # noqa: BLE001
                        pass  # Polling loop will update file_name once available.

                    await status_msg.edit_text(
                        f"🌐 **Downloading from URL...**\n\n{_cancel_footer}"
                    )

                    final_aria2_status: Aria2Status = {}  # type: ignore[assignment]
                    aria2_state: str = ""
                    while True:
                        try:
                            final_aria2_status = await tell_status(gid)
                        except Exception:  # noqa: BLE001
                            await asyncio.sleep(_URL_POLL_INTERVAL_SECONDS)
                            continue

                        aria2_state = str(final_aria2_status.get("status", ""))
                        total_url = int(final_aria2_status.get("totalLength", 0))
                        completed_url = int(
                            final_aria2_status.get("completedLength", 0)
                        )
                        speed_url = int(final_aria2_status.get("downloadSpeed", 0))

                        # Update filename once aria2c allocates the file.
                        aria2_files = final_aria2_status.get("files")
                        if isinstance(aria2_files, list) and aria2_files:
                            first_file = aria2_files[0]
                            if isinstance(first_file, dict):
                                fp = first_file.get("path")
                                if isinstance(fp, str) and fp:
                                    file_name = Path(fp).name or file_name

                        if aria2_state in {"complete", "error", "removed"}:
                            break

                        # Render progress bar.
                        if total_url > 0:
                            pct_url = completed_url * 100.0 / total_url
                            bar_url = build_progress_bar(pct_url)
                            elapsed_url = time.time() - url_dl_start
                            eta_url = (
                                (total_url - completed_url) / speed_url
                                if speed_url > 0
                                else 0.0
                            )
                            url_lines = [
                                "🌐 **Downloading from URL...**",
                                "",
                                f"{bar_url} **{pct_url:.1f}%**",
                                f"**Size:** {format_size(completed_url)} / {format_size(total_url)}",
                                f"**Speed:** {format_size(speed_url)}/s",
                                f"**ETA:** {format_duration(eta_url, style='compact')}",
                                f"**Elapsed:** {format_duration(elapsed_url, style='compact')}",
                                _cancel_footer,
                            ]
                            await safe_edit_status_message(
                                status_msg, "\n".join(url_lines)
                            )

                        await asyncio.sleep(_URL_POLL_INTERVAL_SECONDS)

                    # Handle terminal states.
                    if aria2_state == "error":
                        err_msg = (
                            str(final_aria2_status.get("errorMessage", ""))
                            or f"error code {final_aria2_status.get('errorCode', '?')}"
                        )
                        await safe_edit_status_message(
                            status_msg, f"❌ **Download failed:** `{err_msg}`"
                        )
                        return

                    if aria2_state == "removed":
                        await safe_edit_status_message(
                            status_msg, "❌ **Download was cancelled.**"
                        )
                        return

                    # Locate the downloaded file.
                    aria2_file_path: str | None = None
                    aria2_files2 = final_aria2_status.get("files")
                    if isinstance(aria2_files2, list) and aria2_files2:
                        first_file2 = aria2_files2[0]
                        if isinstance(first_file2, dict):
                            fp2 = first_file2.get("path")
                            if (
                                isinstance(fp2, str)
                                and fp2
                                and await aiofiles.os.path.isfile(fp2)
                            ):
                                aria2_file_path = fp2

                    if aria2_file_path is None:
                        await safe_edit_status_message(
                            status_msg,
                            "❌ **Downloaded file could not be located.**",
                        )
                        return

                    file_path = Path(aria2_file_path)
                    file_name = file_path.name
                    temp_downloaded = True

                except Exception as url_exc:  # noqa: BLE001
                    if gid is not None:
                        try:
                            await remove_download(gid)
                        except Exception:  # noqa: BLE001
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
                    await status_msg.edit_text(
                        f"❌ **File not found:** `{path_arg}`"
                    )
                    return

                file_path = requested
                file_name = requested.name

        # ── Upload to Google Drive with progress ────────────────────────────
        await safe_edit_status_message(
            status_msg,
            f"⬆️ **Uploading to Google Drive...**\n\n{_cancel_footer}",
        )

        upload_start = time.time()
        last_edit_time: float = 0.0
        last_bytes: int = 0
        last_tick: float = upload_start

        async def _progress(current: int, total: int) -> None:
            """Edits the status message with real-time Drive upload progress.

            Rate-limited to once per ``_GDRIVE_UPLOAD_INTERVAL_SECONDS``.

            Args:
                current: Bytes uploaded so far.
                total: Total file size in bytes.

            Returns:
                None
            """
            nonlocal last_edit_time, last_bytes, last_tick

            now = time.time()
            if now - last_edit_time < _GDRIVE_UPLOAD_INTERVAL_SECONDS and current < total:
                return
            last_edit_time = now

            percentage = current * 100.0 / total if total else 0.0
            bar = build_progress_bar(percentage)
            elapsed = now - upload_start

            tick_delta = now - last_tick
            speed = (
                (current - last_bytes) / tick_delta
                if tick_delta > 0
                else (current / elapsed if elapsed > 0 else 0.0)
            )
            last_bytes = current
            last_tick = now

            eta = (total - current) / speed if speed > 0 else 0.0

            lines = [
                "⬆️ **Uploading to Google Drive...**",
                "",
                f"{bar} **{percentage:.1f}%**",
                f"**Size:** {format_size(current)} / {format_size(total)}",
                f"**Speed:** {format_size(speed)}/s",
                f"**ETA:** {format_duration(eta, style='compact')}",
                f"**Elapsed:** {format_duration(elapsed, style='compact')}",
                _cancel_footer,
            ]
            await safe_edit_status_message(status_msg, "\n".join(lines))

        result: DriveFileResult = await upload_to_drive(
            file_path=file_path,
            file_name=file_name,
            progress_callback=_progress,
            cancel_event=cancel_event,
        )

        # Fire a final progress update to ensure the bar renders at least once.
        # For single-chunk uploads, status=None in the upload loop so the
        # callback is never called there; this call guarantees it appears.
        _final_size = int(result.get("size") or 0)
        if _final_size > 0:
            await _progress(_final_size, _final_size)

        # ── Set public share permission ─────────────────────────────────────
        await safe_edit_status_message(status_msg, "⬆️ **Upload complete. Finalising...**")
        await set_public_permission(result["id"])

        # ── Report success ──────────────────────────────────────────────────
        size_bytes = int(result.get("size") or 0)
        link = result.get("webViewLink", "")
        elapsed_total = time.time() - upload_start

        success_lines = [
            "✅ **Uploaded to Google Drive!**",
            "",
            f"📄 **File:** `{result['name']}`",
            f"📦 **Size:** {format_size(size_bytes)}",
            f"⏱ **Time:** {format_duration(elapsed_total, style='compact')}",
            f"🔗 **Link:** {link}",
        ]
        await status_msg.edit_text("\n".join(success_lines))

    except asyncio.CancelledError:
        # Best-effort cleanup for URL downloads still in progress.
        if gid is not None:
            try:
                await remove_download(gid)
            except Exception:  # noqa: BLE001
                pass
        # Signal the Drive upload thread to abort after its current chunk.
        cancel_event.set()
        await safe_edit_status_message(status_msg, "🚫 **Upload cancelled.**")
        await asyncio.sleep(1)
        await status_msg.delete()
        # Do not re-raise — let the finally block run cleanly.
    except HttpError as exc:
        logger.error("Google Drive API error during upload: %s", exc, exc_info=True)
        await safe_edit_status_message(
            status_msg,
            f"❌ **Google Drive error:** `{exc.reason}`",
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Unexpected upload error: %s", exc, exc_info=True)
        await safe_edit_status_message(
            status_msg,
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

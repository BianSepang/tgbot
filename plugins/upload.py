"""Upload command handler — sends files to Telegram or Google Drive."""

import asyncio
import logging
import re
import time
import uuid
from pathlib import Path
from typing import TypedDict

from pyrogram.client import Client
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from core.config import (
    DOWNLOAD_DIR_PATH,
    GDRIVE_CREDENTIALS_FILE,
    GDRIVE_FOLDER_ID,
    UPLOAD_MODE,
)
from core.filters import admin_filter
from core.handler import command, on_callback_query
from core.message import SafeCallbackQuery, SafeMessage
from utils.aria2_client import (
    Aria2Status,
    GenericTaskEntry,
    add_uri,
    cleanup_file,
    filename_from_aria2,
    filepath_from_aria2,
    get_chat_state,
    get_option,
    is_available,
    refresh_status_message,
    remove_download,
    tell_status,
)
from utils.direct_link_generator import match_generator, resolve_direct_link
from utils.download_upload import (
    MediaType,
    StatusEntry,
    format_duration,
    format_size,
    reset_transfer_status,
)
from utils.download_upload import (
    detect_tg_media_type as _detect_tg_media_type,
)
from utils.download_upload import (
    is_html_file as _is_html_file,
)
from utils.download_upload import (
    make_transfer_progress_callback as _make_transfer_progress_callback,
)
from utils.download_upload import (
    media_file_name as _media_file_name,
)
from utils.download_upload import (
    probe_telegram_upload_metadata as _probe_telegram_upload_metadata,
)
from utils.download_upload import (
    raise_if_cancelled as _raise_if_cancelled,
)
from utils.download_upload import (
    resolve_path_in_download_dir as _resolve_path_in_download_dir,
)
from utils.download_upload import (
    send_telegram_media as _send_telegram_media,
)
from utils.download_upload import (
    tg_message_link as _tg_message_link,
)
from utils.fileio import is_file
from utils.gdrive_client import (
    DriveFileResult,
    create_drive_folder,
    delete_drive_file,
    list_drive_folder,
    set_public_permission,
    upload_to_drive,
)
from utils.gdrive_client import (
    build_gdlist_keyboard as _build_gdlist_keyboard,
)
from utils.gdrive_client import (
    build_gdlist_text as _build_gdlist_text,
)
from utils.path_utils import (
    collect_all_subdirs as _collect_all_subdirs,
)
from utils.path_utils import (
    collect_folder_files as _collect_folder_files,
)
from utils.ytdl_utils import validate_url

logger = logging.getLogger(__name__)

# Path to the configured download directory, resolved at import time.
_DOWNLOADS_DIR: Path = DOWNLOAD_DIR_PATH
try:
    _DOWNLOAD_DIR_HINT = str(_DOWNLOADS_DIR.relative_to(Path.cwd()))
except ValueError:
    _DOWNLOAD_DIR_HINT = str(_DOWNLOADS_DIR)

_URL_POLL_INTERVAL_SECONDS: float = 3.0
_FLOODWAIT_MAX_RETRIES: int = 3


class _GdlistSession(TypedDict):
    """Per-session state for an active /gdlist pagination context.

    Attributes:
        folder_id: Google Drive folder ID being listed.
        search: Optional name-filter term; ``None`` when listing all items.
        user_id: Telegram user ID who initiated the command.
        page_num: Current 1-based page number.
        page_token_stack: Stack of page tokens where index 0 is always
            ``None`` (first page) and each subsequent entry is the token
            needed to reach that page.
    """

    folder_id: str
    search: str | None
    user_id: int
    page_num: int
    page_token_stack: list[str | None]


# Maps short_id → gdlist session for active /gdlist pagination contexts.
_gdlist_sessions: dict[str, _GdlistSession] = {}


async def _upload_folder(
    client: Client,
    message: SafeMessage,
    upload_id: str,
    folder_path: Path,
    dest: str,
    cancel_event: asyncio.Event,
) -> None:
    """Uploads all files in a local directory tree to Telegram or Google Drive.

    For Google Drive (``dest == "gd"``), the exact local sub-tree is
    mirrored under ``GDRIVE_FOLDER_ID``: every sub-directory is created as a
    Drive folder and each file is uploaded into its corresponding Drive parent.
    Public permission is set once on ``GDRIVE_FOLDER_ID`` after all files have
    been uploaded.

    For Telegram (``dest == "tg"``), each file is sent as an individual
    message with a caption showing its path relative to the folder root.
    When ``UPLOAD_MODE == "smart"`` the appropriate ``send_video`` /
    ``send_audio`` / ``send_photo`` call is used; all other files (and any
    smart-send failures) fall back to ``send_document``.

    Status is tracked using one :class:`~utils.download_upload.StatusEntry`
    per file rendered in the shared panel.  The panel header shows overall
    ``X/Y files`` progress.  Files that fail are logged, marked ``"error"``,
    and skipped — the remaining files continue uploading.

    Args:
        client: Active Pyrogram bot client.
        message: Originating command message (used for ``chat_id`` and reply).
        upload_id: Short hex ID shown in the panel for ``/cancel`` support.
        folder_path: Absolute path of the local directory to upload.
        dest: Upload destination — ``"tg"`` for Telegram or ``"gd"`` for
            Google Drive.
        cancel_event: Event signalling the upload should stop as soon as possible.

    Returns:
        None
    """
    chat_id = message.chat_id
    state = get_chat_state(chat_id)
    folder_start = time.time()

    # ── Collect files ────────────────────────────────────────────────────────
    all_files = await asyncio.to_thread(_collect_folder_files, folder_path)

    if not all_files:
        await message.reply_text(f"❌ **Folder is empty:** `{folder_path.name}` contains no files.")
        return

    total_files = len(all_files)

    # Single rolling status entry — reset for each file.
    current_entry: StatusEntry = StatusEntry(
        id=upload_id,
        filename="",
        status="pending",
        progress_pct=0.0,
        current_bytes=0.0,
        total_bytes=0.0,
        speed=0.0,
        eta=0.0,
        elapsed=0.0,
        error_msg="",
        bt_seeders=0,
        bt_leechers=0,
    )

    # Register this entry in the shared panel so it appears alongside downloads.
    # Force an immediate render on first show so the rate limiter does not delay it.
    async with state.lock:
        state.generic_entries[upload_id] = current_entry
        state.last_edit = 0.0

    success_count = 0
    success_items: list[tuple[str, str]] = []  # (rel_path, link)
    failed_rels: list[tuple[str, str]] = []  # (rel_path, error_msg)
    total_bytes_done: float = 0.0

    async def _refresh_panel(file_idx: int, force: bool = False) -> None:
        """Edits the shared status panel with the current file's progress.

        Uses the shared per-chat status timer managed by
        :func:`refresh_status_message`.

        Args:
            file_idx: Zero-based index of the file currently being processed.
            force: When ``True``, always send the edit regardless of rate limit.

        Returns:
            None
        """
        _raise_if_cancelled(cancel_event, current_entry)
        async with state.lock:
            if force and state.status_message is None:
                state.last_edit = 0.0
            await refresh_status_message(client, chat_id, state, reply_to_message_id=message.id)

    # ── Google Drive setup ───────────────────────────────────────────────────
    # Maps relative directory path → Drive folder ID.
    drive_folder_cache: dict[str, str] = {}
    # ID of the top-level wrapper folder created on Drive for this upload.
    root_drive_id: str = ""

    async def _ensure_drive_path(rel_dir: str) -> str:
        """Returns the Drive folder ID for a relative directory path.

        Creates any missing intermediate folders on Drive, caching each
        created ID so it is only created once per upload session.  The
        empty-string root resolves to ``root_drive_id`` — the wrapper
        folder created for the local folder being uploaded.

        Args:
            rel_dir: Posix-style relative path of the directory, e.g.
                ``"subdir/nested"`` or ``""`` for the root folder.

        Returns:
            Drive folder ID for ``rel_dir``.
        """
        if rel_dir == "" or rel_dir == "/":
            return root_drive_id

        if rel_dir in drive_folder_cache:
            return drive_folder_cache[rel_dir]

        parts = [p for p in rel_dir.rstrip("/").split("/") if p]
        current_id: str = root_drive_id
        built: list[str] = []
        for part in parts:
            built.append(part)
            key = "/".join(built)
            if key in drive_folder_cache:
                current_id = drive_folder_cache[key]
            else:
                current_id = await create_drive_folder(part, parent_folder_id=current_id or None)
                drive_folder_cache[key] = current_id
        return current_id

    # Pre-create all Drive sub-directories (including empty ones).
    if dest == "gd":
        current_entry["filename"] = "📁 Preparing Drive folder structure…"
        current_entry["status"] = "pending"
        await _refresh_panel(0, force=True)
        # Create the top-level wrapper folder named after the local folder.
        root_drive_id = await create_drive_folder(
            folder_path.name, parent_folder_id=GDRIVE_FOLDER_ID or None
        )
        seen_dirs: set[str] = set()
        for _, rel in all_files:
            _raise_if_cancelled(cancel_event, current_entry)
            parts_path = rel.split("/")[:-1]  # directory components only
            for depth in range(1, len(parts_path) + 1):
                dir_key = "/".join(parts_path[:depth])
                if dir_key not in seen_dirs:
                    seen_dirs.add(dir_key)
                    await _ensure_drive_path(dir_key)

        # Also create empty leaf directories (they may have no files under them).
        all_subdirs = await asyncio.to_thread(_collect_all_subdirs, folder_path)
        for sub_rel in all_subdirs:
            _raise_if_cancelled(cancel_event, current_entry)
            if sub_rel not in seen_dirs:
                seen_dirs.add(sub_rel)
                await _ensure_drive_path(sub_rel)

    # ── Per-file upload loop ─────────────────────────────────────────────────
    for file_idx, (file_abs, rel) in enumerate(all_files):
        # Check cancellation between files.
        await asyncio.sleep(0)  # yield to event loop so cancellation can be raised
        _raise_if_cancelled(cancel_event, current_entry)

        # Reset the rolling entry for this file.
        current_entry["filename"] = rel
        reset_transfer_status(current_entry, status="pending")

        # Skip zero-byte files with a warning.
        try:
            file_size = await asyncio.to_thread(file_abs.stat)
            if file_size.st_size == 0:
                logger.warning("Skipping zero-byte file: %s", rel)
                continue
        except OSError as stat_err:
            logger.error("Cannot stat %s: %s", rel, stat_err)
            current_entry["status"] = "error"
            current_entry["error_msg"] = str(stat_err)
            failed_rels.append((rel, str(stat_err)))
            await _refresh_panel(file_idx, force=True)
            continue

        current_entry["status"] = "uploading"
        current_entry["total_bytes"] = float(file_size.st_size)
        await _refresh_panel(file_idx, force=True)

        async def _refresh_current_file(_idx: int = file_idx) -> None:
            await _refresh_panel(_idx)

        file_progress = _make_transfer_progress_callback(
            status_entry=current_entry,
            cancel_event=cancel_event,
            refresh=_refresh_current_file,
            started_at=time.time(),
            status="uploading",
        )

        try:
            _item_link: str = ""
            if dest == "gd":
                # Determine the Drive parent folder for this file.
                rel_dir = "/".join(rel.split("/")[:-1])
                parent_id = await _ensure_drive_path(rel_dir)
                file_name_only = file_abs.name

                gd_result = await upload_to_drive(
                    file_path=file_abs,
                    file_name=file_name_only,
                    folder_id=parent_id or None,
                    progress_callback=file_progress,
                    cancel_event=cancel_event,
                )
                _raise_if_cancelled(cancel_event, current_entry)
                _item_link = gd_result.get("webViewLink", "") or ""

            else:
                # ── Telegram send ───────────────────────────────────────────
                safe_rel = file_abs.name
                caption = f"📤 **{rel}**"
                media_type: MediaType = (
                    _detect_tg_media_type(file_abs) if UPLOAD_MODE == "smart" else "document"
                )
                metadata = await _probe_telegram_upload_metadata(
                    file_abs,
                    display_name=rel,
                    media_type=media_type,
                )

                _tg_sent: Message | None = None
                _fw_attempts: int = 0
                try:
                    while True:
                        try:
                            _raise_if_cancelled(cancel_event, current_entry)
                            _tg_sent = await _send_telegram_media(
                                client,
                                chat_id=chat_id,
                                file_path=file_abs,
                                file_name=safe_rel,
                                caption=caption,
                                media_type=media_type,
                                progress=file_progress,
                                metadata=metadata,
                                fallback_to_document=True,
                            )
                            _raise_if_cancelled(cancel_event, current_entry)
                            break
                        except FloodWait as fw:
                            _fw_attempts += 1
                            if _fw_attempts > _FLOODWAIT_MAX_RETRIES:
                                raise
                            _fw_secs: int = fw.value if isinstance(fw.value, int) else 0
                            current_entry["status"] = "waiting"
                            current_entry["error_msg"] = (
                                f"FloodWait — retrying in {_fw_secs}s"
                                f" ({_fw_attempts}/{_FLOODWAIT_MAX_RETRIES})"
                            )
                            await _refresh_panel(file_idx, force=True)
                            await asyncio.sleep(_fw_secs)
                            _raise_if_cancelled(cancel_event, current_entry)
                            current_entry["status"] = "uploading"
                            current_entry["error_msg"] = ""
                finally:
                    thumbnail_path = metadata["thumbnail_path"]
                    if thumbnail_path is not None:
                        await cleanup_file(Path(thumbnail_path), logger)
                _item_link = _tg_message_link(chat_id, _tg_sent.id) if _tg_sent else ""

            total_bytes_done += file_size.st_size
            current_entry["status"] = "complete"
            current_entry["progress_pct"] = 100.0
            success_count += 1
            success_items.append((rel, _item_link))
            await cleanup_file(file_abs, logger)
            # No panel refresh for complete — the finally cleanup removes the entry.

        except asyncio.CancelledError:
            raise
        except Exception as file_exc:
            logger.error("Failed to upload '%s': %s", rel, file_exc, exc_info=True)
            current_entry["status"] = "error"
            current_entry["error_msg"] = str(file_exc)[:120]
            failed_rels.append((rel, str(file_exc)[:120]))
            await _refresh_panel(file_idx, force=True)

    # ── Post-upload: set Drive permission once on root ───────────────────────
    _raise_if_cancelled(cancel_event, current_entry)
    if dest == "gd" and GDRIVE_FOLDER_ID:
        try:
            await set_public_permission(GDRIVE_FOLDER_ID)
        except Exception as perm_exc:
            logger.warning("Could not set public permission on root folder: %s", perm_exc)

    # ── Final summary message ────────────────────────────────────────────────
    elapsed_total = time.time() - folder_start
    if not failed_rels:
        summary_header = "✅ **Folder upload complete!**"
    else:
        summary_header = "⚠️ **Folder upload finished with errors.**"
    lines: list[str] = [
        summary_header,
        "",
        f"📁 **Folder:** `{folder_path.name}`",
        f"✅ **Uploaded:** {success_count}/{total_files} files",
        f"📦 **Total size:** {format_size(total_bytes_done)}",
        f"⏱ **Time:** {format_duration(elapsed_total, style='compact')}",
    ]
    if dest == "gd" and root_drive_id:
        lines.append(f"📂 **Drive folder:** `{folder_path.name}` — ID: `{root_drive_id}`")
    if dest == "tg" and success_items:
        lines.append("")
        for n, (item_rel, item_link) in enumerate(success_items, start=1):
            if item_link:
                lines.append(f"{n}. [{item_rel}]({item_link})")
            else:
                lines.append(f"{n}. `{item_rel}`")
    if failed_rels:
        lines.append(f"\n❌ **Failed ({len(failed_rels)}):**")
        for n, (fr_rel, fr_err) in enumerate(failed_rels, start=1):
            lines.append(f"{n}. `{fr_rel}` — {fr_err}")
    _raise_if_cancelled(cancel_event, current_entry)
    await message.reply_text("\n".join(lines))


@command(
    "upload",
    category="Media",
    description=(
        "Upload a file or folder to Telegram (default) or Google Drive with -gd flag. "
        "Supports reply to file, local path/folder in the configured download directory, or URL."
    ),
    plugin="upload",
    usage="[-gd|-tg] [reply to file | <path in download_dir> | <folder in download_dir> | <https://url>]",
    aliases=["up"],
)
async def upload_command(client: Client, message: SafeMessage) -> None:
    """Dispatches a /upload request to a tracked asyncio Task.

    Reads destination flags via ``message.flags`` (``"gd"`` → Google Drive,
    default → Telegram) and non-flag arguments via ``message.args``, generates
    a short upload ID, spawns ``_run_upload`` as a cancellable task, and
    registers it in the shared per-chat operation registry so the user can stop it with
    ``/cancel``.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    dest: str = "gd" if "gd" in message.flags else "tg"
    filtered_args = message.args

    # Validate Google Drive configuration early when -gd is requested.
    if dest == "gd" and GDRIVE_CREDENTIALS_FILE is None:
        await message.reply_text(
            "❌ **Google Drive is not configured.**\n\n"
            "Add a `[gdrive]` section with `credentials_file` and `folder_id` "
            "to `config.toml`, then restart the bot. The credentials file may "
            "be either an OAuth2 authorized-user JSON or a service-account key."
        )
        return

    reply = message.reply_to_message
    if reply is None and not filtered_args:
        await message.reply_text(
            "**Usage:**\n"
            "• Reply to a file with `/upload` → uploads to Telegram\n"
            f"• `/upload {_DOWNLOAD_DIR_HINT}/filename.ext` → uploads file to Telegram\n"
            f"• `/upload {_DOWNLOAD_DIR_HINT}/folder_name` → uploads folder contents to Telegram\n"
            "• `/upload https://example.com/file.zip` → downloads then uploads to Telegram\n"
            "• `/upload -gd` _(with any of the above)_ → uploads to Google Drive\n"
            f"• `/upload -gd {_DOWNLOAD_DIR_HINT}/folder_name` → mirrors folder to Google Drive\n"
            "• `/upload -tg` _(with any of the above)_ → uploads to Telegram (explicit)\n"
        )
        return

    chat_id = message.chat_id
    upload_id = uuid.uuid4().hex[:8]
    cancel_event = asyncio.Event()

    # Structured invocation log for operator visibility.
    _src_text = " ".join(filtered_args).strip()
    if reply is not None:
        _source_kind = "reply"
    elif _src_text.lower().startswith(("http://", "https://")):
        _source_kind = "url"
    elif reply is None and not _src_text:
        _source_kind = "unknown"
    else:
        _source_kind = "local"
    logger.info(
        "command=upload queued upload_id=%s dest=%s source_kind=%s"
        " source=%s user_id=%d chat_id=%d msg_id=%d",
        upload_id,
        dest,
        _source_kind,
        _src_text or "(reply)",
        message.from_user.id if message.from_user else 0,
        chat_id,
        message.id,
    )

    initial_entry: StatusEntry = {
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
        "bt_seeders": 0,
        "bt_leechers": 0,
    }
    state = get_chat_state(chat_id)
    task: asyncio.Task[None] = asyncio.create_task(
        _run_upload(client, message, upload_id, initial_entry, cancel_event, dest, filtered_args)
    )
    async with state.lock:
        state.generic_tasks[upload_id] = GenericTaskEntry(
            task=task,
            user_id=message.from_user.id if message.from_user else 0,
            kind="upload",
            cancel_event=cancel_event,
        )
    await task


async def _run_upload(
    client: Client,
    message: SafeMessage,
    upload_id: str,
    status_entry: StatusEntry,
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
        status_entry: Live :class:`StatusEntry` already registered in the
            shared per-chat panel by the caller.  Mutations to this dict are
            immediately reflected on the next panel refresh.
        cancel_event: Async event signalling the current operation should abort
            as soon as possible.
        dest: Upload destination — ``"tg"`` for Telegram or ``"gd"`` for
            Google Drive.
        args: Remaining command arguments after flag stripping (path or URL).

    Returns:
        None
    """
    reply = message.reply_to_message
    chat_id = message.chat_id
    state = get_chat_state(chat_id)

    file_path: Path | None = None
    file_name: str = ""
    temp_downloaded: bool = False
    cleanup_local_source_after_success: bool = False
    upload_succeeded: bool = False
    gid: str | None = None
    op_start: float = time.time()

    async def _update_panel(*, force: bool = False) -> None:
        """Refreshes the shared per-chat status panel.

        Lazily registers the status entry on the first call so the panel is
        only created once the operation has a real filename to display.

        Args:
            force: When ``True``, bypasses the shared edit rate limit.

        Returns:
            None
        """
        async with state.lock:
            if upload_id not in state.generic_entries:
                # First real update — register the entry and force immediate render.
                state.generic_entries[upload_id] = status_entry
                state.last_edit = 0.0
            elif force and state.status_message is None:
                state.last_edit = 0.0
            await refresh_status_message(client, chat_id, state, reply_to_message_id=message.id)

    async def _refresh_forced() -> None:
        await _update_panel(force=True)

    tg_download_progress = _make_transfer_progress_callback(
        status_entry=status_entry,
        cancel_event=cancel_event,
        refresh=_refresh_forced,
        started_at=op_start,
        status="downloading",
    )

    try:
        # ── Determine file source ───────────────────────────────────────────
        if reply is not None:
            media_name = _media_file_name(reply)
            if media_name is None:
                await message.reply_text("❌ The replied message contains no downloadable media.")
                return

            file_name = media_name
            status_entry["filename"] = file_name
            dest_path = str(_DOWNLOADS_DIR / file_name)

            reset_transfer_status(status_entry, status="downloading")
            await _update_panel(force=True)
            downloaded = await reply.download(file_name=dest_path, progress=tg_download_progress)
            _raise_if_cancelled(cancel_event, status_entry)
            file_path = Path(str(downloaded))
            temp_downloaded = True

        else:
            path_arg = " ".join(args)

            if path_arg.lower().startswith(("http://", "https://")):
                # ── URL mode via aria2c ───────────────────────────────────────
                if not validate_url(path_arg):
                    await message.reply_text(
                        "❌ **Invalid URL.** Only public HTTP/HTTPS URLs are permitted."
                    )
                    return

                if not is_available():
                    await message.reply_text(
                        "❌ **aria2c is not available.** URL downloads require the "
                        "aria2c daemon to be running."
                    )
                    return

                generator = match_generator(path_arg)
                if generator is not None:
                    status_entry["status"] = "processing"
                    status_entry["filename"] = generator.name
                    await _update_panel(force=True)
                resolved_link = await resolve_direct_link(path_arg, generator=generator)
                _raise_if_cancelled(cancel_event, status_entry)

                url_dl_start: float = time.time()

                try:
                    gid = await add_uri(
                        resolved_link["direct_url"],
                        headers=resolved_link["headers"],
                        out=resolved_link["filename"],
                    )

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
                    await _update_panel(force=True)

                    last_poll_status: Aria2Status = {}  # type: ignore[assignment]
                    aria2_state: str = ""
                    while True:
                        _raise_if_cancelled(cancel_event, status_entry)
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
                            status_entry["status"] = "downloading"
                            status_entry["progress_pct"] = completed_url * 100.0 / total_url
                            status_entry["current_bytes"] = float(completed_url)
                            status_entry["total_bytes"] = float(total_url)
                            status_entry["speed"] = float(speed_url)
                            status_entry["eta"] = (
                                (total_url - completed_url) / speed_url if speed_url > 0 else 0.0
                            )
                            status_entry["elapsed"] = time.time() - url_dl_start
                            await _update_panel()

                        await asyncio.sleep(_URL_POLL_INTERVAL_SECONDS)

                    # Handle terminal states.
                    if aria2_state == "error":
                        err_msg = (
                            str(last_poll_status.get("errorMessage", ""))
                            or f"error code {last_poll_status.get('errorCode', '?')}"
                        )
                        await message.reply_text(f"❌ **Download failed:** `{err_msg}`")
                        return

                    if aria2_state == "removed":
                        await message.reply_text("❌ **Download was cancelled.**")
                        return

                    # Locate the downloaded file.
                    aria2_dl_path = await filepath_from_aria2(last_poll_status)
                    if aria2_dl_path is None:
                        fresh_status = await tell_status(gid)
                        aria2_dl_path = await filepath_from_aria2(fresh_status)

                    if aria2_dl_path is None:
                        await message.reply_text("❌ **Downloaded file could not be located.**")
                        return

                    file_path = Path(aria2_dl_path)
                    file_name = file_path.name
                    if await _is_html_file(file_path):
                        # The link served an HTML page instead of a file:
                        # delete it and abort instead of uploading the page.
                        await cleanup_file(file_path, logger)
                        await message.reply_text(
                            "❌ **Download aborted:** the link returned an HTML page, "
                            "not a file. The downloaded HTML file was deleted."
                        )
                        return
                    temp_downloaded = True
                    logger.info(
                        "command=upload url_download_complete upload_id=%s gid=%s path=%s",
                        upload_id,
                        gid,
                        aria2_dl_path,
                    )

                except Exception as url_exc:
                    if gid is not None:
                        try:
                            await remove_download(gid)
                        except Exception:
                            pass
                    raise url_exc

            else:
                # ── Local path mode ───────────────────────────────────────────
                requested = _resolve_path_in_download_dir(path_arg)

                if requested is None:
                    await message.reply_text(
                        "❌ **Invalid path.** Only files inside the configured "
                        "download directory are permitted."
                    )
                    return

                # ── Folder branch ─────────────────────────────────────────────
                is_dir = await asyncio.to_thread(requested.is_dir)
                if is_dir:
                    await _upload_folder(
                        client,
                        message,
                        upload_id,
                        requested,
                        dest,
                        cancel_event,
                    )
                    return

                if not await is_file(requested):
                    await message.reply_text(f"❌ **File not found:** `{path_arg}`")
                    return

                file_path = requested
                file_name = requested.name
                cleanup_local_source_after_success = True

        # Update with the resolved filename before uploading.
        status_entry["filename"] = file_name

        # Narrow: all source branches above either set file_path or returned early.
        if not isinstance(file_path, Path):
            logger.error("file_path unresolved before upload — this should not happen")
            return

        # ── Upload to destination ────────────────────────────────────────────
        if dest == "gd":
            # ── Google Drive ──────────────────────────────────────────────────
            gd_start = time.time()
            reset_transfer_status(status_entry, status="uploading")
            await _update_panel(force=True)
            gd_progress = _make_transfer_progress_callback(
                status_entry=status_entry,
                cancel_event=cancel_event,
                refresh=_update_panel,
                started_at=gd_start,
                status="uploading",
            )

            result: DriveFileResult = await upload_to_drive(
                file_path=file_path,
                file_name=file_name,
                progress_callback=gd_progress,
                cancel_event=cancel_event,
            )
            _raise_if_cancelled(cancel_event, status_entry)

            # Fire a final progress update to ensure the bar renders at 100%.
            _final_size = int(result.get("size") or 0)
            if _final_size > 0:
                asyncio.create_task(gd_progress(_final_size, _final_size))

            await _update_panel(force=True)
            _raise_if_cancelled(cancel_event, status_entry)
            await set_public_permission(result["id"])

            size_bytes = int(result.get("size") or 0)
            gd_link = result.get("webViewLink", "") or ""
            gd_name = result.get("name") or file_name
            logger.info(
                "command=upload gd_complete upload_id=%s file_id=%s link=%s filename=%s chat_id=%d",
                upload_id,
                result.get("id", ""),
                gd_link,
                gd_name,
                chat_id,
            )
            elapsed_total = time.time() - gd_start
            success_lines = [
                "✅ **Uploaded to Google Drive!**",
                "",
            ]
            if size_bytes > 0:
                success_lines.append(f"📦 **Size:** {format_size(float(size_bytes))}")
            success_lines.append(f"⏱ **Time:** {format_duration(elapsed_total, style='compact')}")
            success_lines.append("")
            if gd_link:
                success_lines.append(f"1. [{gd_name}]({gd_link})")
            else:
                success_lines.append(f"1. `{gd_name}`")
            _raise_if_cancelled(cancel_event, status_entry)
            await message.reply_text("\n".join(success_lines))
            upload_succeeded = True

        else:
            # ── Telegram ──────────────────────────────────────────────────────
            tg_up_start = time.time()
            reset_transfer_status(status_entry, status="uploading")
            await _update_panel(force=True)
            tg_upload_progress = _make_transfer_progress_callback(
                status_entry=status_entry,
                cancel_event=cancel_event,
                refresh=_update_panel,
                started_at=tg_up_start,
                status="uploading",
            )

            safe_name = file_name.replace("/", "_")
            caption = f"📤 **{safe_name}**"
            media_type: MediaType = (
                _detect_tg_media_type(file_path) if UPLOAD_MODE == "smart" else "document"
            )
            metadata = await _probe_telegram_upload_metadata(
                file_path,
                display_name=safe_name,
                media_type=media_type,
            )

            _tg_up_sent: Message | None = None
            _fw_up_attempts: int = 0
            try:
                while True:
                    try:
                        _raise_if_cancelled(cancel_event, status_entry)
                        _tg_up_sent = await _send_telegram_media(
                            client,
                            chat_id=chat_id,
                            file_path=file_path,
                            file_name=safe_name,
                            caption=caption,
                            media_type=media_type,
                            progress=tg_upload_progress,
                            metadata=metadata,
                            reply_to_message_id=message.id,
                        )
                        break
                    except FloodWait as fw:
                        _fw_up_attempts += 1
                        if _fw_up_attempts > _FLOODWAIT_MAX_RETRIES:
                            raise
                        _fw_up_secs: int = fw.value if isinstance(fw.value, int) else 0
                        status_entry["status"] = "error"
                        status_entry["error_msg"] = (
                            f"FloodWait — retrying in {_fw_up_secs}s"
                            f" ({_fw_up_attempts}/{_FLOODWAIT_MAX_RETRIES})"
                        )
                        await _update_panel(force=True)
                        await asyncio.sleep(_fw_up_secs)
                        _raise_if_cancelled(cancel_event, status_entry)
                        status_entry["status"] = "uploading"
                        status_entry["error_msg"] = ""
                        await _update_panel(force=True)
            finally:
                thumbnail_path = metadata["thumbnail_path"]
                if thumbnail_path is not None:
                    await cleanup_file(Path(thumbnail_path), logger)

            _raise_if_cancelled(cancel_event, status_entry)
            elapsed_total = time.time() - tg_up_start
            tg_link = _tg_message_link(chat_id, _tg_up_sent.id) if _tg_up_sent else ""
            up_size = int(status_entry["total_bytes"])
            logger.info(
                "command=upload tg_complete upload_id=%s msg_id=%d link=%s"
                " filename=%s size=%d chat_id=%d",
                upload_id,
                _tg_up_sent.id if _tg_up_sent else 0,
                tg_link,
                safe_name,
                up_size,
                chat_id,
            )
            success_lines = [
                "✅ **Uploaded to Telegram!**",
                "",
            ]
            if up_size > 0:
                success_lines.append(f"📦 **Size:** {format_size(float(up_size))}")
            success_lines.append(f"⏱ **Time:** {format_duration(elapsed_total, style='compact')}")
            success_lines.append("")
            if tg_link:
                success_lines.append(f"1. [{safe_name}]({tg_link})")
            else:
                success_lines.append(f"1. `{safe_name}`")
            _raise_if_cancelled(cancel_event, status_entry)
            await message.reply_text("\n".join(success_lines))
            upload_succeeded = True

    except asyncio.CancelledError:
        logger.info(
            "command=upload cancelled upload_id=%s dest=%s chat_id=%d",
            upload_id,
            dest,
            chat_id,
        )
        # Best-effort cleanup for URL downloads still in progress.
        if gid is not None:
            try:
                await remove_download(gid)
            except Exception:
                pass
        # Signal the Drive upload coroutine to abort after its current chunk.
        cancel_event.set()
        await message.reply_text("🚫 **Upload cancelled.**")
        # Do not re-raise — let the finally block run cleanly.
    except Exception as exc:
        logger.error("Unexpected upload error: %s", exc, exc_info=True)
        status_entry["status"] = "error"
        status_entry["error_msg"] = str(exc)[:100]
        await _update_panel(force=True)
    finally:
        if file_path is not None and (
            temp_downloaded or (upload_succeeded and cleanup_local_source_after_success)
        ):
            await cleanup_file(file_path, logger)
        # Deregister from active uploads and shared panel.
        async with state.lock:
            state.generic_tasks.pop(upload_id, None)
            state.generic_entries.pop(upload_id, None)
            if not state.entries and not state.generic_entries and state.status_message is not None:
                try:
                    await state.status_message.delete()
                except Exception:
                    pass
                state.status_message = None
            elif state.generic_entries or state.entries:
                state.last_edit = 0.0
                try:
                    await refresh_status_message(client, chat_id, state)
                except Exception:
                    pass


@command(
    "gdlist",
    category="Media",
    description=(
        "List files and folders in the configured Google Drive folder. "
        "Optionally pass a search term to filter by name."
    ),
    plugin="upload",
    usage="[search term]",
    aliases=["gdl"],
)
async def gdlist_command(client: Client, message: SafeMessage) -> None:
    """Lists the contents of the configured Google Drive folder.

    When called without arguments all direct children of ``GDRIVE_FOLDER_ID``
    are listed (folders first, then files, ordered by natural name).  When an
    argument is supplied the results are filtered to items whose name contains
    the given substring using the Drive ``name contains`` query predicate.

    Results are displayed as a numbered list with inline keyboard navigation
    buttons when the folder has more than one page of items.

    Args:
        client: Active bot client (unused; required by handler signature).
        message: Incoming command message.

    Returns:
        None
    """
    _ = client  # required by handler signature; unused here

    if GDRIVE_CREDENTIALS_FILE is None:
        await message.reply_text(
            "❌ **Google Drive is not configured.**\n\n"
            "Add a `[gdrive]` section with `credentials_file` and `folder_id` "
            "to `config.toml`, then restart the bot. The credentials file may "
            "be either an OAuth2 authorized-user JSON or a service-account key."
        )
        return

    if GDRIVE_FOLDER_ID is None:
        await message.reply_text(
            "❌ **No Drive folder configured.**\n\n"
            "Set `folder_id` in the `[gdrive]` section of `config.toml`."
        )
        return

    search: str | None = " ".join(message.args) or None
    status_msg = await message.reply_text("⏳ **Fetching...**")

    try:
        items, next_page_token = await list_drive_folder(GDRIVE_FOLDER_ID, search=search)
    except RuntimeError as exc:
        await status_msg.edit_text(f"❌ **Drive API error:** `{str(exc)[:300]}`")
        return

    if not items:
        if search is not None:
            await status_msg.edit_text(f'📂 No results for "{search}".')
        else:
            await status_msg.edit_text("📂 No files found.")
        return

    short_id = uuid.uuid4().hex[:8]
    _gdlist_sessions[short_id] = _GdlistSession(
        folder_id=GDRIVE_FOLDER_ID,
        search=search,
        user_id=message.from_user.id if message.from_user else 0,
        page_num=1,
        page_token_stack=[None],
    )

    text = _build_gdlist_text(items, page_num=1, search=search)
    keyboard = _build_gdlist_keyboard(short_id, next_page_token, has_prev=False)
    await status_msg.edit_text(text, reply_markup=keyboard, disable_web_page_preview=True)


@on_callback_query(
    r"^gdlist:(next|prev):([a-f0-9]{8}):(.*)$",
)
async def gdlist_page_callback(client: Client, query: SafeCallbackQuery) -> None:
    """Handles Next / Prev page navigation for /gdlist.

    Parses the callback data to extract the direction, session ID, and the
    Drive page token for the target page.  Updates the session's
    ``page_token_stack`` and ``page_num``, fetches the new page from Drive,
    and edits the original message with the refreshed listing.

    Args:
        client: Active bot client (unused; required by handler signature).
        query: Incoming callback query from a /gdlist pagination button.

    Returns:
        None
    """
    _ = client  # required by handler signature; unused here

    m = query.matches[0]
    direction: str = m.group(1)
    short_id: str = m.group(2)
    page_token_str: str = m.group(3)

    session = _gdlist_sessions.get(short_id)
    if session is None:
        await query.answer("Session expired.", show_alert=True)
        return

    if query.from_user is None or query.from_user.id != session["user_id"]:
        await query.answer("This session belongs to another user.", show_alert=True)
        return

    page_token: str | None = page_token_str if page_token_str else None
    page_token_stack = session["page_token_stack"]

    if direction == "next":
        page_token_stack.append(page_token)
        session["page_num"] += 1
    else:
        # prev — pop the current page token; the previous page's token
        # is now at the top of the stack.
        if len(page_token_stack) > 1:
            page_token_stack.pop()
        session["page_num"] = max(1, session["page_num"] - 1)

    try:
        items, next_page_token = await list_drive_folder(
            session["folder_id"],
            search=session["search"],
            page_token=page_token,
        )
    except RuntimeError as exc:
        await query.answer(f"Drive API error: {str(exc)[:200]}", show_alert=True)
        return

    has_prev = len(page_token_stack) > 1
    prev_token: str | None = page_token_stack[-2] if len(page_token_stack) > 1 else None

    text = _build_gdlist_text(items, page_num=session["page_num"], search=session["search"])
    keyboard = _build_gdlist_keyboard(
        short_id,
        next_page_token,
        has_prev=has_prev,
        prev_token=prev_token,
    )
    await query.message.edit_text(text, reply_markup=keyboard, disable_web_page_preview=True)
    await query.answer()


# Regex patterns for supported Google Drive share-link formats.
# Group 1 always captures the Drive item ID.
_GDRIVE_LINK_PATTERNS: list[re.Pattern[str]] = [
    # https://drive.google.com/file/d/<id>/view  (and similar suffixes)
    re.compile(r"drive\.google\.com/file/d/([A-Za-z0-9_-]+)"),
    # https://drive.google.com/open?id=<id>
    re.compile(r"drive\.google\.com/open\?(?:[^&]*&)*id=([A-Za-z0-9_-]+)"),
    # https://drive.google.com/drive/folders/<id>
    re.compile(r"drive\.google\.com/drive/folders/([A-Za-z0-9_-]+)"),
    # https://drive.google.com/drive/folders?id=<id>
    re.compile(r"drive\.google\.com/drive/folders\?(?:[^&]*&)*id=([A-Za-z0-9_-]+)"),
]


def _extract_gdrive_id(raw: str) -> tuple[str, str | None]:
    """Normalizes a raw argument into a Drive item ID.

    If ``raw`` does not reference ``drive.google.com`` it is treated as a
    plain item ID and returned unchanged.  Otherwise the supported share-link
    patterns are tried in order and the extracted ID is returned.  When the
    input looks like a Drive URL but matches no known pattern the second
    element of the returned tuple carries a user-facing error string.

    Args:
        raw: The raw text argument supplied by the user.

    Returns:
        A ``(item_id_or_empty, error_or_None)`` tuple.  When the error
        element is not ``None`` the caller should surface it and abort.
    """
    if "drive.google.com" not in raw:
        return raw, None

    for pattern in _GDRIVE_LINK_PATTERNS:
        m = pattern.search(raw)
        if m:
            return m.group(1), None

    return "", (
        "❌ **Unsupported Drive link format.**\n"
        "Accepted formats:\n"
        "• `drive.google.com/file/d/<id>/view`\n"
        "• `drive.google.com/open?id=<id>`\n"
        "• `drive.google.com/drive/folders/<id>`\n"
        "• `drive.google.com/drive/folders?id=<id>`"
    )


@command(
    "gddel",
    category="Media",
    description="Delete a file or folder from Google Drive by its file ID or share link.",
    plugin="upload",
    usage="<fileId | driveLink>",
    aliases=["gdd"],
    extra_filters=admin_filter,
)
async def gddel_command(client: Client, message: SafeMessage) -> None:
    """Permanently deletes a Google Drive file or folder.

    Accepts either a raw Drive item ID or a standard Google Drive share link
    (file or folder).  Validates configuration, normalizes the argument to a
    plain item ID, fetches the file's name and size for the confirmation
    reply, then issues a Drive API delete request.  No confirmation step is
    shown — deletion is immediate.

    Args:
        client: Active bot client (unused; required by handler signature).
        message: Incoming command message whose first argument is a Drive
            item ID or a supported Google Drive share link.

    Returns:
        None
    """
    _ = client  # required by handler signature; unused here

    if GDRIVE_CREDENTIALS_FILE is None:
        await message.reply_text(
            "❌ **Google Drive is not configured.**\n\n"
            "Add a `[gdrive]` section with `credentials_file` to `config.toml`, "
            "then restart the bot. The credentials file may be either an "
            "OAuth2 authorized-user JSON or a service-account key."
        )
        return

    raw_arg: str = " ".join(message.args).strip()
    if not raw_arg:
        await message.reply_text(
            "**Usage:** `/gddel <fileId | driveLink>`\n"
            "Provide a Google Drive file ID or a share link to delete."
        )
        return

    file_id, link_error = _extract_gdrive_id(raw_arg)
    if link_error is not None:
        await message.reply_text(link_error)
        return

    try:
        name, size_str = await delete_drive_file(file_id)
    except FileNotFoundError:
        await message.reply_text(
            f"❌ **File not found:** No file with ID `{file_id}` exists in Drive."
        )
        return
    except PermissionError as exc:
        await message.reply_text(f"❌ **Permission denied:** `{exc}`")
        return
    except RuntimeError as exc:
        await message.reply_text(f"❌ **Drive API error:** `{str(exc)[:300]}`")
        return

    size_display = format_size(int(size_str)) if size_str else "—"
    await message.reply_text(
        "🗑️ **Deleted successfully.**\n"
        f"**Filename:** `{name}`\n"
        f"**ID:** `{file_id}`\n"
        f"**Size:** {size_display}"
    )

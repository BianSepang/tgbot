"""Upload command handler — sends files to Telegram or Google Drive."""

import asyncio
import logging
import mimetypes
import re
import time
import uuid
from pathlib import Path
from typing import TypedDict

from pyrogram import Client
from pyrogram.errors import FloodWait
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardButtonBuy,
    InlineKeyboardMarkup,
    Message,
)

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
    filename_from_aria2,
    filepath_from_aria2,
    get_chat_state,
    get_option,
    is_available,
    refresh_status_message,
    remove_download,
    tell_status,
)
from utils.download_upload import (
    StatusEntry,
    cleanup_file,
    format_duration,
    format_size,
)
from utils.fileio import is_file
from utils.gdrive_client import (
    DriveFileResult,
    DriveListItem,
    create_drive_folder,
    delete_drive_file,
    list_drive_folder,
    set_public_permission,
    upload_to_drive,
)
from utils.ytdl_utils import extract_video_thumbnail, ffprobe_metadata, validate_url

logger = logging.getLogger(__name__)

# Path to the configured download directory, resolved at import time.
_DOWNLOADS_DIR: Path = DOWNLOAD_DIR_PATH
try:
    _DOWNLOAD_DIR_HINT = str(_DOWNLOADS_DIR.relative_to(Path.cwd()))
except ValueError:
    _DOWNLOAD_DIR_HINT = str(_DOWNLOADS_DIR)

_URL_POLL_INTERVAL_SECONDS: float = 3.0
_FLOODWAIT_MAX_RETRIES: int = 3


def _raise_if_cancelled(
    cancel_event: asyncio.Event,
    status_entry: StatusEntry | None = None,
) -> None:
    """Raises ``CancelledError`` once an upload cancellation has been requested.

    Args:
        cancel_event: Event set by the cancel command.
        status_entry: Optional status entry to mark as cancelled before aborting.

    Returns:
        None

    Raises:
        asyncio.CancelledError: If the cancel event has been set.
    """
    if not cancel_event.is_set():
        return
    if status_entry is not None:
        status_entry["status"] = "cancelled"
        status_entry["error_msg"] = ""
    raise asyncio.CancelledError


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


def _resolve_path_in_download_dir(raw_path: str) -> Path | None:
    """Resolves a user-supplied path and confines it to the download dir."""

    requested = Path(raw_path).expanduser()
    candidates = (
        [requested]
        if requested.is_absolute()
        else [
            (Path.cwd() / requested),
            (_DOWNLOADS_DIR / requested),
        ]
    )

    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved == _DOWNLOADS_DIR or resolved.is_relative_to(_DOWNLOADS_DIR):
            return resolved
    return None


def _build_gdlist_text(
    items: list[DriveListItem],
    page_num: int,
    search: str | None = None,
) -> str:
    """Formats a page of Drive listing results into a Telegram Markdown message.

    Produces a tight numbered list where each entry spans three lines:
    the item number with icon and clickable name, a bold ``ID:`` label with
    the Drive file ID in monospace, and a bold ``Size:`` label with the
    human-readable file size (or an em-dash for folders and items without a
    known binary size).

    Args:
        items: List of :class:`DriveListItem` dicts to render.
        page_num: Current 1-based page number shown in the header.
        search: Active search term to display in the header, or ``None``.

    Returns:
        A Pyrogram Markdown string ready to be sent as a message.
    """
    header = f"📂 **Google Drive** — Page {page_num}"
    if search is not None:
        header += f' | Search: "{search}"'
    lines: list[str] = [header, ""]
    for n, item in enumerate(items, start=1):
        is_folder = item["mimeType"] == "application/vnd.google-apps.folder"
        icon = "📁" if is_folder else "📄"
        if not is_folder and item["size"]:
            try:
                size_str = format_size(int(item["size"]))
            except ValueError:
                size_str = "—"
        else:
            size_str = "—"
        lines.append(f"{n}. {icon} [{item['name']}]({item['webViewLink']})")
        lines.append(f"   **ID:** `{item['id']}`")
        lines.append(f"   **Size:** {size_str}")
    return "\n".join(lines)


def _build_gdlist_keyboard(
    short_id: str,
    next_page_token: str | None,
    *,
    has_prev: bool,
    prev_token: str | None = None,
) -> InlineKeyboardMarkup | None:
    """Builds the inline keyboard for /gdlist pagination.

    Returns ``None`` when neither a previous nor a next page exists, so the
    caller can skip attaching a keyboard entirely.

    Args:
        short_id: 8-character hex session identifier embedded in callback data.
        next_page_token: Drive page token for the following page, or ``None``
            when the current page is the last.
        has_prev: ``True`` when a previous page is available.
        prev_token: Drive page token to re-fetch the previous page.  Only
            used when ``has_prev`` is ``True``; may be ``None`` for page 1.

    Returns:
        An :class:`InlineKeyboardMarkup` with a single row of Prev / Next
        buttons, or ``None`` when no navigation is possible.
    """
    row: list[InlineKeyboardButton | InlineKeyboardButtonBuy] = []
    if has_prev:
        row.append(
            InlineKeyboardButton(
                "◀ Prev",
                callback_data=f"gdlist:prev:{short_id}:{prev_token or ''}",
            )
        )
    if next_page_token is not None:
        row.append(
            InlineKeyboardButton(
                "Next ▶",
                callback_data=f"gdlist:next:{short_id}:{next_page_token}",
            )
        )
    if not row:
        return None
    return InlineKeyboardMarkup([row])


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


def _tg_message_link(chat_id: int, message_id: int) -> str:
    """Builds a clickable Telegram deep link to a specific message.

    Strips the ``-100`` prefix from supergroup / channel chat IDs so the
    resulting URL uses the bare numeric ID as expected by ``t.me/c``.

    Args:
        chat_id: Telegram chat identifier (may carry the ``-100`` prefix).
        message_id: Telegram message identifier.

    Returns:
        A ``https://t.me/c/<chat_id>/<message_id>`` URL string.
    """
    raw = str(chat_id)
    if raw.startswith("-100"):
        raw = raw[4:]
    return f"https://t.me/c/{raw}/{message_id}"


def _natural_sort_key(path: Path) -> list[int | str]:
    """Produces a sort key that orders numeric segments numerically.

    Splits the filename into alternating non-digit / digit chunks so that
    e.g. ``file_2`` sorts before ``file_10``.

    Args:
        path: File or directory path whose name is to be sorted.

    Returns:
        A list of ``str`` and ``int`` parts suitable for use as a ``key=``
        argument in :func:`sorted`.
    """
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", path.name.lower())]


def _collect_folder_files(folder_path: Path) -> list[tuple[Path, str]]:
    """Walks a directory tree depth-first and returns all non-symlink files.

    The tree is traversed alphabetically (case-insensitive) at every level.
    Symbolic links are skipped to prevent loops and path-escape exploits.
    Zero-byte files are included in the result list; callers are responsible
    for deciding whether to skip them.

    Args:
        folder_path: Absolute path of the root directory to walk.

    Returns:
        A list of ``(absolute_path, relative_posix_path)`` tuples, ordered
        depth-first alphabetically.  The relative path is relative to
        ``folder_path`` and uses forward slashes on all platforms.
    """
    results: list[tuple[Path, str]] = []

    def _walk(current: Path, rel_prefix: str) -> None:
        try:
            entries = sorted(current.iterdir(), key=_natural_sort_key)
        except PermissionError:
            logger.warning("Permission denied reading directory: %s", current)
            return
        for entry in entries:
            if entry.is_symlink():
                continue
            rel = f"{rel_prefix}{entry.name}" if rel_prefix else entry.name
            if entry.is_dir():
                _walk(entry, f"{rel}/")
            elif entry.is_file():
                results.append((entry, rel))

    _walk(folder_path, "")
    return results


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
    chat_id = message.chat.id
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
    async with state.lock:
        state.generic_entries[upload_id] = current_entry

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
            await refresh_status_message(client, chat_id, state)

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
        current_entry["status"] = "pending"
        current_entry["progress_pct"] = 0.0
        current_entry["current_bytes"] = 0.0
        current_entry["total_bytes"] = 0.0
        current_entry["speed"] = 0.0
        current_entry["eta"] = 0.0
        current_entry["elapsed"] = 0.0
        current_entry["error_msg"] = ""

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

        # ── Per-file progress callback ────────────────────────────────────
        _f_start = time.time()
        _f_last_state: list[float] = [0.0, _f_start]  # [last_bytes, last_tick]

        async def _file_progress(
            current: int,
            total: int,
            _idx: int = file_idx,
            _start: float = _f_start,
            _state: list[float] = _f_last_state,
        ) -> None:
            """Updates the rolling StatusEntry during a per-file upload.

            Args:
                current: Bytes transferred so far.
                total: Total file size in bytes.
                _idx: Zero-based file index (bound at definition time via
                    default argument).
                _start: Upload start timestamp (bound at definition time).
                _state: Mutable two-element list ``[last_bytes, last_tick]``
                    shared between invocations to compute instantaneous speed.

            Returns:
                None
            """
            _raise_if_cancelled(cancel_event, current_entry)
            now = time.time()
            tick_delta = now - _state[1]
            elapsed = now - _start
            last_bytes = _state[0]
            speed = (
                (current - last_bytes) / tick_delta
                if tick_delta > 0
                else (current / elapsed if elapsed > 0 else 0.0)
            )
            _state[0] = float(current)
            _state[1] = now
            pct = current * 100.0 / total if total > 0 else 0.0
            eta = (total - current) / speed if speed > 0 and total > current else 0.0
            current_entry["progress_pct"] = pct
            current_entry["current_bytes"] = float(current)
            current_entry["total_bytes"] = float(total)
            current_entry["speed"] = speed
            current_entry["eta"] = eta
            current_entry["elapsed"] = elapsed
            await _refresh_panel(_idx)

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
                    progress_callback=_file_progress,
                    cancel_event=cancel_event,
                )
                _raise_if_cancelled(cancel_event, current_entry)
                _item_link = gd_result.get("webViewLink", "") or ""

            else:
                # ── Telegram send ───────────────────────────────────────────
                safe_rel = file_abs.name
                caption = f"📤 **{rel}**"
                media_type = (
                    _detect_tg_media_type(file_abs) if UPLOAD_MODE == "smart" else "document"
                )

                # Probe metadata and extract thumbnail for video/audio sends.
                try:
                    _f_probe = await ffprobe_metadata(str(file_abs))
                except Exception:
                    logger.warning("ffprobe failed for '%s'; skipping metadata.", rel)
                    _f_probe = {
                        "duration": None,
                        "width": None,
                        "height": None,
                        "title": None,
                        "performer": None,
                    }
                _f_vthumb: str | None = None
                if media_type == "video":
                    try:
                        _f_vthumb = await extract_video_thumbnail(str(file_abs))
                    except Exception:
                        logger.warning("Thumbnail extraction failed for '%s'.", rel)
                _bound_dur: int = _f_probe["duration"] if _f_probe["duration"] is not None else 0
                _bound_w: int = _f_probe["width"] if _f_probe["width"] is not None else 0
                _bound_h: int = _f_probe["height"] if _f_probe["height"] is not None else 0
                _bound_perf: str | None = _f_probe["performer"]
                _bound_trk: str | None = _f_probe["title"]

                _bound_abs = file_abs
                _bound_rel = safe_rel
                _bound_cap = caption

                async def _send_tg(
                    mt: str,
                    _fabs: Path = _bound_abs,
                    _frel: str = _bound_rel,
                    _fcap: str = _bound_cap,
                    _fdur: int = _bound_dur,
                    _fw: int = _bound_w,
                    _fh: int = _bound_h,
                    _fperf: str | None = _bound_perf,
                    _ftrk: str | None = _bound_trk,
                    _fthumb: str | None = _f_vthumb,
                ) -> Message | None:
                    """Sends a file to Telegram using the appropriate send method.

                    Falls back to ``send_document`` when the primary typed send
                    fails for any reason.

                    Args:
                        mt: Media type string — ``"video"``, ``"audio"``,
                            ``"photo"``, or ``"document"``.
                        _fabs: Absolute file path (bound at definition time).
                        _frel: Safe relative path used as filename (bound at
                            definition time).
                        _fcap: Message caption (bound at definition time).
                        _fdur: Duration in seconds (bound at definition time).
                        _fw: Video width in pixels (bound at definition time).
                        _fh: Video height in pixels (bound at definition time).
                        _fperf: Performer / artist tag (bound at definition time).
                        _ftrk: Track title tag (bound at definition time).
                        _fthumb: Thumbnail file path (bound at definition time).

                    Returns:
                        The sent Pyrogram ``Message`` object.
                    """
                    match mt:
                        case "video":
                            return await client.send_video(
                                chat_id=chat_id,
                                video=str(_fabs),
                                file_name=_frel,
                                caption=_fcap,
                                duration=_fdur,
                                width=_fw,
                                height=_fh,
                                supports_streaming=True,
                                thumb=_fthumb,  # pyright: ignore[reportArgumentType]
                                progress=_file_progress,
                            )
                        case "audio":
                            return await client.send_audio(
                                chat_id=chat_id,
                                audio=str(_fabs),
                                file_name=_frel,
                                caption=_fcap,
                                duration=_fdur,
                                performer=_fperf,  # pyright: ignore[reportArgumentType]
                                title=_ftrk,  # pyright: ignore[reportArgumentType]
                                progress=_file_progress,
                            )
                        case "photo":
                            return await client.send_photo(
                                chat_id=chat_id,
                                photo=str(_fabs),
                                caption=_fcap,
                                progress=_file_progress,
                            )
                        case _:
                            return await client.send_document(
                                chat_id=chat_id,
                                document=str(_fabs),
                                file_name=_frel,
                                caption=_fcap,
                                progress=_file_progress,
                            )

                _tg_sent: Message | None = None
                _fw_attempts: int = 0
                try:
                    while True:
                        try:
                            _raise_if_cancelled(cancel_event, current_entry)
                            try:
                                _tg_sent = await _send_tg(media_type)
                            except FloodWait:
                                raise
                            except Exception:
                                if media_type != "document":
                                    _tg_sent = await _send_tg("document")
                                else:
                                    raise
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
                    if _f_vthumb is not None:
                        await cleanup_file(Path(_f_vthumb), logger)
                _item_link = _tg_message_link(chat_id, _tg_sent.id) if _tg_sent else ""

            total_bytes_done += file_size.st_size
            current_entry["status"] = "complete"
            current_entry["progress_pct"] = 100.0
            success_count += 1
            success_items.append((rel, _item_link))
            if file_idx == total_files - 1:
                await _refresh_panel(file_idx, force=True)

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


def _collect_all_subdirs(folder_path: Path) -> list[str]:
    """Collects all sub-directory relative paths within a directory tree.

    Traverses the tree depth-first alphabetically.  Symbolic links are
    skipped to prevent loops.

    Args:
        folder_path: Root directory to walk.

    Returns:
        A list of relative Posix-style directory paths (no trailing slash),
        e.g. ``["subdir", "subdir/nested"]``.
    """
    results: list[str] = []

    def _walk(current: Path, rel_prefix: str) -> None:
        try:
            entries = sorted(current.iterdir(), key=_natural_sort_key)
        except PermissionError:
            return
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                rel = f"{rel_prefix}{entry.name}"
                results.append(rel)
                _walk(entry, f"{rel}/")

    _walk(folder_path, "")
    return results


def get_active_upload_ids(chat_id: int) -> list[str]:
    """Returns a list of active upload IDs for the given chat.

    Args:
        chat_id: Telegram chat identifier.

    Returns:
        List of short hex upload ID strings.
    """
    state = get_chat_state(chat_id)
    return [
        upload_id
        for upload_id, op in state.generic_tasks.items()
        if op.kind == "upload" and not op.task.done()
    ]


async def cancel_upload(chat_id: int, upload_id: str) -> bool:
    """Cancels an active /upload operation by its short ID.

    Args:
        chat_id: Telegram chat identifier.
        upload_id: Short hex upload ID shown in the status message.

    Returns:
        ``True`` if the upload was found and its task cancelled, ``False`` otherwise.
    """
    state = get_chat_state(chat_id)
    op = state.generic_tasks.get(upload_id)
    if op is None or op.kind != "upload" or op.task.done():
        return False
    if op.cancel_event is not None:
        op.cancel_event.set()
    op.task.cancel()
    return True


@command(
    "upload",
    category="Media",
    description=(
        "Upload a file or folder to Telegram (default) or Google Drive with -gd flag. "
        "Supports reply to file, local path/folder in the configured download directory, or URL."
    ),
    plugin="upload",
    usage="[-gd|-tg] [reply to file | <path in download_dir> | <folder in download_dir> | <https://url>]",
    extra_filters=admin_filter,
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

    chat_id = message.chat.id
    upload_id = uuid.uuid4().hex[:8]
    cancel_event = asyncio.Event()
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
    async with state.lock:
        state.generic_entries[upload_id] = initial_entry
        if state.status_message is not None:
            try:
                await state.status_message.delete()
            except Exception:
                pass
            state.status_message = None
        state.last_edit = 0.0
        await refresh_status_message(client, chat_id, state, reply_to_message_id=message.id)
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
    chat_id = message.chat.id
    state = get_chat_state(chat_id)

    file_path: Path | None = None
    file_name: str = ""
    temp_downloaded: bool = False
    gid: str | None = None
    op_start: float = time.time()

    async def _update_panel(*, force: bool = False) -> None:
        """Refreshes the shared per-chat status panel.

        Args:
            force: When ``True``, bypasses the shared edit rate limit.

        Returns:
            None
        """
        async with state.lock:
            if force and state.status_message is None:
                state.last_edit = 0.0
            await refresh_status_message(client, chat_id, state)

    # Rate-limited state for the TG-reply download progress callback.
    _dl_last_bytes: int = 0
    _dl_last_tick: float = op_start

    async def _tg_dl_progress(current: int, total: int) -> None:
        """Updates the status panel during a Telegram-reply download.

        Args:
            current: Bytes downloaded so far.
            total: Total file size in bytes.

        Returns:
            None
        """
        _raise_if_cancelled(cancel_event, status_entry)
        nonlocal _dl_last_bytes, _dl_last_tick

        now = time.time()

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
        await _update_panel(force=True)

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

            status_entry["status"] = "downloading"
            await _update_panel(force=True)
            downloaded = await reply.download(file_name=dest_path, progress=_tg_dl_progress)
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
                            pct_url = completed_url * 100.0 / total_url
                            eta_url = (
                                (total_url - completed_url) / speed_url if speed_url > 0 else 0.0
                            )
                            elapsed_url = time.time() - url_dl_start
                            status_entry["status"] = "downloading"
                            status_entry["progress_pct"] = pct_url
                            status_entry["current_bytes"] = float(completed_url)
                            status_entry["total_bytes"] = float(total_url)
                            status_entry["speed"] = float(speed_url)
                            status_entry["eta"] = eta_url
                            status_entry["elapsed"] = elapsed_url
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

        # Update with the resolved filename before uploading.
        status_entry["filename"] = file_name

        # ── Upload to destination ────────────────────────────────────────────
        if dest == "gd":
            # ── Google Drive ──────────────────────────────────────────────────
            gd_start: float = time.time()
            gd_last_bytes: int = 0
            gd_last_tick: float = gd_start

            status_entry["status"] = "uploading"
            status_entry["progress_pct"] = 0.0
            status_entry["current_bytes"] = 0.0
            status_entry["total_bytes"] = 0.0
            status_entry["speed"] = 0.0
            status_entry["eta"] = 0.0
            status_entry["elapsed"] = 0.0
            await _update_panel(force=True)

            async def _gd_progress(current: int, total: int) -> None:
                """Updates the status panel during a Google Drive upload.

                Args:
                    current: Bytes uploaded so far.
                    total: Total file size in bytes.

                Returns:
                    None
                """
                _raise_if_cancelled(cancel_event, status_entry)
                nonlocal gd_last_bytes, gd_last_tick

                now = time.time()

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
                await _update_panel()

            result: DriveFileResult = await upload_to_drive(
                file_path=file_path,
                file_name=file_name,
                progress_callback=_gd_progress,
                cancel_event=cancel_event,
            )
            _raise_if_cancelled(cancel_event, status_entry)

            # Fire a final progress update to ensure the bar renders at 100%.
            _final_size = int(result.get("size") or 0)
            if _final_size > 0:
                asyncio.create_task(_gd_progress(_final_size, _final_size))

            await _update_panel(force=True)
            _raise_if_cancelled(cancel_event, status_entry)
            await set_public_permission(result["id"])

            size_bytes = int(result.get("size") or 0)
            gd_link = result.get("webViewLink", "") or ""
            gd_name = result.get("name") or file_name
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

        else:
            # ── Telegram ──────────────────────────────────────────────────────
            tg_up_start: float = time.time()
            tg_up_last_bytes: int = 0
            tg_up_last_tick: float = tg_up_start

            status_entry["status"] = "uploading"
            status_entry["progress_pct"] = 0.0
            status_entry["current_bytes"] = 0.0
            status_entry["total_bytes"] = 0.0
            status_entry["speed"] = 0.0
            status_entry["eta"] = 0.0
            status_entry["elapsed"] = 0.0
            await _update_panel(force=True)

            async def _tg_up_progress(current: int, total: int) -> None:
                """Updates the status panel during a Telegram upload.

                Args:
                    current: Bytes uploaded so far.
                    total: Total file size in bytes.

                Returns:
                    None
                """
                _raise_if_cancelled(cancel_event, status_entry)
                nonlocal tg_up_last_bytes, tg_up_last_tick

                now = time.time()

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
                await _update_panel()

            safe_name = file_name.replace("/", "_")
            caption = f"📤 **{safe_name}**"
            media_type = _detect_tg_media_type(file_path) if UPLOAD_MODE == "smart" else "document"

            # Probe for metadata and extract a thumbnail for video sends.
            try:
                _probe = await ffprobe_metadata(str(file_path))
            except Exception:
                logger.warning("ffprobe failed for '%s'; proceeding without metadata.", safe_name)
                _probe = {
                    "duration": None,
                    "width": None,
                    "height": None,
                    "title": None,
                    "performer": None,
                }
            _tg_thumb: str | None = None
            if media_type == "video":
                try:
                    _tg_thumb = await extract_video_thumbnail(str(file_path))
                except Exception:
                    logger.warning("Thumbnail extraction failed for '%s'.", safe_name)
            _dur: int = _probe["duration"] if _probe["duration"] is not None else 0
            _w: int = _probe["width"] if _probe["width"] is not None else 0
            _h: int = _probe["height"] if _probe["height"] is not None else 0
            _perf: str | None = _probe["performer"]
            _trk: str | None = _probe["title"]

            _tg_up_sent: Message | None = None
            _fw_up_attempts: int = 0
            try:
                while True:
                    try:
                        _raise_if_cancelled(cancel_event, status_entry)
                        match media_type:
                            case "video":
                                try:
                                    _tg_up_sent = await client.send_video(
                                        chat_id=chat_id,
                                        video=str(file_path),
                                        file_name=safe_name,
                                        caption=caption,
                                        duration=_dur,
                                        width=_w,
                                        height=_h,
                                        supports_streaming=True,
                                        thumb=_tg_thumb,  # pyright: ignore[reportArgumentType]
                                        reply_to_message_id=message.id,  # pyright: ignore[reportArgumentType]
                                        progress=_tg_up_progress,
                                    )
                                except FloodWait:
                                    raise
                                except Exception:
                                    _tg_up_sent = await client.send_video(
                                        chat_id=chat_id,
                                        video=str(file_path),
                                        file_name=safe_name,
                                        caption=caption,
                                        duration=_dur,
                                        width=_w,
                                        height=_h,
                                        supports_streaming=True,
                                        thumb=_tg_thumb,  # pyright: ignore[reportArgumentType]
                                        progress=_tg_up_progress,
                                    )
                            case "audio":
                                try:
                                    _tg_up_sent = await client.send_audio(
                                        chat_id=chat_id,
                                        audio=str(file_path),
                                        file_name=safe_name,
                                        caption=caption,
                                        duration=_dur,
                                        performer=_perf,  # pyright: ignore[reportArgumentType]
                                        title=_trk,  # pyright: ignore[reportArgumentType]
                                        reply_to_message_id=message.id,  # pyright: ignore[reportArgumentType]
                                        progress=_tg_up_progress,
                                    )
                                except FloodWait:
                                    raise
                                except Exception:
                                    _tg_up_sent = await client.send_audio(
                                        chat_id=chat_id,
                                        audio=str(file_path),
                                        file_name=safe_name,
                                        caption=caption,
                                        duration=_dur,
                                        performer=_perf,  # pyright: ignore[reportArgumentType]
                                        title=_trk,  # pyright: ignore[reportArgumentType]
                                        progress=_tg_up_progress,
                                    )
                            case "photo":
                                try:
                                    _tg_up_sent = await client.send_photo(
                                        chat_id=chat_id,
                                        photo=str(file_path),
                                        caption=caption,
                                        reply_to_message_id=message.id,  # pyright: ignore[reportArgumentType]
                                        progress=_tg_up_progress,
                                    )
                                except FloodWait:
                                    raise
                                except Exception:
                                    _tg_up_sent = await client.send_photo(
                                        chat_id=chat_id,
                                        photo=str(file_path),
                                        caption=caption,
                                        progress=_tg_up_progress,
                                    )
                            case _:
                                try:
                                    _tg_up_sent = await client.send_document(
                                        chat_id=chat_id,
                                        document=str(file_path),
                                        file_name=safe_name,
                                        caption=caption,
                                        reply_to_message_id=message.id,  # pyright: ignore[reportArgumentType]
                                        progress=_tg_up_progress,
                                    )
                                except FloodWait:
                                    raise
                                except Exception:
                                    _tg_up_sent = await client.send_document(
                                        chat_id=chat_id,
                                        document=str(file_path),
                                        file_name=safe_name,
                                        caption=caption,
                                        progress=_tg_up_progress,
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
                if _tg_thumb is not None:
                    await cleanup_file(Path(_tg_thumb), logger)

            _raise_if_cancelled(cancel_event, status_entry)
            elapsed_total = time.time() - tg_up_start
            tg_link = _tg_message_link(chat_id, _tg_up_sent.id) if _tg_up_sent else ""
            up_size = int(status_entry["total_bytes"])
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

    except asyncio.CancelledError:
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
        if temp_downloaded and file_path is not None:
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
    extra_filters=admin_filter,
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
    extra_filters=admin_filter,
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


@command(
    "gddel",
    category="Media",
    description="Delete a file or folder from Google Drive by its file ID.",
    plugin="upload",
    usage="<fileId>",
    aliases=["gdd"],
    extra_filters=admin_filter,
)
async def gddel_command(client: Client, message: SafeMessage) -> None:
    """Permanently deletes a Google Drive file or folder by its file ID.

    Validates configuration and the supplied file ID, fetches the file's
    name and size for the confirmation reply, then issues a Drive API
    delete request.  No confirmation step is shown — deletion is immediate.

    Args:
        client: Active bot client (unused; required by handler signature).
        message: Incoming command message containing the Drive file ID as
            the first (and only expected) argument.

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

    file_id: str | None = " ".join(message.args).strip() or None
    if file_id is None:
        await message.reply_text(
            "**Usage:** `/gddel <fileId>`\nProvide the Google Drive file ID to delete."
        )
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

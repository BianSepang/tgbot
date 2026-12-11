"""Utilities for transfer progress, upload helpers, and shared status panels."""

import asyncio
import math
import mimetypes
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Literal, TypedDict

from pyrogram.client import Client
from pyrogram.types import Message, ReplyParameters

from core.config import DOWNLOAD_DIR_PATH
from core.message import SafeMessage
from utils.fileio import close_file, open_binary, seek_and_read
from utils.media_utils import ffprobe_metadata, process_thumbnail
from utils.path_utils import resolve_user_path_within


class StatusEntry(TypedDict):
    """Generic status tracking entry for the unified progress panel.

    Attributes:
        id: Short display identifier (GID prefix, upload ID, or session ID).
        filename: Display filename (truncated in the rendered panel if long).
        status: Current phase — ``"pending"`` | ``"downloading"`` |
            ``"uploading"`` | ``"processing"`` | ``"complete"`` |
            ``"error"`` | ``"cancelled"``.
        progress_pct: Completion percentage from 0.0 to 100.0.
        current_bytes: Bytes transferred so far.
        total_bytes: Total expected bytes (0 when unknown).
        speed: Transfer rate in bytes per second.
        eta: Estimated seconds remaining (0 when unknown).
        elapsed: Seconds elapsed since the operation started.
        error_msg: Human-readable error description (empty when no error).
        bt_seeders: Number of BitTorrent seeders (0 for non-BT entries).
        bt_leechers: Number of BitTorrent leechers (0 for non-BT entries).
    """

    id: str
    filename: str
    status: str
    progress_pct: float
    current_bytes: float
    total_bytes: float
    speed: float
    eta: float
    elapsed: float
    error_msg: str
    bt_seeders: int
    bt_leechers: int


_DOWNLOADS_DIR: Path = DOWNLOAD_DIR_PATH

type MediaType = Literal["audio", "video", "document"]
type UploadProgressCallback = Callable[[int, int], Coroutine[object, object, None]]


class TelegramUploadMetadata(TypedDict):
    """Telegram media metadata consumed by :func:`send_telegram_media`.

    Attributes:
        duration: Media duration in seconds; ``0`` when unknown.
        width: Video width in pixels; ``0`` when not applicable.
        height: Video height in pixels; ``0`` when not applicable.
        performer: Audio performer tag, or ``None``.
        track_title: Audio track title, or ``None``.
        thumbnail_path: Absolute path to a prepared thumbnail file, or ``None``.
    """

    duration: int
    width: int
    height: int
    performer: str | None
    track_title: str | None
    thumbnail_path: str | None


def build_progress_bar(
    percentage: float,
    width: int = 10,
    *,
    filled_char: str = "●",
    empty_char: str = "○",
) -> str:
    """Builds a fixed-width ASCII progress bar.

    Args:
        percentage: Completion percentage from 0.0 to 100.0.
        width: Number of slots in the bar.
        filled_char: Character used for completed slots. Defaults to ``"●"``.
        empty_char: Character used for empty slots. Defaults to ``"○"``.

    Returns:
        A progress bar string like ``[●●●○○○○○○○]``.
    """
    clamped = max(0.0, min(100.0, percentage))
    filled = round((clamped / 100.0) * width)
    return f"[{filled_char * filled}{empty_char * (width - filled)}]"


def format_size(value: float) -> str:
    """Formats a byte count as a human-readable size string.

    Auto-scales to the most readable unit (B, KB, MB, GB).

    Args:
        value: Byte count.

    Returns:
        Formatted size string, e.g. ``"12.34 MB"`` or ``"1.23 GB"``.
    """
    if value < 1024:
        return f"{value:.0f} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.1f} KB"
    if value < 1024 * 1024 * 1024:
        return f"{value / (1024 * 1024):.2f} MB"
    return f"{value / (1024 * 1024 * 1024):.2f} GB"


def format_duration(
    seconds: int | float | None,
    *,
    style: Literal["compact", "verbose"] = "verbose",
) -> str:
    """Formats a duration as either a compact clock or a verbose word string.

    Args:
        seconds: Duration in seconds, or ``None`` for unknown durations.
        style: Output format. ``"compact"`` produces ``MM:SS`` or
            ``HH:MM:SS``. ``"verbose"`` produces human-readable words
            like ``"3 minutes 47 seconds"``.

    Returns:
        Formatted duration string.  Fallback is ``"--:--"`` for compact
        style and ``"Unknown"`` for verbose style when the input is invalid.
    """
    if not isinstance(seconds, (int, float)) or seconds < 0:
        return "\u2212\u2212:\u2212\u2212" if style == "compact" else "Unknown"

    if style == "compact":
        if seconds == 0 or not math.isfinite(seconds):
            return "\u2212\u2212:\u2212\u2212"
        total = int(seconds)
        hrs, remainder = divmod(total, 3600)
        mins, secs = divmod(remainder, 60)
        if hrs > 0:
            return f"{hrs}:{mins:02d}:{secs:02d}"
        return f"{mins:02d}:{secs:02d}"

    # verbose style
    total = int(seconds)
    if total == 0:
        return "0 seconds"
    hrs, remainder = divmod(total, 3600)
    mins, secs = divmod(remainder, 60)
    parts: list[str] = []
    if hrs > 0:
        parts.append(f"{hrs} hour" if hrs == 1 else f"{hrs} hours")
    if mins > 0:
        parts.append(f"{mins} minute" if mins == 1 else f"{mins} minutes")
    if secs > 0:
        parts.append(f"{secs} second" if secs == 1 else f"{secs} seconds")
    return " ".join(parts)


# Placeholder for unknown/unavailable time values.
# Uses Unicode minus signs (U+2212) instead of ASCII hyphens (U+002D) to
# avoid Pyrogram's Markdown treating "--text--" as underline formatting.
_TIME_UNKNOWN: str = "\u2212\u2212:\u2212\u2212"


def reset_transfer_status(entry: StatusEntry, *, status: str) -> None:
    """Resets a status entry for a new transfer phase.

    Args:
        entry: Mutable status entry to reset.
        status: New phase label such as ``"downloading"`` or ``"uploading"``.

    Returns:
        None
    """
    entry["status"] = status
    entry["progress_pct"] = 0.0
    entry["current_bytes"] = 0.0
    entry["total_bytes"] = 0.0
    entry["speed"] = 0.0
    entry["eta"] = 0.0
    entry["elapsed"] = 0.0
    entry["error_msg"] = ""
    entry["bt_seeders"] = 0
    entry["bt_leechers"] = 0


def update_transfer_status(
    entry: StatusEntry,
    *,
    current: int | float,
    total: int | float,
    started_at: float,
    last_bytes: float,
    last_tick: float,
    status: str,
) -> tuple[float, float]:
    """Updates progress, rate, and ETA for a transfer status entry.

    Args:
        entry: Mutable status entry to update.
        current: Bytes transferred so far.
        total: Total expected bytes.
        started_at: Unix timestamp when the transfer phase began.
        last_bytes: Previously recorded byte count.
        last_tick: Previously recorded timestamp.
        status: Transfer phase label to store in the entry.

    Returns:
        Tuple of ``(current_bytes, now)`` for the caller's next invocation.
    """
    now = time.time()
    tick_delta = now - last_tick
    elapsed = now - started_at
    speed = (
        (float(current) - last_bytes) / tick_delta
        if tick_delta > 0
        else (float(current) / elapsed if elapsed > 0 else 0.0)
    )
    entry["status"] = status
    entry["progress_pct"] = (float(current) * 100.0 / float(total)) if total > 0 else 0.0
    entry["current_bytes"] = float(current)
    entry["total_bytes"] = float(total)
    entry["speed"] = speed
    entry["eta"] = (
        ((float(total) - float(current)) / speed) if speed > 0 and total > current else 0.0
    )
    entry["elapsed"] = elapsed
    return float(current), now


def raise_if_cancelled(cancel_event: asyncio.Event, status_entry: StatusEntry) -> None:
    """Raises :exc:`asyncio.CancelledError` when *cancel_event* is set.

    Also marks *status_entry* as ``"cancelled"`` before raising so the
    status panel reflects the abort.

    Args:
        cancel_event: The shared cancellation event for the current operation.
        status_entry: Mutable status entry to update on cancellation.

    Raises:
        asyncio.CancelledError: When ``cancel_event.is_set()`` is ``True``.
    """
    if cancel_event.is_set():
        status_entry["status"] = "cancelled"
        raise asyncio.CancelledError


def resolve_path_in_download_dir(raw_path: str) -> Path | None:
    """Resolves a user-supplied path, confining it to the download directory.

    Args:
        raw_path: User-supplied path string (absolute or relative).

    Returns:
        Resolved :class:`~pathlib.Path` inside the download directory, or
        ``None`` when the path escapes it.
    """
    return resolve_user_path_within(_DOWNLOADS_DIR, raw_path)


def tg_message_link(chat_id: int, message_id: int) -> str:
    """Returns a ``t.me/c/`` deep-link for a message in a supergroup or channel.

    Private chats and basic groups do not have accessible message links, so
    an empty string is returned for non-supergroup chat IDs.

    Args:
        chat_id: Telegram chat identifier.
        message_id: Telegram message identifier.

    Returns:
        A ``https://t.me/c/<peer>/<message_id>`` URL, or ``""`` when the chat
        is not a supergroup or channel.
    """
    str_id = str(chat_id)
    if str_id.startswith("-100"):
        peer = str_id[4:]
        return f"https://t.me/c/{peer}/{message_id}"
    return ""


def detect_tg_media_type(file_path: Path) -> MediaType:
    """Guesses the best Telegram send method from the file's MIME type.

    Returns ``"audio"`` for audio MIME types, ``"video"`` for video MIME
    types, and ``"document"`` for everything else.

    Args:
        file_path: Local path to the file being classified.

    Returns:
        :data:`MediaType` literal: ``"audio"``, ``"video"``, or ``"document"``.
    """
    mime, _ = mimetypes.guess_type(str(file_path))
    if mime:
        if mime.startswith("audio/"):
            return "audio"
        if mime.startswith("video/"):
            return "video"
    return "document"


async def is_html_file(file_path: Path) -> bool:
    """Sniffs a downloaded file's first bytes for an HTML page.

    Some links serve an HTML error/challenge page instead of a file;
    aria2c happily saves it under the URL's filename. Callers treat a
    positive result as a failed download (delete + notify) rather than
    keeping or uploading the page.

    Args:
        file_path: Local path of the completed download to inspect.

    Returns:
        ``True`` when the content (after an optional BOM/whitespace)
        starts with a doctype, ``<html``, or an XML prolog wrapping an
        ``<html`` element. ``False`` for real payloads and on any read
        error (sniffing must never block an otherwise valid download).
    """
    try:
        handle = await open_binary(file_path)
    except OSError:
        return False
    try:
        head = await seek_and_read(handle, 0, 4096)
    except OSError:
        return False
    finally:
        await close_file(handle)

    start = head
    if start.startswith(b"\xef\xbb\xbf"):
        start = start[3:]
    start = start.lstrip(b" \t\r\n").lower()
    if start.startswith((b"<!doctype html", b"<html")):
        return True
    return start.startswith(b"<?xml") and b"<html" in head.lower()


def media_file_name(message: SafeMessage) -> str | None:
    """Returns the best filename for a Telegram message's media attachment.

    Checks common media types in priority order. Falls back to constructing
    a name from ``file_id`` with an appropriate extension when no explicit
    filename is available.

    Args:
        message: Telegram message potentially containing a media attachment.

    Returns:
        A filename string, or ``None`` when the message carries no
        downloadable media.
    """
    if message.document is not None:
        return message.document.file_name or message.document.file_id
    if message.video is not None:
        return message.video.file_name or f"{message.video.file_id}.mp4"
    if message.audio is not None:
        return message.audio.file_name or f"{message.audio.file_id}.mp3"
    if message.animation is not None:
        return message.animation.file_name or f"{message.animation.file_id}.mp4"
    if message.voice is not None:
        return f"{message.voice.file_id}.ogg"
    if message.video_note is not None:
        return f"{message.video_note.file_id}.mp4"
    if message.photo is not None:
        return f"{message.photo.file_id}.jpg"
    return None


def make_transfer_progress_callback(
    *,
    status_entry: StatusEntry,
    cancel_event: asyncio.Event,
    refresh: Callable[[], Coroutine[object, object, None]],
    started_at: float,
    status: str,
) -> UploadProgressCallback:
    """Returns an async progress callback that updates *status_entry* and refreshes the panel.

    The returned callback is compatible with both Pyrogram's upload progress
    API and the Google Drive resumable-upload progress callback.

    Args:
        status_entry: Live status entry to update on each progress tick.
        cancel_event: Shared cancellation event.
        refresh: Zero-argument async callable that triggers a panel refresh.
        started_at: Unix timestamp recorded when the transfer phase began.
        status: Transfer phase label stored in *status_entry*.

    Returns:
        An ``async (current: int, total: int) -> None`` callable.
    """
    progress_state: dict[str, float] = {"last_bytes": 0.0, "last_tick": started_at}

    async def _cb(current: int, total: int) -> None:
        raise_if_cancelled(cancel_event, status_entry)
        new_bytes, new_tick = update_transfer_status(
            status_entry,
            current=current,
            total=total,
            started_at=started_at,
            last_bytes=progress_state["last_bytes"],
            last_tick=progress_state["last_tick"],
            status=status,
        )
        progress_state["last_bytes"] = new_bytes
        progress_state["last_tick"] = new_tick
        asyncio.create_task(refresh())

    return _cb


async def probe_telegram_upload_metadata(
    file_path: Path,
    *,
    display_name: str,
    media_type: MediaType,
) -> TelegramUploadMetadata:
    """Probes a local file for Telegram upload metadata.

    For ``"audio"`` and ``"video"`` media types, runs ``ffprobe`` to extract
    duration and dimensions. For ``"video"``, also attempts to prepare a
    thumbnail suitable for Telegram.

    Args:
        file_path: Absolute local path of the file to probe.
        display_name: Human-readable name reserved for future enrichment.
        media_type: Target media type that determines which metadata to collect.

    Returns:
        :class:`TelegramUploadMetadata` populated with the probed values, or
        zeros / ``None`` when probing is not applicable or fails.
    """
    _ = display_name
    if media_type in ("audio", "video"):
        meta = await ffprobe_metadata(str(file_path))
        thumbnail_path: str | None = None
        if media_type == "video":
            thumbnail_path = await process_thumbnail(str(file_path))
        return TelegramUploadMetadata(
            duration=meta["duration"] or 0,
            width=meta["width"] or 0,
            height=meta["height"] or 0,
            performer=meta["performer"],
            track_title=meta["title"],
            thumbnail_path=thumbnail_path,
        )
    return TelegramUploadMetadata(
        duration=0,
        width=0,
        height=0,
        performer=None,
        track_title=None,
        thumbnail_path=None,
    )


async def send_telegram_media(
    client: Client,
    *,
    chat_id: int,
    file_path: Path,
    file_name: str,
    caption: str,
    media_type: MediaType,
    progress: UploadProgressCallback | None,
    metadata: TelegramUploadMetadata,
    fallback_to_document: bool = False,
    reply_to_message_id: int | None = None,
) -> Message | None:
    """Sends a local file to Telegram choosing the most appropriate send method.

    Selects ``send_audio``, ``send_video``, or ``send_document`` based on
    *media_type*. When *fallback_to_document* is ``True`` and the preferred
    method raises an exception, the file is re-sent as a document.

    Args:
        client: Active Pyrogram bot client.
        chat_id: Destination chat identifier.
        file_path: Absolute local path of the file to upload.
        file_name: Filename exposed to the Telegram recipient.
        caption: Markdown caption for the sent message.
        media_type: Determines the Pyrogram send method to use.
        progress: Async ``(current, total) -> None`` progress callback, or
            ``None`` to skip progress reporting.
        metadata: Pre-probed upload metadata.
        fallback_to_document: When ``True``, re-attempt as a document on any
            send failure.
        reply_to_message_id: Optional message ID to reply to.

    Returns:
        The :class:`~pyrogram.types.Message` returned by Pyrogram, or ``None``.

    Raises:
        Exception: Any Pyrogram send error when *fallback_to_document* is
            ``False`` or when the document fallback also fails.
    """
    thumbnail_path = metadata["thumbnail_path"]
    path_str = str(file_path)

    async def _send_document() -> Message | None:
        return await client.send_document(
            chat_id,
            path_str,
            caption=caption,
            thumb=thumbnail_path,  # pyright: ignore[reportArgumentType]
            file_name=file_name,
            progress=progress,  # pyright: ignore[reportArgumentType]
            reply_parameters=(
                ReplyParameters(message_id=reply_to_message_id)
                if reply_to_message_id is not None
                else None
            ),
        )

    if media_type == "document":
        return await _send_document()

    try:
        if media_type == "audio":
            return await client.send_audio(
                chat_id,
                path_str,
                caption=caption,
                duration=metadata["duration"],
                performer=metadata["performer"],  # pyright: ignore[reportArgumentType]
                title=metadata["track_title"],  # pyright: ignore[reportArgumentType]
                thumb=thumbnail_path,  # pyright: ignore[reportArgumentType]
                file_name=file_name,
                progress=progress,  # pyright: ignore[reportArgumentType]
                reply_parameters=(
                ReplyParameters(message_id=reply_to_message_id)
                if reply_to_message_id is not None
                else None
            ),
            )
        return await client.send_video(
            chat_id,
            path_str,
            caption=caption,
            duration=metadata["duration"],
            width=metadata["width"],
            height=metadata["height"],
            thumb=thumbnail_path,  # pyright: ignore[reportArgumentType]
            file_name=file_name,
            supports_streaming=True,
            progress=progress,  # pyright: ignore[reportArgumentType]
            reply_parameters=(
                ReplyParameters(message_id=reply_to_message_id)
                if reply_to_message_id is not None
                else None
            ),
        )
    except Exception:
        if not fallback_to_document:
            raise
        return await _send_document()


def build_panel_text(entries: list[StatusEntry]) -> str:
    """Renders a consolidated multi-entry status panel as Telegram Markdown.

    Each entry block shows the filename as a blockquote name line, a short ID,
    a status icon with label, and — where applicable — a progress bar,
    transferred size, speed, BitTorrent peer counts, elapsed time, and ETA.

    Args:
        entries: List of status entries to render.  May be empty.

    Returns:
        Markdown text suitable for editing into a Telegram status message.
    """
    if not entries:
        return "Nothing to show."

    blocks: list[str] = []
    for entry in entries:
        status = entry["status"]
        display_name = entry["filename"] or "unknown"
        short_id = entry["id"]
        elapsed = entry["elapsed"]
        name_line = f"> **Name :** `{display_name}`"

        match status:
            case "pending":
                blocks.append(f"{name_line}\n**ID :** `{short_id}` | ⏳ Queued")

            case "downloading" | "uploading":
                icon = "⬇️" if status == "downloading" else "⬆️"
                label = "Downloading" if status == "downloading" else "Uploading"
                pct = entry["progress_pct"]
                bar = build_progress_bar(pct)
                total = entry["total_bytes"]
                current = entry["current_bytes"]
                speed = entry["speed"]
                eta = entry["eta"]
                bt_s = entry["bt_seeders"]
                bt_l = entry["bt_leechers"]

                total_str = format_size(total) if total > 0 else "Unknown"
                eta_text = format_duration(eta, style="compact") if eta > 0 else _TIME_UNKNOWN
                elapsed_text = (
                    format_duration(elapsed, style="compact") if elapsed > 0 else _TIME_UNKNOWN
                )

                lines: list[str] = [
                    name_line,
                    f"**ID :** `{short_id}` | {icon} {label}",
                    f"{bar} **{pct:.1f}%**",
                    f"**Size :** {format_size(current)} / {total_str}",
                ]
                if speed > 0:
                    lines.append(f"**Speed :** {format_size(speed)}/s")
                if bt_s > 0 or bt_l > 0:
                    lines.append(f"**S :** {bt_s} | **L :** {bt_l}")
                lines.append(f"**Elapsed :** {elapsed_text} | **ETA :** {eta_text}")
                blocks.append("\n".join(lines))

            case "processing":
                pct = entry["progress_pct"]
                bar = build_progress_bar(pct)
                elapsed_text = (
                    format_duration(elapsed, style="compact") if elapsed > 0 else _TIME_UNKNOWN
                )
                blocks.append(
                    f"{name_line}\n"
                    f"**ID :** `{short_id}` | ⚙️ Processing\n"
                    f"{bar} **{pct:.1f}%**\n"
                    f"**Elapsed :** {elapsed_text} | **ETA :** {_TIME_UNKNOWN}"
                )

            case "complete":
                total = entry["total_bytes"]
                size_text = f" | **Size :** {format_size(total)}" if total > 0 else ""
                blocks.append(f"{name_line}\n**ID :** `{short_id}` | ✅ Complete{size_text}")

            case "error":
                err = entry["error_msg"] or "unknown error"
                blocks.append(f"{name_line}\n**ID :** `{short_id}` | ❌ {err}")

            case "cancelled":
                blocks.append(f"{name_line}\n**ID :** `{short_id}` | 🚫 Cancelled")

            case _:
                blocks.append(f"{name_line}\n**ID :** `{short_id}` | {status}")

    return "\n\n".join(blocks)

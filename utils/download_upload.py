"""Utilities for tracking upload progress in chat."""

import asyncio
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal, TypedDict

import aiofiles.os
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import Message


UPLOAD_UPDATE_INTERVAL_SECONDS = 5.0
# Seconds to sleep after each uploaded chunk to pace the upload rate and
# prevent Telegram flood-waits on high-bandwidth connections.
UPLOAD_CHUNK_DELAY: float = 0.4


class _FloodWaitFilter(logging.Filter):
    """Drops per-chunk flood-wait noise from pyrogram's session logger.

    Pyrogram auto-handles ``FloodWait`` below the sleep threshold by sleeping
    and retrying silently.  The WARNING it logs for every throttled chunk is
    pure noise when upload speed is high.  This filter discards those records
    while leaving all other session-level warnings intact.
    """

    _PATTERN: re.Pattern[str] = re.compile(
        r"Waiting for \d+ seconds before continuing"
    )

    def filter(self, record: logging.LogRecord) -> bool:
        """Returns False to drop records that match the flood-wait pattern.

        Args:
            record: Log record to evaluate.

        Returns:
            ``False`` when the record message matches the flood-wait pattern,
            ``True`` for all other records.
        """
        return not bool(self._PATTERN.search(record.getMessage()))


# Installed once at module import time; all other session warnings pass through.
logging.getLogger("pyrogram.session.session").addFilter(_FloodWaitFilter())


class UploadProgressState(TypedDict):
    """Stores mutable upload progress metadata."""

    last_update: float
    start_time: float
    last_bytes: int
    last_tick: float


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
        A progress bar string like ``[####------]``.
    """
    clamped = max(0.0, min(100.0, percentage))
    filled = int(round((clamped / 100.0) * width))
    return f"[{filled_char * filled}{empty_char * (width - filled)}]"


async def upload_progress(
    current: int,
    total: int,
    status_msg: Message,
    state: UploadProgressState,
) -> None:
    """Updates message text with upload progress, speed, ETA, and elapsed time.

    Mutates *state* to track byte deltas and timing between ticks for
    instantaneous speed calculation.

    Args:
        current: Uploaded bytes so far.
        total: Total bytes expected for upload.
        status_msg: Message to update with progress details.
        state: Mutable state used for rate-limiting edits and tracking
            transfer metrics.

    Returns:
        None
    """
    now = time.time()
    if now - state["last_update"] > UPLOAD_UPDATE_INTERVAL_SECONDS or current == total:
        state["last_update"] = now

        percentage = current * 100 / total if total else 0
        progress_bar = build_progress_bar(percentage)
        elapsed = now - state["start_time"]

        # Speed calculation: prefer delta-based, fall back to average.
        tick_delta = now - state["last_tick"]
        if tick_delta > 0:
            speed = (current - state["last_bytes"]) / tick_delta
        elif elapsed > 0:
            speed = current / elapsed
        else:
            speed = 0.0
        state["last_bytes"] = current
        state["last_tick"] = now

        remaining = total - current
        eta = remaining / speed if speed > 0 else 0.0

        lines = [
            "📤 **Uploading...**",
            "",
            f"{progress_bar} **{percentage:.1f}%**",
            f"**Size:** {format_size(current)} / {format_size(total)}",
            f"**Speed:** {format_size(speed)}/s",
            f"**ETA:** {format_duration(eta, style='compact')}",
            f"**Elapsed:** {format_duration(elapsed, style='compact')}",
        ]
        text = "\n".join(lines)

        try:
            await status_msg.edit_text(text)
        except FloodWait as e:
            delay = float(e.value) if isinstance(e.value, (int, float, str)) else 1.0
            await asyncio.sleep(delay)
        except RPCError:
            pass


class DownloadStatusState(TypedDict):
    """Mutable status state used to render yt-dlp download progress updates."""

    status: str
    downloaded_bytes: float
    total_bytes: float
    total_bytes_estimate: float
    speed: float
    eta: float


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
    """Formats a duration as either a compact clock or verbose word string.

    Args:
        seconds: Duration in seconds, or ``None`` for unknown durations.
        style: Output format. ``"compact"`` produces ``MM:SS`` or
            ``HH:MM:SS``. ``"verbose"`` produces human-readable words
            like ``"3 minutes 47 seconds"``.

    Returns:
        Formatted duration string.  Fallback is ``"--:--"`` for compact
        style and ``"Unknown"`` for verbose style when the input is
        invalid.
    """
    if not isinstance(seconds, (int, float)) or seconds < 0:
        return "--:--" if style == "compact" else "Unknown"

    if style == "compact":
        if seconds == 0 or not math.isfinite(seconds):
            return "--:--"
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


def build_download_status_text(
    format_id: str,
    state: DownloadStatusState,
) -> str:
    """Renders Telegram Markdown text for the current yt-dlp download phase.

    Args:
        format_id: Selected yt-dlp format id.
        state: Current download progress state.

    Returns:
        Markdown text suitable for status message updates.
    """
    downloaded = state.get("downloaded_bytes", 0.0)
    total = state.get("total_bytes") or state.get("total_bytes_estimate") or 0.0
    percentage = (downloaded * 100.0 / total) if total > 0 else 0.0
    progress_bar = build_progress_bar(percentage)
    speed = state.get("speed", 0.0)
    eta = state.get("eta", 0.0)

    lines = [
        "\u23f3 **Downloading...**",
        f"**Format:** `{format_id}`",
        "",
        f"{progress_bar} **{percentage:.1f}%**",
    ]

    if total > 0:
        lines.append(f"**Size:** {format_size(downloaded)} / {format_size(total)}")
    else:
        lines.append(f"**Downloaded:** {format_size(downloaded)}")

    if speed > 0:
        lines.append(f"**Speed:** {format_size(speed)}/s")

    if eta > 0:
        lines.append(f"**ETA:** {int(eta)}s")

    return "\n".join(lines)


async def safe_edit_status_message(message: Message, text: str) -> None:
    """Safely edits a Telegram status message, ignoring transient API errors.

    Args:
        message: Message object to edit.
        text: New Markdown text.

    Returns:
        None
    """
    try:
        await message.edit_text(text)
    except FloodWait as err:
        delay = float(err.value) if isinstance(err.value, (int, float, str)) else 1.0
        await asyncio.sleep(delay)
    except RPCError:
        pass


def make_throttled_progress(
    callback: Callable[..., Awaitable[None]],
    *progress_args: object,
) -> Callable[[int, int], Awaitable[None]]:
    """Wraps a progress callback with a per-chunk sleep to pace uploads.

    Use this instead of passing *callback* and ``progress_args`` directly to
    ``send_document`` / ``send_video`` / ``send_audio``.  After each chunk the
    wrapper sleeps for ``UPLOAD_CHUNK_DELAY`` seconds so the upload rate stays
    below Telegram's flood-wait threshold on high-bandwidth connections.

    Args:
        callback: Async progress callback with signature
            ``(current, total, *progress_args) -> None``.
        *progress_args: Extra arguments forwarded to *callback* after
            ``current`` and ``total``.

    Returns:
        An async ``(current, total) -> None`` callable suitable for the
        ``progress`` argument in pyrogram send methods.  Omit
        ``progress_args`` when using the returned wrapper—they are already
        bound inside it.
    """

    async def _wrapper(current: int, total: int) -> None:
        await callback(current, total, *progress_args)
        # Pace chunk dispatch; keeps upload rate under Telegram's rate limit.
        await asyncio.sleep(UPLOAD_CHUNK_DELAY)

    return _wrapper


async def cleanup_file(path: str | Path, file_logger: logging.Logger) -> None:
    """Removes a file and its aria2c sidecar from disk, logging the outcome.

    Silently succeeds when either file does not exist.  The companion
    ``<path>.aria2`` control file is removed after the primary file so that
    orphaned control files are never left behind on cancellation or error.

    Args:
        path: Filesystem path to remove.
        file_logger: Logger instance for status/warning messages.

    Returns:
        None
    """
    try:
        await aiofiles.os.remove(path)
        file_logger.info("Cleaned up file: %s", path)
    except FileNotFoundError:
        pass
    except OSError as err:
        file_logger.warning("Failed to cleanup %s: %s", path, err)

    aria2_control = Path(path).with_suffix(Path(path).suffix + ".aria2")
    try:
        await aiofiles.os.remove(aria2_control)
        file_logger.info("Cleaned up aria2 control file: %s", aria2_control)
    except FileNotFoundError:
        pass
    except OSError as err:
        file_logger.warning("Failed to cleanup %s: %s", aria2_control, err)

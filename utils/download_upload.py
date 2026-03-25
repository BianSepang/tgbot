"""Utilities for tracking upload progress in chat."""

import asyncio
import time
from typing import TypedDict

from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import Message


UPLOAD_UPDATE_INTERVAL_SECONDS = 5.0


class UploadProgressState(TypedDict):
    """Stores mutable upload progress metadata."""

    last_update: float


def _build_progress_bar(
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
    """Updates message text with upload percentage and current transfer size.

    Args:
        current: Uploaded bytes so far.
        total: Total bytes expected for upload.
        status_msg: Message to update with progress details.
        state: Mutable state used for rate-limiting edits.

    Returns:
        None
    """
    now = time.time()
    if now - state["last_update"] > UPLOAD_UPDATE_INTERVAL_SECONDS or current == total:
        state["last_update"] = now

        percentage = current * 100 / total if total else 0
        current_mb = current / (1024 * 1024)
        total_mb = total / (1024 * 1024)
        progress_bar = _build_progress_bar(percentage)

        text = (
            "📤 **Uploading...**\n\n"
            f"{progress_bar} **{percentage:.1f}%**\n"
            f"**Size:** {current_mb:.2f} MB / {total_mb:.2f} MB"
        )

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


def format_megabytes(value: float) -> str:
    """Formats a byte count as a megabyte string for display.

    Args:
        value: Byte count.

    Returns:
        Formatted size string, e.g. ``"12.34 MB"``.
    """
    return f"{value / (1024 * 1024):.2f} MB"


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
    progress_bar = _build_progress_bar(
        percentage, filled_char="\u25cf", empty_char="\u25cb"
    )
    speed = state.get("speed", 0.0)
    eta = state.get("eta", 0.0)

    lines = [
        "\u23f3 **Downloading...**",
        f"**Format:** `{format_id}`",
        "",
        f"{progress_bar} **{percentage:.1f}%**",
    ]

    if total > 0:
        lines.append(
            f"**Size:** {format_megabytes(downloaded)} / {format_megabytes(total)}"
        )
    else:
        lines.append(f"**Downloaded:** {format_megabytes(downloaded)}")

    if speed > 0:
        lines.append(f"**Speed:** {format_megabytes(speed)}/s")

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

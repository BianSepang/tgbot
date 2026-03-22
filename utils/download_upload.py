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


def _build_progress_bar(percentage: float, width: int = 12) -> str:
    """Builds a fixed-width ASCII progress bar.

    Args:
        percentage: Completion percentage from 0.0 to 100.0.
        width: Number of slots in the bar.

    Returns:
        A progress bar string like [####------].
    """
    clamped = max(0.0, min(100.0, percentage))
    filled = int(round((clamped / 100.0) * width))
    return f"[{'#' * filled}{'-' * (width - filled)}]"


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

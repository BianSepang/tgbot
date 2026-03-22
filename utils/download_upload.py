"""Utilities for tracking upload progress in chat."""

import asyncio
import time
from typing import TypedDict

from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import Message


class UploadProgressState(TypedDict):
    """Stores mutable upload progress metadata."""

    last_update: float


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
    if now - state["last_update"] > 2.0 or current == total:
        state["last_update"] = now

        percentage = current * 100 / total if total else 0
        current_mb = current / (1024 * 1024)
        total_mb = total / (1024 * 1024)

        text = (
            "📤 **Uploading...**\n\n"
            f"**Progress:** {percentage:.1f}%\n"
            f"**Size:** {current_mb:.2f} MB / {total_mb:.2f} MB"
        )

        try:
            await status_msg.edit_text(text)
        except FloodWait as e:
            delay = float(e.value) if isinstance(e.value, (int, float, str)) else 1.0
            await asyncio.sleep(delay)
        except RPCError:
            pass

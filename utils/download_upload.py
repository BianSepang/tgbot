import asyncio
import time

from pyrogram.errors import FloodWait
from pyrogram.types import Message


async def upload_progress(current: int, total: int, status_msg: Message, state: dict) -> None:
    """
    Callback function to update the message with the upload progress.
    """
    now = time.time()
    # Update every 2 seconds to avoid triggering Telegram's FloodWait limits
    if now - state['last_update'] > 2.0 or current == total:
        state['last_update'] = now
        
        percentage = current * 100 / total if total else 0
        current_mb = current / (1024 * 1024)
        total_mb = total / (1024 * 1024)
        
        text = f"📤 **Uploading...**\n\n**Progress:** {percentage:.1f}%\n**Size:** {current_mb:.2f} MB / {total_mb:.2f} MB"
        
        try:
            await status_msg.edit_text(text)
        except FloodWait as e:
            await asyncio.sleep(e.value)
        except Exception:
            pass # Ignore message not modified exceptions

import asyncio
import logging
import os
import time

from pyrogram import Client, filters
from pyrogram.types import Message
import yt_dlp

from utils.download_upload import upload_progress
from utils.help_registry import register_command

logger = logging.getLogger(__name__)

# Ensure the temporary downloads directory exists
os.makedirs("downloads", exist_ok=True)

def download_video(url: str) -> dict:
    """
    Blocking function to download a video using yt-dlp.
    Should be run in an executor.
    """
    ydl_opts = {
        'format': 'bestvideo+bestaudio/best',
        'outtmpl': 'downloads/%(title)s.%(ext)s',
        'quiet': True,
        'no_warnings': True,
    }
    
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        # Handle cases where extract_info doesn't return a filename properly 
        # (e.g., playlists, though we assume single video here)
        file_path = ydl.prepare_filename(info)
        
        # If it merges into another extension, prepare_filename might not reflect it 
        # perfectly without a specialized hook, but this works for most cases natively.
        # Check if file exists, if not try to guess standard merger outputs (like .mkv or .mp4)
        if not os.path.exists(file_path):
            base_path = os.path.splitext(file_path)[0]
            for ext in ['.mkv', '.mp4', '.webm']:
                if os.path.exists(base_path + ext):
                    file_path = base_path + ext
                    break

        return {
            "file_path": file_path,
            "title": info.get("title", "Unknown Video")
        }

register_command("Media", "ytdl", "Downloads a video from YouTube or other sites.")
@Client.on_message(filters.command("ytdl"))
async def ytdl_command(client: Client, message: Message) -> None:
    if len(message.command) < 2:
        await message.reply_text("Usage: `/ytdl <URL>`")
        return
        
    url = message.command[1]
    status_msg = await message.reply_text("⏳ **Downloading...** (This might take a while)")
    
    file_path = None
    try:
        # Run the blocking yt-dlp download in the default executor (background thread)
        loop = asyncio.get_running_loop()
        info = await loop.run_in_executor(None, download_video, url)
        file_path = info["file_path"]
        
        await status_msg.edit_text("📤 **Preparing upload...**")
        state = {'last_update': time.time()}
        
        # Pyrogram automatically handles chunking and uploading files up to 2GB via Local API,
        # or 50MB via standard Bot API. It will raise ValueError if standard API hits limit.
        await client.send_video(
            chat_id=message.chat.id,
            video=file_path,
            caption=f"🎥 **{info['title']}**",
            progress=upload_progress,
            progress_args=(status_msg, state) # Passed as *args to upload_progress
        )
        
        # Cleanup the status message after a successful upload
        await status_msg.delete()
        
    except Exception as e:
        logger.error(f"ytdl error: {e}", exc_info=True)
        await status_msg.edit_text(f"❌ **An error occurred:**\n{str(e)}")
        
    finally:
        # Step 6: Artifact cleanup to preserve space natively in the same run
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
                logger.info(f"Cleaned up file: {file_path}")
            except Exception as cleanup_err:
                logger.warning(f"Failed to cleanup {file_path}: {cleanup_err}")

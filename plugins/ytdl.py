import asyncio
import logging
import os
import time
import uuid
import urllib.parse

from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

from utils.download_upload import upload_progress
from utils.help_registry import register_command
from utils.ytdl_utils import YTDL_STATE, YTSEARCH_STATE, fetch_formats, download_video, fetch_search_results

logger = logging.getLogger(__name__)

# Ensure the temporary downloads directory exists
os.makedirs("downloads", exist_ok=True)

register_command("Media", "ytdl", "Interactive video/audio downloader and search. Use /ytdl <URL or search query>")
@Client.on_message(filters.command("ytdl"))
async def ytdl_command(client: Client, message: Message) -> None:
    if len(message.command) < 2:
        await message.reply_text("Usage: `/ytdl <URL or search query>`")
        return
        
    input_text = " ".join(message.command[1:])
    
    # Simple strict URL check
    parsed = urllib.parse.urlparse(input_text)
    is_url = bool(parsed.scheme and parsed.netloc)
    
    if is_url:
        short_id = uuid.uuid4().hex[:8]
        
        YTDL_STATE[short_id] = {
            "url": input_text,
            "timestamp": time.time()
        }
        
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎵 Audio", callback_data=f"ytdl_type_{short_id}_audio"),
             InlineKeyboardButton("🎬 Video", callback_data=f"ytdl_type_{short_id}_video")]
        ])
        
        await message.reply_text("What would you like to download?", reply_markup=keyboard)
    else:
        status_msg = await message.reply_text(f"🔍 **Searching YouTube for:** `{input_text}`...")
        
        try:
            loop = asyncio.get_running_loop()
            info = await loop.run_in_executor(None, fetch_search_results, input_text)
            
            entries = info.get("entries", [])
            if not entries:
                await status_msg.edit_text("❌ No results found.")
                return
                
            short_id = uuid.uuid4().hex[:8]
            YTSEARCH_STATE[short_id] = {
                "results": entries,
                "timestamp": time.time()
            }
            
            buttons = []
            for i, entry in enumerate(entries):
                title = entry.get("title", "Unknown Title")
                # Truncate title to avoid extremely wide buttons
                display_title = (title[:40] + '...') if len(title) > 40 else title
                
                buttons.append([
                    InlineKeyboardButton(
                        f"{i+1}. {display_title}", 
                        callback_data=f"yts_{short_id}_{i}"
                    )
                ])
                
            keyboard = InlineKeyboardMarkup(buttons)
            await status_msg.edit_text(f"**Search results for:** `{input_text}`", reply_markup=keyboard)
            
        except Exception as e:
            logger.error(f"ytsearch error: {e}", exc_info=True)
            await status_msg.edit_text(f"❌ **An error occurred during search:**\n`{str(e)}`")


@Client.on_callback_query(filters.regex(r"^ytdl_type_([a-f0-9]{8})_(audio|video)$"))
async def handle_ytdl_type_selection(client: Client, query: CallbackQuery) -> None:
    short_id = query.matches[0].group(1)
    media_type = query.matches[0].group(2)
    
    if short_id not in YTDL_STATE:
        await query.answer("Session expired or invalid.", show_alert=True)
        return
        
    YTDL_STATE[short_id]["type"] = media_type
    
    await query.edit_message_text("🔄 Fetching available formats... Please wait.")
    
    loop = asyncio.get_running_loop()
    url = YTDL_STATE[short_id]["url"]
    
    try:
        info = await loop.run_in_executor(None, fetch_formats, url)
        YTDL_STATE[short_id]["info"] = info
        
        buttons = []
        formats = info.get("formats", [])
        
        if media_type == "video":
            # Filter standard resolutions
            resolutions = {}
            for f in formats:
                if f.get("vcodec") != "none" and f.get("height"):
                    h = f.get("height")
                    # Keep common resolutions and prefer mp4/avc if available
                    if h in [1080, 720, 480, 360]:
                        resolutions[h] = f.get("format_id")
                        
            # If no standard resolutions found, just offer best overall
            if not resolutions:
                buttons.append([InlineKeyboardButton("🌟 Best Video+Audio", callback_data=f"ytdl_dl_{short_id}_best")])
            else:
                for h in sorted(resolutions.keys(), reverse=True):
                    # For video we want video+audio together usually, so we'll append +bestaudio later
                    fid = f"{resolutions[h]}+bestaudio"
                    buttons.append([InlineKeyboardButton(f"🎬 {h}p", callback_data=f"ytdl_dl_{short_id}_{fid}")])
                    
        else: # audio
            # Audio is simpler, usually just offer a best audio standard MP3 conversion
            buttons.append([InlineKeyboardButton("🎵 High Quality (MP3)", callback_data=f"ytdl_dl_{short_id}_bestaudio")])
            
        if not buttons:
             buttons.append([InlineKeyboardButton("🎥 Default Quality", callback_data=f"ytdl_dl_{short_id}_best")])
             
        # Re-fetch the message to update it with the formatted options
        keyboard = InlineKeyboardMarkup(buttons)
        await query.edit_message_text(f"**{info.get('title', 'Select Format')}**\nSelect your desired quality:", reply_markup=keyboard)
        
    except Exception as e:
        logger.error(f"ytdl extract info error: {e}", exc_info=True)
        await query.edit_message_text(f"❌ Failed to fetch formats: {e}")


@Client.on_callback_query(filters.regex(r"^ytdl_dl_([a-f0-9]{8})_(.*)$"))
async def handle_ytdl_download(client: Client, query: CallbackQuery) -> None:
    short_id = query.matches[0].group(1)
    format_id = query.matches[0].group(2)
    
    if short_id not in YTDL_STATE:
        await query.answer("Session expired or invalid.", show_alert=True)
        return
        
    session = YTDL_STATE[short_id]
    url = session["url"]
    is_audio = session["type"] == "audio"
    
    # Handle 'best' formats which aren't literal yt-dlp string constants if they are complex IDs
    if format_id == "best":
       format_id = "bestvideo+bestaudio/best" if not is_audio else "bestaudio/best"
       
    await query.edit_message_text(f"⏳ **Downloading...**\n(Format ID: `{format_id}`)")
    
    file_path = None
    try:
        loop = asyncio.get_running_loop()
        dl_info = await loop.run_in_executor(None, download_video, url, format_id, is_audio)
        file_path = dl_info["file_path"]
        
        await query.edit_message_text("📤 **Preparing upload...**")
        state = {'last_update': time.time()}
        
        if is_audio:
            await client.send_audio(
                chat_id=query.message.chat.id,
                audio=file_path,
                caption=f"🎵 **{dl_info['title']}**",
                progress=upload_progress,
                progress_args=(query.message, state)
            )
        else:
            await client.send_video(
                chat_id=query.message.chat.id,
                video=file_path,
                caption=f"🎥 **{dl_info['title']}**",
                progress=upload_progress,
                progress_args=(query.message, state)
            )
            
        await query.message.delete()
        
    except Exception as e:
        logger.error(f"ytdl error: {e}", exc_info=True)
        await query.edit_message_text(f"❌ **An error occurred:**\n{str(e)}")
        
    finally:
        # Cleanup file
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
                logger.info(f"Cleaned up file: {file_path}")
            except Exception as cleanup_err:
                logger.warning(f"Failed to cleanup {file_path}: {cleanup_err}")
                
        # Cleanup state memory
        if short_id in YTDL_STATE:
            del YTDL_STATE[short_id]


@Client.on_callback_query(filters.regex(r"^yts_([a-f0-9]{8})_(\d+)$"))
async def handle_ytsearch_selection(client: Client, query: CallbackQuery) -> None:
    """
    Handles when a user clicks a specific search result.
    Transforms the state into a ytdl request and prompts the Audio/Video selection.
    """
    short_id = query.matches[0].group(1)
    index = int(query.matches[0].group(2))
    
    if short_id not in YTSEARCH_STATE:
        await query.answer("Search session expired.", show_alert=True)
        return
        
    session = YTSEARCH_STATE[short_id]
    results = session.get("results", [])
    
    if index >= len(results):
        await query.answer("Invalid result.", show_alert=True)
        return
        
    selected_video = results[index]
    video_url = selected_video.get("url") or selected_video.get("webpage_url")
    
    # If it's a raw video ID, construct the full url
    if video_url and not video_url.startswith("http"):
        video_url = f"https://www.youtube.com/watch?v={video_url}"
        
    if not video_url:
        await query.answer("Could not resolve video URL.", show_alert=True)
        return
        
    # --- Transfer logic seamlessly over to YTDL_STATE workflow ---
    ytdl_short_id = uuid.uuid4().hex[:8]
    YTDL_STATE[ytdl_short_id] = {
        "url": video_url,
        "timestamp": time.time()
    }
    
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎵 Audio", callback_data=f"ytdl_type_{ytdl_short_id}_audio"),
         InlineKeyboardButton("🎬 Video", callback_data=f"ytdl_type_{ytdl_short_id}_video")]
    ])
    
    await query.edit_message_text(
        f"**Selected:** [{selected_video.get('title', 'Video')}]({video_url})\n\nWhat would you like to download?", 
        reply_markup=keyboard,
        disable_web_page_preview=True
    )
    
    # Clean up the search state since we have moved on
    del YTSEARCH_STATE[short_id]

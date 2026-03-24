"""YouTube download and search command handlers."""

import asyncio
import logging
import os
import time
import urllib.parse
import uuid
from typing import Literal, cast

from pyrogram import Client
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardButtonBuy,
    InlineKeyboardMarkup,
    Message,
)
from yt_dlp.utils import DownloadError

from core.handler import command, on_callback_query
from utils.download_upload import (
    DownloadStatusState,
    UploadProgressState,
    build_download_status_text,
    safe_edit_status_message,
    upload_progress,
)
from utils.ytdl_session import get_ytdl_state, get_ytsearch_state
from utils.ytdl_utils import (
    DownloadProgress,
    DownloadResult,
    download_video,
    fetch_formats,
    fetch_search_results,
    format_duration,
    normalize_acodec,
    normalize_vcodec,
    validate_format_id,
    validate_url,
)


logger = logging.getLogger(__name__)

STATUS_UPDATE_INTERVAL_SECONDS: float = 5.0

os.makedirs("downloads", exist_ok=True)


@command(
    "ytdl",
    category="Media",
    description="Interactive video/audio downloader and search. Use /ytdl <URL or query>",
    plugin="ytdl",
    usage="<URL or search query>",
)
async def ytdl_command(client: Client, message: Message) -> None:
    """Handles ytdl command for direct URLs and text search queries.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    if len(message.command) < 2:
        await message.reply_text(
            "**Usage:** `/ytdl <URL or search query>`\n\n"
            "**Examples:**\n"
            "• `/ytdl https://www.youtube.com/watch?v=dQw4w9WgXcQ`\n"
            "• `/ytdl lo-fi hip hop radio`\n"
            "• `/ytdl never gonna give you up`",
        )
        return

    ytdl_state = get_ytdl_state(client)
    ytsearch_state = get_ytsearch_state(client)
    input_text = " ".join(message.command[1:])

    parsed = urllib.parse.urlparse(input_text)
    is_url = bool(parsed.scheme and parsed.netloc)

    if is_url:
        if not validate_url(input_text):
            await message.reply_text(
                "❌ **Invalid URL.** Only public HTTP/HTTPS URLs are supported."
            )
            return
        if not message.from_user:
            await message.reply_text(
                "❌ Unable to determine your user identity for this request."
            )
            return
        short_id = uuid.uuid4().hex[:8]

        ytdl_state[short_id] = {
            "url": input_text,
            "timestamp": time.time(),
            "user_id": message.from_user.id,
        }

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🎵 Audio",
                        callback_data=f"ytdl_type_{short_id}_audio",
                    ),
                    InlineKeyboardButton(
                        "🎬 Video",
                        callback_data=f"ytdl_type_{short_id}_video",
                    ),
                ],
            ],
        )

        await message.reply_text(
            "What would you like to download?", reply_markup=keyboard
        )
    else:
        status_msg = await message.reply_text(
            f"🔍 **Searching YouTube for:** `{input_text}`..."
        )

        try:
            loop = asyncio.get_running_loop()
            info = await loop.run_in_executor(None, fetch_search_results, input_text)

            entries_raw = info.get("entries", [])
            entries: list[dict[str, object]] = []
            if isinstance(entries_raw, list):
                for entry in entries_raw:
                    if isinstance(entry, dict):
                        entries.append(entry)

            if not entries:
                await status_msg.edit_text("❌ No results found.")
                return

            short_id = uuid.uuid4().hex[:8]
            ytsearch_state[short_id] = {
                "results": entries,
                "timestamp": time.time(),
                "user_id": message.from_user.id if message.from_user else 0,
            }

            buttons: list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]] = []
            for i, entry in enumerate(entries):
                title = entry.get("title", "Unknown Title")
                title_text = title if isinstance(title, str) else "Unknown Title"
                display_title = (
                    f"{title_text[:40]}..." if len(title_text) > 40 else title_text
                )
                buttons.append(
                    [
                        InlineKeyboardButton(
                            f"{i + 1}. {display_title}",
                            callback_data=f"yts_{short_id}_{i}",
                        ),
                    ],
                )

            keyboard = InlineKeyboardMarkup(buttons)
            await status_msg.edit_text(
                f"**Search results for:** `{input_text}`",
                reply_markup=keyboard,
            )

        except (DownloadError, OSError, RuntimeError, ValueError) as err:
            logger.error(f"ytsearch error: {err}", exc_info=True)
            await status_msg.edit_text(
                f"❌ **An error occurred during search:**\n`{err}`",
            )


@on_callback_query(r"^ytdl_type_([a-f0-9]{8})_(audio|video)$")
async def handle_ytdl_type_selection(client: Client, query: CallbackQuery) -> None:
    """Handles media type selection before format selection.

    Args:
        client: Active bot client.
        query: Callback query with session and type.

    Returns:
        None
    """
    ytdl_state = get_ytdl_state(client)
    short_id = query.matches[0].group(1)
    media_type = cast(Literal["audio", "video"], query.matches[0].group(2))
    # Ensure the callback has a valid user associated with it.
    if not query.from_user:
        await query.answer("Session expired or invalid.", show_alert=True)
        return

    stored_user_id = ytdl_state[short_id].get("user_id")
    if not isinstance(stored_user_id, int):
        await query.answer("Session expired or invalid.", show_alert=True)
        return

    if stored_user_id != query.from_user.id:
        await query.answer("Session expired or invalid.", show_alert=True)
        return

    caller_id = query.from_user.id if query.from_user else 0
    if ytdl_state[short_id].get("user_id") != caller_id:
        await query.answer("This session belongs to another user.", show_alert=True)
        return

    ytdl_state[short_id]["type"] = media_type

    await query.edit_message_text("🔄 Fetching available formats... Please wait.")

    loop = asyncio.get_running_loop()
    url = ytdl_state[short_id].get("url")
    if not isinstance(url, str):
        await query.edit_message_text("❌ Session data is invalid.")
        return

    try:
        info = await loop.run_in_executor(None, fetch_formats, url)
        ytdl_state[short_id]["info"] = dict(info)

        buttons: list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]] = []
        formats_raw = info.get("formats", [])
        formats: list[dict[str, object]] = []
        if isinstance(formats_raw, list):
            for item in formats_raw:
                if isinstance(item, dict):
                    formats.append(item)

        if media_type == "video":
            # Deduplicate by (height, normalised_vcodec), keeping highest vbr.
            best_video: dict[tuple[int, str], dict[str, object]] = {}
            for fmt in formats:
                raw_vcodec = fmt.get("vcodec")
                height = fmt.get("height")
                if not isinstance(raw_vcodec, str) or raw_vcodec == "none":
                    continue
                if not isinstance(height, int) or height <= 0:
                    continue
                norm = normalize_vcodec(raw_vcodec)
                key = (height, norm)
                vbr_raw = fmt.get("vbr")
                vbr = float(vbr_raw) if isinstance(vbr_raw, (int, float)) else 0.0
                existing = best_video.get(key)
                if existing is None:
                    best_video[key] = fmt
                else:
                    existing_vbr_raw = existing.get("vbr")
                    existing_vbr = (
                        float(existing_vbr_raw)
                        if isinstance(existing_vbr_raw, (int, float))
                        else 0.0
                    )
                    if vbr > existing_vbr:
                        best_video[key] = fmt

            # Sort descending by (height, vbr), cap at 8.
            sorted_video = sorted(
                best_video.values(),
                key=lambda f: (
                    int(h) if isinstance(h := f.get("height"), int) else 0,
                    float(v) if isinstance(v := f.get("vbr"), (int, float)) else 0.0,
                ),
                reverse=True,
            )[:8]

            if not sorted_video:
                buttons.append(
                    [
                        InlineKeyboardButton(
                            "🌟 Best Video+Audio",
                            callback_data=f"ytdl_dl_{short_id}_best",
                        ),
                    ],
                )
            else:
                for fmt in sorted_video:
                    format_id_val = fmt.get("format_id")
                    if not isinstance(format_id_val, str):
                        continue
                    height_val = fmt["height"]
                    raw_vc = fmt.get("vcodec", "")
                    norm_vc = normalize_vcodec(str(raw_vc)) if raw_vc else ""
                    ext_val = fmt.get("ext")
                    vbr_val = fmt.get("vbr")

                    label = f"🎬 {height_val}p"
                    if norm_vc and norm_vc != "none":
                        label += f" • {norm_vc}"
                    if isinstance(ext_val, str) and ext_val:
                        label += f" • {ext_val}"
                    if isinstance(vbr_val, (int, float)) and vbr_val > 0:
                        label += f" • {float(vbr_val):.1f} Mbps"

                    fid = f"{format_id_val}+bestaudio"
                    buttons.append(
                        [
                            InlineKeyboardButton(
                                label,
                                callback_data=f"ytdl_dl_{short_id}_{fid}",
                            ),
                        ],
                    )

        else:
            # Collect audio-only formats, deduplicate by (normalised_acodec, abr).
            seen_audio: set[tuple[str, int]] = set()
            audio_formats: list[dict[str, object]] = []
            for fmt in formats:
                raw_acodec = fmt.get("acodec")
                raw_vcodec = fmt.get("vcodec")
                if not isinstance(raw_acodec, str) or raw_acodec == "none":
                    continue
                if not isinstance(raw_vcodec, str) or raw_vcodec != "none":
                    continue
                abr_raw = fmt.get("abr")
                abr_int = int(abr_raw) if isinstance(abr_raw, (int, float)) else 0
                norm_ac = normalize_acodec(raw_acodec)
                dedup_key = (norm_ac, abr_int)
                if dedup_key in seen_audio:
                    continue
                seen_audio.add(dedup_key)
                audio_formats.append(fmt)

            # Sort descending by abr.
            audio_formats.sort(
                key=lambda f: (
                    float(a) if isinstance(a := f.get("abr"), (int, float)) else 0.0
                ),
                reverse=True,
            )

            if not audio_formats:
                buttons.append(
                    [
                        InlineKeyboardButton(
                            "🎵 High Quality (MP3)",
                            callback_data=f"ytdl_dl_{short_id}_bestaudio",
                        ),
                    ],
                )
            else:
                for fmt in audio_formats:
                    format_id_val = fmt.get("format_id")
                    if not isinstance(format_id_val, str):
                        continue
                    raw_ac = fmt.get("acodec", "")
                    norm_ac = normalize_acodec(str(raw_ac)) if raw_ac else ""
                    abr_val = fmt.get("abr")
                    asr_val = fmt.get("asr")

                    label = "🎵"
                    if isinstance(abr_val, (int, float)) and abr_val > 0:
                        label += f" {int(abr_val)} kbps"
                    if norm_ac and norm_ac != "none":
                        label += f" • {norm_ac}"
                    if isinstance(asr_val, (int, float)) and asr_val > 0:
                        label += f" • {int(asr_val / 1000)} kHz"

                    buttons.append(
                        [
                            InlineKeyboardButton(
                                label,
                                callback_data=f"ytdl_dl_{short_id}_{format_id_val}",
                            ),
                        ],
                    )

        if not buttons:
            buttons.append(
                [
                    InlineKeyboardButton(
                        "🎥 Default Quality",
                        callback_data=f"ytdl_dl_{short_id}_best",
                    ),
                ],
            )

        keyboard = InlineKeyboardMarkup(buttons)
        title = info.get("title", "Select Format")
        title_text = title if isinstance(title, str) else "Select Format"
        await query.edit_message_text(
            f"**{title_text}**\nSelect your desired quality:",
            reply_markup=keyboard,
        )

    except (DownloadError, OSError, RuntimeError, ValueError) as err:
        logger.error(f"ytdl extract info error: {err}", exc_info=True)
        await query.edit_message_text(f"❌ Failed to fetch formats: {err}")


@on_callback_query(r"^ytdl_dl_([a-f0-9]{8})_(.*)$")
async def handle_ytdl_download(client: Client, query: CallbackQuery) -> None:
    """Downloads selected media format and uploads it back to chat.

    Args:
        client: Active bot client.
        query: Callback query with selected format.

    Returns:
        None
    """
    ytdl_state = get_ytdl_state(client)
    short_id = query.matches[0].group(1)
    format_id = query.matches[0].group(2)

    if not validate_format_id(format_id):
        await query.answer("Invalid format selection.", show_alert=True)
        return

    if short_id not in ytdl_state:
        await query.answer("Session expired or invalid.", show_alert=True)
        return

    session = ytdl_state[short_id]
    caller_id = query.from_user.id if query.from_user else 0
    if session.get("user_id") != caller_id:
        await query.answer("This session belongs to another user.", show_alert=True)
        return

    url = session.get("url")
    media_type = session.get("type")
    if not isinstance(url, str) or media_type not in {"audio", "video"}:
        await safe_edit_status_message(query.message, "❌ Session data is invalid.")
        return

    is_audio = media_type == "audio"
    logger.info(
        "[%s] starting media download: type=%s format=%s",
        short_id,
        media_type,
        format_id,
    )

    if format_id == "best":
        format_id = "bestvideo+bestaudio/best" if not is_audio else "bestaudio/best"

    await safe_edit_status_message(
        query.message,
        "🔎 **Resolving metadata...**\n"
        f"**Format:** `{format_id}`",
    )
    logger.info("[%s] phase=resolving-metadata", short_id)

    file_path: str | None = None
    progress_queue: asyncio.Queue[DownloadProgress] = asyncio.Queue()
    status_state: DownloadStatusState = {
        "status": "downloading",
        "downloaded_bytes": 0.0,
        "total_bytes": 0.0,
        "total_bytes_estimate": 0.0,
        "speed": 0.0,
        "eta": 0.0,
    }

    loop = asyncio.get_running_loop()

    def _enqueue_progress(progress: DownloadProgress) -> None:
        loop.call_soon_threadsafe(progress_queue.put_nowait, progress)

    try:
        download_future = loop.run_in_executor(
            None,
            download_video,
            url,
            format_id,
            is_audio,
            _enqueue_progress,
        )

        last_ui_update = 0.0
        last_terminal_update = 0.0
        await safe_edit_status_message(
            query.message,
            build_download_status_text(format_id, status_state),
        )
        logger.info("[%s] phase=downloading", short_id)

        while not download_future.done():
            drained = False
            while True:
                try:
                    update = progress_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

                drained = True
                status_value = update.get("status")
                if isinstance(status_value, str):
                    status_state["status"] = status_value

                downloaded = update.get("downloaded_bytes")
                if isinstance(downloaded, (int, float)):
                    status_state["downloaded_bytes"] = float(downloaded)

                total = update.get("total_bytes")
                if isinstance(total, (int, float)):
                    status_state["total_bytes"] = float(total)

                total_est = update.get("total_bytes_estimate")
                if isinstance(total_est, (int, float)):
                    status_state["total_bytes_estimate"] = float(total_est)

                speed = update.get("speed")
                if isinstance(speed, (int, float)):
                    status_state["speed"] = float(speed)

                eta = update.get("eta")
                if isinstance(eta, (int, float)):
                    status_state["eta"] = float(eta)

            now = time.time()
            if drained and now - last_ui_update >= STATUS_UPDATE_INTERVAL_SECONDS:
                await safe_edit_status_message(
                    query.message,
                    build_download_status_text(format_id, status_state),
                )
                last_ui_update = now

            if now - last_terminal_update >= STATUS_UPDATE_INTERVAL_SECONDS:
                total_bytes = status_state.get("total_bytes") or status_state.get(
                    "total_bytes_estimate",
                    0.0,
                )
                downloaded_bytes = status_state.get("downloaded_bytes", 0.0)
                progress_pct = (
                    (downloaded_bytes * 100.0 / total_bytes)
                    if total_bytes > 0
                    else 0.0
                )
                logger.info(
                    "[%s] phase=downloading progress=%.1f%% downloaded=%.2fMB",
                    short_id,
                    progress_pct,
                    downloaded_bytes / (1024 * 1024),
                )
                last_terminal_update = now

            await asyncio.sleep(0.2)

        dl_info = cast(DownloadResult, await download_future)
        await safe_edit_status_message(
            query.message,
            "⚙️ **Processing media...**\n"
            f"**Format:** `{format_id}`",
        )
        logger.info("[%s] phase=processing", short_id)

        file_path = dl_info["file_path"]
        resolved_file_path = file_path
        if not resolved_file_path:
            raise OSError("Download completed without a valid file path")

        await safe_edit_status_message(query.message, "📤 **Uploading...**")
        logger.info("[%s] phase=uploading path=%s", short_id, file_path)

        state: UploadProgressState = {"last_update": time.time()}

        if is_audio:
            await client.send_audio(
                chat_id=query.message.chat.id,
                audio=resolved_file_path,
                caption=f"🎵 **{dl_info['title']}**",
                progress=upload_progress,
                progress_args=(query.message, state),
            )
        else:
            await client.send_video(
                chat_id=query.message.chat.id,
                video=resolved_file_path,
                caption=f"🎥 **{dl_info['title']}**",
                progress=upload_progress,
                progress_args=(query.message, state),
            )

        await safe_edit_status_message(query.message, "✅ **Completed**")
        logger.info("[%s] phase=completed", short_id)
        await asyncio.sleep(2.0)
        await query.message.delete()

    except (DownloadError, OSError, RuntimeError, ValueError) as err:
        logger.error(f"ytdl error: {err}", exc_info=True)
        await safe_edit_status_message(query.message, f"❌ **An error occurred:**\n{err}")

    finally:
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
                logger.info(f"Cleaned up file: {file_path}")
            except OSError as cleanup_err:
                logger.warning(f"Failed to cleanup {file_path}: {cleanup_err}")

        if short_id in ytdl_state:
            del ytdl_state[short_id]


@on_callback_query(r"^yts_([a-f0-9]{8})_(\d+)$")
async def handle_ytsearch_selection(client: Client, query: CallbackQuery) -> None:
    """Converts a selected search result into a standard ytdl flow.

    Args:
        client: Active bot client.
        query: Callback query with search result index.

    Returns:
        None
    """
    ytdl_state = get_ytdl_state(client)
    ytsearch_state = get_ytsearch_state(client)
    short_id = query.matches[0].group(1)
    index = int(query.matches[0].group(2))

    if short_id not in ytsearch_state:
        await query.answer("Search session expired.", show_alert=True)
        return

    session = ytsearch_state[short_id]
    caller_id = query.from_user.id if query.from_user else 0
    if session.get("user_id") != caller_id:
        await query.answer("This session belongs to another user.", show_alert=True)
        return

    results = session.get("results", [])

    if index >= len(results):
        await query.answer("Invalid result.", show_alert=True)
        return

    selected_video = results[index]
    url_value = selected_video.get("url") or selected_video.get("webpage_url")
    video_url = url_value if isinstance(url_value, str) else ""

    if video_url and not video_url.startswith("http"):
        video_url = f"https://www.youtube.com/watch?v={video_url}"

    if not video_url or not validate_url(video_url):
        await query.answer("Could not resolve a valid video URL.", show_alert=True)
        return

    ytdl_short_id = uuid.uuid4().hex[:8]
    ytdl_state[ytdl_short_id] = {
        "url": video_url,
        "timestamp": time.time(),
        "user_id": caller_id,
    }

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🎵 Audio",
                    callback_data=f"ytdl_type_{ytdl_short_id}_audio",
                ),
                InlineKeyboardButton(
                    "🎬 Video",
                    callback_data=f"ytdl_type_{ytdl_short_id}_video",
                ),
            ],
            [
                InlineKeyboardButton(
                    "❌ Cancel",
                    callback_data=f"ytdl_cancel_{ytdl_short_id}",
                ),
            ],
        ],
    )

    title = selected_video.get("title", "Video")
    title_text = title if isinstance(title, str) else "Video"
    duration_text = format_duration(cast(int | float | None, selected_video.get("duration")))
    channel_value = selected_video.get("channel") or selected_video.get("uploader")
    channel_text = channel_value if isinstance(channel_value, str) else "Unknown"
    await query.edit_message_text(
        "**✅ Video Selected**\n\n"
        f"**Title:** [{title_text}]({video_url})\n"
        f"**Duration:** `{duration_text}`\n"
        f"**Channel:** `{channel_text}`\n\n"
        "Choose what you want to download:",
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )

    del ytsearch_state[short_id]


@on_callback_query(r"^ytdl_cancel_([a-f0-9]{8})$")
async def handle_ytdl_cancel(client: Client, query: CallbackQuery) -> None:
    """Cancels a pending ytdl selection and removes temporary state.

    Args:
        client: Active bot client.
        query: Callback query containing ytdl short session id.

    Returns:
        None
    """
    ytdl_state = get_ytdl_state(client)
    short_id = query.matches[0].group(1)

    if short_id in ytdl_state:
        caller_id = query.from_user.id if query.from_user else 0
        if ytdl_state[short_id].get("user_id") != caller_id:
            await query.answer("This session belongs to another user.", show_alert=True)
            return
        del ytdl_state[short_id]

    await query.answer("Cancelled")
    await query.message.delete()

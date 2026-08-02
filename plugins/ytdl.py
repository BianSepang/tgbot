"""YouTube download and search command handlers."""

import asyncio
import logging
import time
import urllib.parse
import uuid
from typing import Literal, cast

from pyrogram.client import Client
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from yt_dlp.utils import DownloadError

from core.handler import command, on_callback_query
from core.message import SafeCallbackQuery, SafeMessage
from utils import aria2_client as _aria2
from utils.aria2_client import (
    GenericTaskEntry,
    cleanup_file,
    cleanup_generic_status_entry,
    get_chat_state,
    refresh_chat_status_panel,
    replace_status_panel,
)
from utils.download_upload import (
    StatusEntry,
    format_duration,
    reset_transfer_status,
    update_transfer_status,
)
from utils.fileio import file_exists
from utils.media_utils import FFMPEG_AVAILABLE
from utils.ytdl_session import get_ytdl_state, get_ytsearch_state
from utils.ytdl_utils import (
    DownloadProgress,
    DownloadResult,
    _AdaptiveStreamError,
    download_video,
    fetch_formats,
    fetch_search_results,
    validate_format_id,
    validate_url,
)
from utils.ytdl_utils import (
    build_audio_format_buttons as _build_audio_format_buttons,
)
from utils.ytdl_utils import (
    build_video_format_buttons as _build_video_format_buttons,
)
from utils.ytdl_utils import (
    download_via_aria2c as _download_via_aria2c,
)
from utils.ytdl_utils import (
    monitor_download_progress as _monitor_download_progress,
)
from utils.ytdl_utils import (
    raise_if_ytdl_cancelled as _raise_if_ytdl_cancelled,
)
from utils.ytdl_utils import (
    send_download_result as _send_download_result,
)
from utils.ytdl_utils import (
    validate_session_owner as _validate_session_owner,
)

logger = logging.getLogger(__name__)


@command(
    "ytdl",
    category="Media",
    description="Interactive video/audio downloader and search. Use /ytdl <URL or query>",
    plugin="ytdl",
    usage="<URL or search query>",
)
async def ytdl_command(client: Client, message: SafeMessage) -> None:
    """Handles ytdl command for direct URLs and text search queries.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    if not FFMPEG_AVAILABLE:
        await message.reply_text(
            "❌ `ffmpeg` is not installed or not on PATH.\n"
            "Install `ffmpeg` (Debian/Ubuntu: `sudo apt install ffmpeg`, "
            "Arch: `sudo pacman -S ffmpeg`) and restart the bot."
        )
        return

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
            await message.reply_text("❌ Unable to determine your user identity for this request.")
            return
        short_id = uuid.uuid4().hex[:8]

        ytdl_state[short_id] = {
            "url": input_text,
            "timestamp": time.time(),
            "user_id": message.from_user.id,
            "command_message_id": message.id,
        }
        logger.info(
            "command=ytdl url short_id=%s url=%s user_id=%d chat_id=%d msg_id=%d",
            short_id,
            input_text,
            message.from_user.id,
            message.chat_id,
            message.id,
        )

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

        await message.reply_text("What would you like to download?", reply_markup=keyboard)
    else:
        status_msg = await message.reply_text(f"🔍 **Searching YouTube for:** `{input_text}`...")

        try:
            info = await fetch_search_results(input_text)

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
            logger.info(
                "command=ytdl search short_id=%s query=%r results=%d"
                " user_id=%d chat_id=%d msg_id=%d",
                short_id,
                input_text,
                len(entries),
                message.from_user.id if message.from_user else 0,
                message.chat_id,
                message.id,
            )

            buttons: list[list[InlineKeyboardButton]] = []
            for i, entry in enumerate(entries):
                title = entry.get("title", "Unknown Title")
                title_text = title if isinstance(title, str) else "Unknown Title"
                display_title = f"{title_text[:40]}..." if len(title_text) > 40 else title_text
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
            logger.error("ytsearch error: %s", err, exc_info=True)
            await status_msg.edit_text(
                f"❌ **An error occurred during search:**\n`{err}`",
            )


@on_callback_query(r"^ytdl_type_([a-f0-9]{8})_(audio|video)$")
async def handle_ytdl_type_selection(client: Client, query: SafeCallbackQuery) -> None:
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

    if not await _validate_session_owner(query, ytdl_state, short_id):
        return

    ytdl_state[short_id]["type"] = media_type

    await query.edit_message_text("🔄 Fetching available formats... Please wait.")

    url = ytdl_state[short_id].get("url")
    if not isinstance(url, str):
        await query.edit_message_text("❌ Session data is invalid.")
        return

    try:
        info = await fetch_formats(url)
        ytdl_state[short_id]["info"] = dict(info)

        formats_raw = info.get("formats", [])
        formats: list[dict[str, object]] = []
        if isinstance(formats_raw, list):
            for item in formats_raw:
                if isinstance(item, dict):
                    formats.append(item)

        if media_type == "video":
            buttons = _build_video_format_buttons(formats, short_id)
        else:
            buttons = _build_audio_format_buttons(formats, short_id)

        if not buttons:
            buttons: list[list[InlineKeyboardButton]] = [
                [
                    InlineKeyboardButton(
                        "🎥 Default Quality",
                        callback_data=f"ytdl_dl_{short_id}_best",
                    ),
                ],
            ]

        keyboard = InlineKeyboardMarkup(buttons)
        title = info.get("title", "Select Format")
        title_text = title if isinstance(title, str) else "Select Format"
        await query.edit_message_text(
            f"**{title_text}**\nSelect your desired quality:",
            reply_markup=keyboard,
        )

    except (DownloadError, OSError, RuntimeError, ValueError) as err:
        logger.error("ytdl extract info error: %s", err, exc_info=True)
        await query.edit_message_text(f"❌ **Failed to fetch formats:**\n`{err}`")


async def _execute_download(
    client: Client,
    query: SafeCallbackQuery,
    short_id: str,
    url: str,
    format_id: str,
    is_audio: bool,
    convert_to_mp3: bool,
    convert_to_mp4: bool = False,
) -> None:
    """Runs the yt-dlp download, Telegram upload, and cleanup for a media request.

    This private coroutine is shared between the direct-download path
    (video and audio bestaudio) and the output-format-choice path (audio
    with a specific format ID).

    Args:
        client: Active bot client.
        query: Callback query whose message is used for status edits.
        short_id: Session identifier used for logging and state cleanup.
        url: Media source URL.
        format_id: yt-dlp format selector string.
        is_audio: True when the result should be uploaded as audio.
        convert_to_mp3: True to transcode audio to MP3 via FFmpeg;
            False to preserve the native container. Ignored for video.
        convert_to_mp4: True to remux video to MP4 container via FFmpeg;
            False to preserve the native container. Ignored for audio.

    Returns:
        None
    """
    ytdl_state = get_ytdl_state(client)
    _cmd_msg_id: int | None = ytdl_state[short_id].get("command_message_id")
    owner_id = ytdl_state[short_id].get("user_id")

    chat_id = query.message.chat_id
    state = get_chat_state(chat_id)
    cancel_event = asyncio.Event()
    current_task = asyncio.current_task()

    file_path: str | None = None
    thumbnail_path: str | None = None
    dl_info: DownloadResult | None = None
    download_future: asyncio.Task[DownloadResult] | None = None
    _dl_start: float = time.time()

    # Prefer a human-readable title over the raw yt-dlp format selector.
    _info_raw = ytdl_state[short_id].get("info")
    _initial_name = "ytdl download"
    if isinstance(_info_raw, dict):
        _raw_title = _info_raw.get("title")
        if isinstance(_raw_title, str) and _raw_title:
            _initial_name = _raw_title

    status_entry: StatusEntry = {
        "id": short_id,
        "filename": _initial_name,
        "status": "downloading",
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

    # Register in shared panel and refresh (delete old panel, send fresh one).
    async with state.lock:
        state.generic_entries[short_id] = status_entry
        if current_task is not None:
            state.generic_tasks[short_id] = GenericTaskEntry(
                task=current_task,
                user_id=owner_id if isinstance(owner_id, int) else 0,
                kind="ytdl",
                cancel_event=cancel_event,
            )
    await replace_status_panel(client, chat_id, state, reply_to_message_id=query.message.id)

    # Delete the callback query's inline keyboard message since the shared
    # panel now serves as the status display.
    try:
        await query.message.delete()
    except Exception:
        pass

    async def _refresh() -> None:
        await refresh_chat_status_panel(client, chat_id, state)

    logger.info(
        "[%s] phase=resolving-metadata url=%s user_id=%s chat_id=%d",
        short_id,
        url,
        owner_id if isinstance(owner_id, int) else "unknown",
        chat_id,
    )

    try:
        _use_ytdlp = not _aria2.is_available()
        if not _use_ytdlp:
            try:
                # aria2c RPC path — granular progress via tell_status polling.
                dl_info = await _download_via_aria2c(
                    url,
                    format_id,
                    is_audio,
                    convert_to_mp3,
                    convert_to_mp4,
                    status_entry,
                    _refresh,
                    short_id,
                    _dl_start,
                )
            except _AdaptiveStreamError:
                # HLS/DASH stream detected — aria2c cannot concatenate segments.
                # Fall back silently to yt-dlp's built-in downloader.
                logger.info(
                    "[%s] adaptive stream detected; falling back to yt-dlp",
                    short_id,
                )
                _use_ytdlp = True
        if _use_ytdlp:
            # yt-dlp built-in downloader — also handles HLS/DASH via segments.
            progress_queue: asyncio.Queue[DownloadProgress] = asyncio.Queue()
            loop = asyncio.get_running_loop()

            def _enqueue_progress(progress: DownloadProgress) -> None:
                loop.call_soon_threadsafe(progress_queue.put_nowait, progress)

            download_future = asyncio.create_task(
                download_video(
                    url=url,
                    format_id=format_id,
                    is_audio=is_audio,
                    progress_hook=_enqueue_progress,
                    convert_to_mp3=convert_to_mp3,
                    convert_to_mp4=convert_to_mp4,
                ),
            )

            dl_info = await _monitor_download_progress(
                download_future,
                progress_queue,
                status_entry,
                _refresh,
                short_id,
                _dl_start,
            )

            status_entry["status"] = "processing"
            await _refresh()
            logger.info("[%s] phase=processing", short_id)

        assert dl_info is not None, "dl_info must be set by aria2c or yt-dlp path"
        file_path = dl_info["file_path"]
        thumbnail_path = dl_info.get("thumbnail_path")
        if not file_path:
            raise OSError("Download completed without a valid file path")

        # Update the panel name to the actual final display filename now that
        # the title and output extension are both known.
        _final_title = dl_info["title"].replace("/", "_").replace("\\", "_")
        status_entry["filename"] = f"{_final_title}.{dl_info['ext']}"

        reset_transfer_status(status_entry, status="uploading")
        await refresh_chat_status_panel(client, chat_id, state, force=True)
        logger.info("[%s] phase=uploading path=%s chat_id=%d", short_id, file_path, chat_id)

        _up_start: float = time.time()
        _up_last_state: list[float] = [0.0, _up_start]

        async def _ytdl_upload_progress(current: int, total: int) -> None:
            """Updates the status panel during the Telegram upload phase.

            Args:
                current: Bytes uploaded so far.
                total: Total file size in bytes.

            Returns:
                None
            """
            _raise_if_ytdl_cancelled(cancel_event, status_entry)
            _up_last_state[0], _up_last_state[1] = update_transfer_status(
                status_entry,
                current=current,
                total=total,
                started_at=_up_start,
                last_bytes=_up_last_state[0],
                last_tick=_up_last_state[1],
                status="uploading",
            )
            await _refresh()

        # Sanitize title for use in file_name: strip path separators.
        safe_title = dl_info["title"].replace("/", "_").replace("\\", "_")
        file_name = f"{safe_title}.{dl_info['ext']}"

        # Extract optional metadata into typed locals for the Pyrogram calls.
        _duration: int | None = dl_info.get("duration")
        _performer: str | None = dl_info.get("performer")
        _track_title: str | None = dl_info.get("track_title")
        _width: int | None = dl_info.get("width")
        _height: int | None = dl_info.get("height")

        await _send_download_result(
            client,
            chat_id=query.message.chat_id,
            file_path=file_path,
            file_name=file_name,
            title=dl_info["title"],
            thumbnail_path=thumbnail_path,
            is_audio=is_audio,
            duration=_duration,
            performer=_performer,
            track_title=_track_title,
            width=_width,
            height=_height,
            reply_to_message_id=_cmd_msg_id,
            progress=_ytdl_upload_progress,
        )

        _raise_if_ytdl_cancelled(cancel_event, status_entry)
        status_entry["status"] = "complete"
        status_entry["progress_pct"] = 100.0
        await _refresh()
        logger.info(
            "[%s] phase=completed url=%s user_id=%s chat_id=%d",
            short_id,
            url,
            owner_id if isinstance(owner_id, int) else "unknown",
            chat_id,
        )

    except asyncio.CancelledError:
        cancel_event.set()
        if download_future is not None and not download_future.done():
            download_future.cancel()
            try:
                await download_future
            except (asyncio.CancelledError, Exception):
                pass
        status_entry["status"] = "cancelled"
        status_entry["error_msg"] = ""
        try:
            await refresh_chat_status_panel(client, chat_id, state, force=True)
        except Exception:
            pass
    except (DownloadError, OSError, RuntimeError, ValueError) as err:
        logger.error(
            "command=ytdl error short_id=%s url=%s user_id=%s chat_id=%d error=%s",
            short_id,
            url,
            owner_id if isinstance(owner_id, int) else "unknown",
            chat_id,
            err,
            exc_info=True,
        )
        status_entry["status"] = "error"
        status_entry["error_msg"] = str(err)[:150]
        try:
            await refresh_chat_status_panel(client, chat_id, state, force=True)
        except Exception:
            pass

    finally:
        if file_path and await file_exists(file_path):
            await cleanup_file(file_path, logger)

        if thumbnail_path and await file_exists(thumbnail_path):
            await cleanup_file(thumbnail_path, logger)

        if short_id in ytdl_state:
            del ytdl_state[short_id]

        await cleanup_generic_status_entry(
            client,
            chat_id,
            state,
            entry_id=short_id,
            task_id=short_id,
        )


@on_callback_query(r"^ytdl_dl_([a-f0-9]{8})_(.*)$")
async def handle_ytdl_download(client: Client, query: SafeCallbackQuery) -> None:
    """Handles format selection and routes to the appropriate download flow.

    For video formats and bestaudio fallbacks the download starts immediately.
    For audio with a specific format ID the user is first prompted to choose
    between keeping the native container or converting to MP3.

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

    if not await _validate_session_owner(query, ytdl_state, short_id):
        return

    session = ytdl_state[short_id]
    url = session.get("url")
    media_type = session.get("type")
    if not isinstance(url, str) or media_type not in {"audio", "video"}:
        await query.message.edit_text("❌ Session data is invalid.")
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

    # For bare video format IDs (no selector operators) reconstruct the
    # bestaudio fallback chain that was stripped from callback_data to keep it
    # within Telegram's 64-byte limit.
    if not is_audio and "+" not in format_id and "/" not in format_id:
        format_id = f"{format_id}+bestaudio/{format_id}"

    # For specific audio format IDs let the user choose the output container
    # before the download begins. Bestaudio fallbacks go straight to MP3.
    if is_audio and format_id not in {"bestaudio", "bestaudio/best"}:
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🎵 Keep Native",
                        callback_data=f"ytdl_out_{short_id}_{format_id}_native",
                    ),
                    InlineKeyboardButton(
                        "🔄 Convert to MP3",
                        callback_data=f"ytdl_out_{short_id}_{format_id}_mp3",
                    ),
                ],
            ],
        )
        await query.edit_message_text("Choose the output format:", reply_markup=keyboard)
        return

    if is_audio:
        # Bestaudio fallback — convert directly to MP3.
        await _execute_download(
            client,
            query,
            short_id,
            url,
            format_id,
            is_audio=True,
            convert_to_mp3=True,
        )
        return

    # --- Video path ---
    # For the "best" fallback (expanded above) go straight to MP4.
    if format_id == "bestvideo+bestaudio/best":
        await _execute_download(
            client,
            query,
            short_id,
            url,
            format_id,
            is_audio=False,
            convert_to_mp3=False,
            convert_to_mp4=True,
        )
        return

    # Look up source container extension from session metadata to decide
    # whether a native-vs-MP4 step is needed.
    source_ext: str | None = None
    base_fid = format_id.split("+")[0]
    info_raw = session.get("info")
    if isinstance(info_raw, dict):
        fmt_list = info_raw.get("formats", [])
        if isinstance(fmt_list, list):
            for fmt_item in fmt_list:
                if isinstance(fmt_item, dict) and fmt_item.get("format_id") == base_fid:
                    ext_val = fmt_item.get("ext")
                    if isinstance(ext_val, str):
                        source_ext = ext_val
                    break

    if source_ext == "mp4":
        # Source video is MP4 but bestaudio may be Opus (incompatible with
        # MP4 containers).  Force the MP4 merge path so yt-dlp prefers
        # AAC audio and guarantees an MP4 output.
        await _execute_download(
            client,
            query,
            short_id,
            url,
            format_id,
            is_audio=False,
            convert_to_mp3=False,
            convert_to_mp4=True,
        )
        return

    # Non-MP4 source — prompt the user to keep native or remux to MP4.
    native_label = f"🎬 Keep Native (.{source_ext})" if source_ext else "🎬 Keep Native"
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    native_label,
                    callback_data=f"ytdl_out_{short_id}_{format_id}_native",
                ),
                InlineKeyboardButton(
                    "🔄 Convert to MP4",
                    callback_data=f"ytdl_out_{short_id}_{format_id}_mp4",
                ),
            ],
        ],
    )
    await query.edit_message_text("Choose the output container:", reply_markup=keyboard)


@on_callback_query(r"^ytdl_out_([a-f0-9]{8})_(.+?)_(native|mp3|mp4)$")
async def handle_ytdl_output(client: Client, query: SafeCallbackQuery) -> None:
    """Handles the output format container choice for audio and video downloads.

    Args:
        client: Active bot client.
        query: Callback query containing session ID, format ID, and output choice
            (``native`` or ``mp3`` for audio; ``native`` or ``mp4`` for video).

    Returns:
        None
    """
    ytdl_state = get_ytdl_state(client)
    short_id = query.matches[0].group(1)
    format_id = query.matches[0].group(2)
    raw_output = query.matches[0].group(3)

    if raw_output not in {"native", "mp3", "mp4"}:
        await query.answer("Invalid output format.", show_alert=True)
        return

    output_choice = cast(Literal["native", "mp3", "mp4"], raw_output)

    if not validate_format_id(format_id):
        await query.answer("Invalid format selection.", show_alert=True)
        return

    if not await _validate_session_owner(query, ytdl_state, short_id):
        return

    session = ytdl_state[short_id]
    url = session.get("url")
    media_type = session.get("type")
    if not isinstance(url, str) or media_type not in {"audio", "video"}:
        await query.message.edit_text("❌ Session data is invalid.")
        return

    is_audio = media_type == "audio"
    logger.info(
        "[%s] output choice: format=%s output=%s",
        short_id,
        format_id,
        output_choice,
    )

    if is_audio:
        await _execute_download(
            client,
            query,
            short_id,
            url,
            format_id,
            is_audio=True,
            convert_to_mp3=(output_choice == "mp3"),
        )
    else:
        await _execute_download(
            client,
            query,
            short_id,
            url,
            format_id,
            is_audio=False,
            convert_to_mp3=False,
            convert_to_mp4=(output_choice == "mp4"),
        )


@on_callback_query(r"^yts_([a-f0-9]{8})_(\d+)$")
async def handle_ytsearch_selection(client: Client, query: SafeCallbackQuery) -> None:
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

    if not await _validate_session_owner(query, ytsearch_state, short_id):
        return

    session = ytsearch_state[short_id]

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
    _origin_id = query.message.reply_to_message_id or query.message.id
    ytdl_state[ytdl_short_id] = {
        "url": video_url,
        "timestamp": time.time(),
        "user_id": query.from_user.id if query.from_user else 0,
        "command_message_id": _origin_id,
    }
    logger.info(
        "command=ytdl search_result_selected short_id=%s url=%s user_id=%d chat_id=%d",
        ytdl_short_id,
        video_url,
        query.from_user.id if query.from_user else 0,
        query.message.chat_id,
    )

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
    duration_text = format_duration(
        cast(int | float | None, selected_video.get("duration")),
        style="compact",
    )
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
async def handle_ytdl_cancel(client: Client, query: SafeCallbackQuery) -> None:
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
        if not await _validate_session_owner(query, ytdl_state, short_id):
            return
        del ytdl_state[short_id]

    await query.answer("Cancelled")
    await query.message.delete()

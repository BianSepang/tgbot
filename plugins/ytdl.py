"""YouTube download and search command handlers."""

import asyncio
import logging
import time
import urllib.parse
import uuid
from collections.abc import Callable, Coroutine, Mapping
from typing import Literal, cast

from pyrogram import Client
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardButtonBuy,
    InlineKeyboardMarkup,
)
from yt_dlp.utils import DownloadError

from core.config import DOWNLOAD_DIR_PATH
from core.handler import command, on_callback_query
from core.message import SafeCallbackQuery, SafeMessage
from utils import aria2_client as _aria2
from utils.aria2_client import GenericTaskEntry, get_chat_state, refresh_status_message
from utils.download_upload import (
    StatusEntry,
    cleanup_file,
    format_duration,
)
from utils.fileio import file_exists, remove_file
from utils.ytdl_session import get_ytdl_state, get_ytsearch_state
from utils.ytdl_utils import (
    DownloadProgress,
    DownloadResult,
    ExtractResult,
    _AdaptiveStreamError,
    download_video,
    extract_for_aria2,
    fetch_formats,
    fetch_search_results,
    normalize_acodec,
    normalize_vcodec,
    postprocess_aria2_download,
    validate_format_id,
    validate_url,
)

logger = logging.getLogger(__name__)

STATUS_UPDATE_INTERVAL_SECONDS: float = 5.0


def _raise_if_ytdl_cancelled(
    cancel_event: asyncio.Event,
    status_entry: StatusEntry | None = None,
) -> None:
    """Raises ``CancelledError`` once an active ytdl operation has been cancelled.

    Args:
        cancel_event: Event set by the cancel command.
        status_entry: Optional status entry to mark as cancelled before aborting.

    Returns:
        None

    Raises:
        asyncio.CancelledError: If the cancellation event has been set.
    """
    if not cancel_event.is_set():
        return
    if status_entry is not None:
        status_entry["status"] = "cancelled"
        status_entry["error_msg"] = ""
    raise asyncio.CancelledError


async def _validate_session_owner(
    query: SafeCallbackQuery,
    state: Mapping[str, Mapping[str, object]],
    short_id: str,
) -> bool:
    """Checks that the callback user owns the given session.

    Validates that the session exists, the query has an associated user, and
    that user matches the session owner.  On any failure the query is answered
    with an appropriate alert and ``False`` is returned.

    Args:
        query: Incoming callback query.
        state: Session dict (ytdl or ytsearch) keyed by short IDs.
        short_id: Session identifier extracted from callback data.

    Returns:
        ``True`` when ownership is confirmed; ``False`` otherwise.
    """
    if short_id not in state:
        await query.answer("Session expired or invalid.", show_alert=True)
        return False
    if not query.from_user:
        await query.answer("Session expired or invalid.", show_alert=True)
        return False
    if state[short_id].get("user_id") != query.from_user.id:
        await query.answer(
            "This session belongs to another user.",
            show_alert=True,
        )
        return False
    return True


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

            buttons: list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]] = []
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


def _build_video_format_buttons(
    formats: list[dict[str, object]],
    short_id: str,
) -> list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]]:
    """Builds inline keyboard buttons for available video formats.

    Deduplicates formats by ``(height, normalised_vcodec)`` keeping the
    highest bitrate variant, sorts descending, and caps at 8 entries.
    Falls back to a single "Best Video+Audio" button when no individual
    formats are available.

    Args:
        formats: Raw format dicts extracted by yt-dlp.
        short_id: Session identifier for callback data routing.

    Returns:
        Nested button list ready for ``InlineKeyboardMarkup``.
    """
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
                float(existing_vbr_raw) if isinstance(existing_vbr_raw, (int, float)) else 0.0
            )
            if vbr > existing_vbr:
                best_video[key] = fmt

    sorted_video = sorted(
        best_video.values(),
        key=lambda f: (
            int(h) if isinstance(h := f.get("height"), int) else 0,
            float(v) if isinstance(v := f.get("vbr"), (int, float)) else 0.0,
        ),
        reverse=True,
    )[:8]

    if not sorted_video:
        fallback: list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]] = [
            [
                InlineKeyboardButton(
                    "🌟 Best Video+Audio",
                    callback_data=f"ytdl_dl_{short_id}_best",
                ),
            ],
        ]
        return fallback

    buttons: list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]] = []
    for fmt in sorted_video:
        format_id_val = fmt.get("format_id")
        if not isinstance(format_id_val, str):
            continue
        if not validate_format_id(format_id_val):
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

        fid = format_id_val
        if len(label) > 64:
            label = label[:61] + "\u2026"
        buttons.append(
            [
                InlineKeyboardButton(
                    label,
                    callback_data=f"ytdl_dl_{short_id}_{fid}",
                ),
            ],
        )
    return buttons


def _build_audio_format_buttons(
    formats: list[dict[str, object]],
    short_id: str,
) -> list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]]:
    """Builds inline keyboard buttons for available audio-only formats.

    Deduplicates formats by ``(normalised_acodec, abr)`` and sorts
    descending by bitrate.  Falls back to a single "High Quality (MP3)"
    button when no individual formats are available.

    Args:
        formats: Raw format dicts extracted by yt-dlp.
        short_id: Session identifier for callback data routing.

    Returns:
        Nested button list ready for ``InlineKeyboardMarkup``.
    """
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

    audio_formats.sort(
        key=lambda f: float(a) if isinstance(a := f.get("abr"), (int, float)) else 0.0,
        reverse=True,
    )

    if not audio_formats:
        fallback: list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]] = [
            [
                InlineKeyboardButton(
                    "🎵 High Quality (MP3)",
                    callback_data=f"ytdl_dl_{short_id}_bestaudio",
                ),
            ],
        ]
        return fallback

    buttons: list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]] = []
    for fmt in audio_formats:
        format_id_val = fmt.get("format_id")
        if not isinstance(format_id_val, str):
            continue
        raw_ac = fmt.get("acodec", "")
        norm_ac = normalize_acodec(str(raw_ac)) if raw_ac else ""
        abr_val = fmt.get("abr")
        asr_val = fmt.get("asr")

        ext_val = fmt.get("ext")
        label = "🎵"
        if isinstance(abr_val, (int, float)) and abr_val > 0:
            label += f" {int(abr_val)} kbps"
        if norm_ac and norm_ac != "none":
            label += f" • {norm_ac}"
        if isinstance(asr_val, (int, float)) and asr_val > 0:
            label += f" • {int(asr_val / 1000)} kHz"
        if isinstance(ext_val, str) and ext_val:
            label += f" • .{ext_val}"
        if len(label) > 64:
            label = label[:61] + "…"

        buttons.append(
            [
                InlineKeyboardButton(
                    label,
                    callback_data=f"ytdl_dl_{short_id}_{format_id_val}",
                ),
            ],
        )
    return buttons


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
            buttons: list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]] = [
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


async def _monitor_download_progress(
    download_future: asyncio.Future[DownloadResult],
    progress_queue: asyncio.Queue[DownloadProgress],
    status_entry: StatusEntry,
    refresh: "Callable[[], Coroutine[None, None, None]]",
    format_id: str,
    short_id: str,
    start_time: float,
) -> DownloadResult:
    """Drains the progress queue and updates the UI while a download runs.

    Blocks until ``download_future`` completes, periodically editing the
    status message and logging progress to the terminal.

    Args:
        download_future: Future wrapping the ``download_video`` executor call.
        progress_queue: Queue receiving yt-dlp progress payloads from the
            download thread.
        status_entry: Mutable :class:`StatusEntry` dict tracking download progress.
        refresh: Async callable that re-renders the shared status panel.
        format_id: yt-dlp format selector (for display).
        short_id: Session identifier (for logging).
        start_time: Unix timestamp when the download phase started.

    Returns:
        The ``DownloadResult`` produced by the download future on completion.
    """
    last_terminal_update = 0.0
    await refresh()
    logger.info("[%s] phase=downloading", short_id)

    try:
        while not download_future.done():
            drained = False
            while True:
                try:
                    update = progress_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

                drained = True
                for update_key, entry_key in (
                    ("downloaded_bytes", "current_bytes"),
                    ("total_bytes", "total_bytes"),
                    ("speed", "speed"),
                    ("eta", "eta"),
                ):
                    val = update.get(update_key)
                    if isinstance(val, (int, float)):
                        status_entry[entry_key] = float(val)  # type: ignore[literal-required]

                # Use total_bytes_estimate as fallback when total_bytes is unknown.
                if status_entry["total_bytes"] == 0.0:
                    tbest = update.get("total_bytes_estimate")
                    if isinstance(tbest, (int, float)):
                        status_entry["total_bytes"] = float(tbest)

                dl = status_entry["current_bytes"]
                tot = status_entry["total_bytes"]
                status_entry["progress_pct"] = (dl * 100.0 / tot) if tot > 0 else 0.0
                status_entry["elapsed"] = time.time() - start_time

            now = time.time()
            if drained:
                await refresh()

            if now - last_terminal_update >= STATUS_UPDATE_INTERVAL_SECONDS:
                logger.info(
                    "[%s] phase=downloading progress=%.1f%% downloaded=%.2fMB",
                    short_id,
                    status_entry["progress_pct"],
                    status_entry["current_bytes"] / (1024 * 1024),
                )
                last_terminal_update = now

            await asyncio.sleep(0.2)

        return cast(DownloadResult, await download_future)
    except asyncio.CancelledError:
        if not download_future.done():
            download_future.cancel()
            try:
                await download_future
            except (asyncio.CancelledError, Exception):
                pass
        raise


async def _monitor_aria2_downloads(
    gids: list[str],
    status_entry: StatusEntry,
    refresh: "Callable[[], Coroutine[None, None, None]]",
    format_id: str,
    short_id: str,
    start_time: float,
) -> None:
    """Polls the aria2c RPC daemon for a set of GIDs and updates the Telegram UI.

    Runs until every GID reaches a terminal state (``"complete"``).  Raises
    :class:`RuntimeError` if any GID transitions to ``"error"`` or
    ``"removed"``.  Progress from all GIDs is aggregated so that multi-stream
    downloads (video + audio) show a single combined percentage.

    Args:
        gids: aria2c download GIDs to monitor — one per stream.
        status_entry: Mutable :class:`StatusEntry` dict used for progress display.
        refresh: Async callable that re-renders the shared status panel.
        format_id: Format selector string used in the status display.
        short_id: Session identifier for log context.
        start_time: Unix timestamp when the download phase started.

    Returns:
        None

    Raises:
        RuntimeError: When any aria2c download reports an error or is removed
            externally before completion.
    """
    last_terminal_update = 0.0
    await refresh()

    while True:
        total_bytes = 0.0
        completed_bytes = 0.0
        total_speed = 0.0
        all_done = True

        for gid in gids:
            try:
                st = await _aria2.tell_status(gid)
            except Exception:
                all_done = False
                continue

            aria2_status = str(st.get("status", ""))
            if aria2_status == "error":
                err_msg = (
                    str(st.get("errorMessage", "")) or f"error code {st.get('errorCode', '?')}"
                )
                raise RuntimeError(f"aria2c download error: {err_msg}")
            if aria2_status == "removed":
                raise RuntimeError("aria2c download was removed externally")

            if aria2_status != "complete":
                all_done = False

            total_bytes += int(st.get("totalLength", 0))
            completed_bytes += int(st.get("completedLength", 0))
            total_speed += int(st.get("downloadSpeed", 0))

        status_entry["current_bytes"] = completed_bytes
        status_entry["total_bytes"] = total_bytes
        status_entry["speed"] = total_speed
        status_entry["eta"] = (
            (total_bytes - completed_bytes) / total_speed
            if total_speed > 0 and total_bytes > completed_bytes
            else 0.0
        )
        status_entry["progress_pct"] = (
            (completed_bytes * 100.0 / total_bytes) if total_bytes > 0 else 0.0
        )
        status_entry["elapsed"] = time.time() - start_time

        now = time.time()
        if not all_done:
            await refresh()

        if now - last_terminal_update >= STATUS_UPDATE_INTERVAL_SECONDS:
            logger.info(
                "[%s] aria2c progress=%.1f%% speed=%.2f MB/s",
                short_id,
                status_entry["progress_pct"],
                total_speed / (1024 * 1024),
            )
            last_terminal_update = now

        if all_done:
            status_entry["current_bytes"] = total_bytes
            status_entry["total_bytes"] = total_bytes
            status_entry["speed"] = 0.0
            status_entry["eta"] = 0.0
            status_entry["progress_pct"] = 100.0
            status_entry["elapsed"] = time.time() - start_time
            await refresh()
            return

        await asyncio.sleep(2.0)


async def _download_via_aria2c(
    url: str,
    format_id: str,
    is_audio: bool,
    convert_to_mp3: bool,
    convert_to_mp4: bool,
    status_entry: StatusEntry,
    refresh: "Callable[[], Coroutine[None, None, None]]",
    short_id: str,
    start_time: float,
) -> DownloadResult:
    """Extracts stream URLs, downloads via aria2c RPC, and runs postprocessing.

    Orchestrates the three-phase aria2c download workflow:

    1. yt-dlp ``extract_info(download=False)`` resolves direct stream URLs.
    2. Each stream is submitted to the running aria2c RPC daemon via
       :func:`utils.aria2_client.add_uri`.
     3. :func:`_monitor_aria2_downloads` polls for progress, updating the
         shared Telegram status panel via the central per-chat refresh gate.
    4. :func:`postprocess_aria2_download` merges / transcodes the downloaded
       files with ffmpeg and returns a :class:`DownloadResult`.

    On any failure, all in-flight aria2c GIDs are cancelled and all partial
    download files are removed before the exception propagates.

    Args:
        url: Source media URL (already validated by the caller).
        format_id: yt-dlp format selector string.
        is_audio: ``True`` when the result should be an audio upload.
        convert_to_mp3: ``True`` to transcode the audio stream to MP3.
        convert_to_mp4: ``True`` to remux the video output to an MP4 container.
        status_entry: Mutable :class:`StatusEntry` dict used for progress display.
        refresh: Async callable that re-renders the shared status panel.
        short_id: Session identifier for log context.
        start_time: Unix timestamp when the download phase started.

    Returns:
        Completed :class:`DownloadResult` ready for Telegram upload.

    Raises:
        ValueError: When yt-dlp cannot resolve stream URLs for the request.
        RuntimeError: When an aria2c download reports a terminal error.
        OSError: When postprocessing (ffmpeg) fails to produce an output file.
    """
    extract_result: ExtractResult = await extract_for_aria2(
        url,
        format_id,
        is_audio,
        convert_to_mp3,
        convert_to_mp4,
    )
    streams = extract_result["streams"]

    gids: list[str] = []
    for stream in streams:
        gid = await _aria2.add_uri(
            stream["url"],
            headers=stream["headers"] or None,
            out=stream["filename"],
        )
        gids.append(gid)
        logger.info(
            "[%s] aria2c queued gid=%s filename=%s",
            short_id,
            gid,
            stream["filename"],
        )

    stream_paths = [str(DOWNLOAD_DIR_PATH / s["filename"]) for s in streams]

    async def _cleanup_partial_downloads() -> None:
        """Cancels queued aria2 downloads and removes any partial files."""
        for gid in gids:
            try:
                await _aria2.remove_download(gid)
            except Exception:
                pass
        for path in stream_paths:
            try:
                await remove_file(path)
            except OSError:
                pass

    try:
        await _monitor_aria2_downloads(
            gids,
            status_entry,
            refresh,
            format_id,
            short_id,
            start_time,
        )
    except asyncio.CancelledError:
        await _cleanup_partial_downloads()
        raise
    except Exception:
        await _cleanup_partial_downloads()
        raise

    await refresh()
    logger.info("[%s] phase=postprocessing", short_id)

    return await postprocess_aria2_download(
        extract_result=extract_result,
        downloaded_paths=stream_paths,
        is_audio=is_audio,
        convert_to_mp3=convert_to_mp3,
        convert_to_mp4=convert_to_mp4,
    )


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

    chat_id = query.message.chat.id
    state = get_chat_state(chat_id)
    cancel_event = asyncio.Event()
    current_task = asyncio.current_task()

    file_path: str | None = None
    thumbnail_path: str | None = None
    dl_info: DownloadResult | None = None
    download_future: asyncio.Task[DownloadResult] | None = None
    _dl_start: float = time.time()
    status_entry: StatusEntry = {
        "id": short_id,
        "filename": format_id,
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
        if state.status_message is not None:
            try:
                await state.status_message.delete()
            except Exception:
                pass
            state.status_message = None
        state.last_edit = 0.0
        await refresh_status_message(client, chat_id, state, reply_to_message_id=query.message.id)

    # Delete the callback query's inline keyboard message since the shared
    # panel now serves as the status display.
    try:
        await query.message.delete()
    except Exception:
        pass

    async def _refresh() -> None:
        async with state.lock:
            if state.status_message is None:
                state.last_edit = 0.0
            await refresh_status_message(client, chat_id, state)

    logger.info("[%s] phase=resolving-metadata", short_id)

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
                format_id,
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

        status_entry["status"] = "uploading"
        status_entry["progress_pct"] = 0.0
        status_entry["current_bytes"] = 0.0
        status_entry["total_bytes"] = 0.0
        status_entry["speed"] = 0.0
        status_entry["eta"] = 0.0
        status_entry["elapsed"] = 0.0
        await _refresh()
        logger.info("[%s] phase=uploading path=%s", short_id, file_path)

        _up_start: float = time.time()
        _up_last_bytes: int = 0
        _up_last_tick: float = _up_start

        async def _ytdl_upload_progress(current: int, total: int) -> None:
            """Updates the status panel during the Telegram upload phase.

            Args:
                current: Bytes uploaded so far.
                total: Total file size in bytes.

            Returns:
                None
            """
            _raise_if_ytdl_cancelled(cancel_event, status_entry)
            nonlocal _up_last_bytes, _up_last_tick

            now = time.time()

            tick_delta = now - _up_last_tick
            up_elapsed = now - _up_start
            speed = (
                (current - _up_last_bytes) / tick_delta
                if tick_delta > 0
                else (current / up_elapsed if up_elapsed > 0 else 0.0)
            )
            _up_last_bytes = current
            _up_last_tick = now

            pct = current * 100.0 / total if total > 0 else 0.0
            eta = (total - current) / speed if speed > 0 and total > current else 0.0

            status_entry["status"] = "uploading"
            status_entry["progress_pct"] = pct
            status_entry["current_bytes"] = float(current)
            status_entry["total_bytes"] = float(total)
            status_entry["speed"] = speed
            status_entry["eta"] = eta
            status_entry["elapsed"] = up_elapsed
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

        if is_audio:
            try:
                await client.send_audio(
                    chat_id=query.message.chat.id,
                    audio=file_path,
                    file_name=file_name,
                    caption=f"🎵 **{dl_info['title']}**",
                    # Pyrogram defaults: duration=0, performer=None, title=None,
                    # thumb=None.  The stubs are stricter than the implementation.
                    duration=_duration if _duration is not None else 0,
                    performer=_performer,  # pyright: ignore[reportArgumentType]
                    title=_track_title,  # pyright: ignore[reportArgumentType]
                    thumb=thumbnail_path,  # pyright: ignore[reportArgumentType]
                    reply_to_message_id=_cmd_msg_id,  # pyright: ignore[reportArgumentType]
                    progress=_ytdl_upload_progress,
                )
            except Exception:
                # Original command message is gone or unreachable — send
                # the file as a plain (non-reply) message.
                await client.send_audio(
                    chat_id=query.message.chat.id,
                    audio=file_path,
                    file_name=file_name,
                    caption=f"🎵 **{dl_info['title']}**",
                    duration=_duration if _duration is not None else 0,
                    performer=_performer,  # pyright: ignore[reportArgumentType]
                    title=_track_title,  # pyright: ignore[reportArgumentType]
                    thumb=thumbnail_path,  # pyright: ignore[reportArgumentType]
                    progress=_ytdl_upload_progress,
                )
        else:
            try:
                await client.send_video(
                    chat_id=query.message.chat.id,
                    video=file_path,
                    file_name=file_name,
                    caption=f"🎥 **{dl_info['title']}**",
                    # Pyrogram defaults: duration=0, width=0, height=0, thumb=None.
                    # The stubs are stricter than the implementation.
                    duration=_duration if _duration is not None else 0,
                    width=_width if _width is not None else 0,
                    height=_height if _height is not None else 0,
                    supports_streaming=True,
                    thumb=thumbnail_path,  # pyright: ignore[reportArgumentType]
                    reply_to_message_id=_cmd_msg_id,  # pyright: ignore[reportArgumentType]
                    progress=_ytdl_upload_progress,
                )
            except Exception:
                # Original command message is gone or unreachable — send
                # the file as a plain (non-reply) message.
                await client.send_video(
                    chat_id=query.message.chat.id,
                    video=file_path,
                    file_name=file_name,
                    caption=f"🎥 **{dl_info['title']}**",
                    duration=_duration if _duration is not None else 0,
                    width=_width if _width is not None else 0,
                    height=_height if _height is not None else 0,
                    supports_streaming=True,
                    thumb=thumbnail_path,  # pyright: ignore[reportArgumentType]
                    progress=_ytdl_upload_progress,
                )

        _raise_if_ytdl_cancelled(cancel_event, status_entry)
        status_entry["status"] = "done"
        status_entry["progress_pct"] = 100.0
        await _refresh()
        logger.info("[%s] phase=completed", short_id)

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
            await _refresh()
        except Exception:
            pass
    except (DownloadError, OSError, RuntimeError, ValueError) as err:
        logger.error("ytdl error: %s", err, exc_info=True)
        status_entry["status"] = "error"
        status_entry["error_msg"] = str(err)[:150]
        try:
            await _refresh()
        except Exception:
            pass

    finally:
        if file_path and await file_exists(file_path):
            await cleanup_file(file_path, logger)

        if thumbnail_path and await file_exists(thumbnail_path):
            await cleanup_file(thumbnail_path, logger)

        if short_id in ytdl_state:
            del ytdl_state[short_id]

        # Deregister from shared panel and clean up if no tasks remain.
        _final_msg: SafeMessage | None = None
        async with state.lock:
            state.generic_tasks.pop(short_id, None)
            state.generic_entries.pop(short_id, None)
            if not state.entries and not state.generic_entries and state.status_message is not None:
                _final_msg = state.status_message
                state.status_message = None
            elif state.generic_entries or state.entries:
                state.last_edit = 0.0
                try:
                    await refresh_status_message(client, chat_id, state)
                except Exception:
                    pass
        if _final_msg is not None:
            try:
                await _final_msg.delete()
            except Exception:
                pass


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

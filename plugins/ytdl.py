"""YouTube download and search command handlers."""

import asyncio
import ipaddress
import logging
import os
import re
import time
import urllib.parse
import uuid
from typing import Literal, TypedDict, cast

from pyrogram import Client
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardButtonBuy,
    InlineKeyboardMarkup,
    Message,
)
from yt_dlp.utils import DownloadError

from core.handler import command, on_callback_query
from utils.download_upload import UploadProgressState
from utils.download_upload import upload_progress
from utils.ytdl_utils import (
    DownloadResult,
    DownloadProgress,
    download_video,
    fetch_formats,
    fetch_search_results,
)


class YtdlSession(TypedDict, total=False):
    """Runtime state for a pending ytdl interaction."""

    url: str
    timestamp: float
    type: Literal["audio", "video"]
    info: dict[str, object]
    user_id: int


class YtSearchSession(TypedDict):
    """Runtime state for cached YouTube search results."""

    results: list[dict[str, object]]
    timestamp: float
    user_id: int


YTDL_STATE_ATTR = "_ytdl_state"
YTSEARCH_STATE_ATTR = "_ytsearch_state"

logger = logging.getLogger(__name__)

STATUS_UPDATE_INTERVAL_SECONDS = 5.0
# Sessions older than this are silently evicted to prevent unbounded growth.
SESSION_TTL_SECONDS = 3600.0

os.makedirs("downloads", exist_ok=True)


class DownloadStatusState(TypedDict):
    """Mutable status state used to render download progress updates."""

    status: str
    downloaded_bytes: float
    total_bytes: float
    total_bytes_estimate: float
    speed: float
    eta: float


def _format_megabytes(value: float) -> str:
    """Formats bytes as megabytes for UI output.

    Args:
        value: Byte count.

    Returns:
        Formatted size string.
    """
    return f"{value / (1024 * 1024):.2f} MB"


def _format_duration(duration_seconds: int | float | None) -> str:
    """Formats seconds into HH:MM:SS or MM:SS.

    Args:
        duration_seconds: Duration in seconds.

    Returns:
        Formatted duration text.
    """
    if not isinstance(duration_seconds, (int, float)) or duration_seconds < 0:
        return "Unknown"

    total = int(duration_seconds)
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)

    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def _build_progress_bar(percentage: float, width: int = 12) -> str:
    """Builds a fixed-width ASCII progress bar.

    Args:
        percentage: Completion percentage from 0.0 to 100.0.
        width: Number of slots in the bar.

    Returns:
        A progress bar string.
    """
    clamped = max(0.0, min(100.0, percentage))
    filled = int(round((clamped / 100.0) * width))
    return f"[{'●' * filled}{'○' * (width - filled)}]"


def _build_download_status_text(
    format_id: str,
    state: DownloadStatusState,
) -> str:
    """Renders Telegram text for the current download phase.

    Args:
        format_id: Selected yt-dlp format id.
        state: Current download progress status.

    Returns:
        Markdown text for status message updates.
    """
    downloaded = state.get("downloaded_bytes", 0.0)
    total = state.get("total_bytes") or state.get("total_bytes_estimate") or 0.0
    percentage = (downloaded * 100.0 / total) if total > 0 else 0.0
    progress_bar = _build_progress_bar(percentage)
    speed = state.get("speed", 0.0)
    eta = state.get("eta", 0.0)

    lines = [
        "⏳ **Downloading...**",
        f"**Format:** `{format_id}`",
        "",
        f"{progress_bar} **{percentage:.1f}%**",
    ]

    if total > 0:
        lines.append(f"**Size:** {_format_megabytes(downloaded)} / {_format_megabytes(total)}")
    else:
        lines.append(f"**Downloaded:** {_format_megabytes(downloaded)}")

    if speed > 0:
        lines.append(f"**Speed:** {_format_megabytes(speed)}/s")

    if eta > 0:
        lines.append(f"**ETA:** {int(eta)}s")

    return "\n".join(lines)


async def _safe_edit_status_message(message: Message, text: str) -> None:
    """Safely edits a Telegram status message.

    Args:
        message: Message object to edit.
        text: New markdown text.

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


def _get_ytdl_state(client: Client) -> dict[str, YtdlSession]:
    """Returns per-client ytdl state storage, evicting entries older than TTL.

    Args:
        client: Active bot client instance.

    Returns:
        Mapping from short session IDs to ytdl sessions.
    """
    state = getattr(client, YTDL_STATE_ATTR, None)
    if not isinstance(state, dict):
        state = {}
        setattr(client, YTDL_STATE_ATTR, state)
    typed: dict[str, YtdlSession] = cast(dict[str, YtdlSession], state)
    cutoff = time.time() - SESSION_TTL_SECONDS
    stale = [k for k, v in typed.items() if v.get("timestamp", 0) < cutoff]
    for k in stale:
        del typed[k]
    return typed


def _get_ytsearch_state(client: Client) -> dict[str, YtSearchSession]:
    """Returns per-client ytsearch state storage, evicting entries older than TTL.

    Args:
        client: Active bot client instance.

    Returns:
        Mapping from short session IDs to search sessions.
    """
    state = getattr(client, YTSEARCH_STATE_ATTR, None)
    if not isinstance(state, dict):
        state = {}
        setattr(client, YTSEARCH_STATE_ATTR, state)
    typed: dict[str, YtSearchSession] = cast(dict[str, YtSearchSession], state)
    cutoff = time.time() - SESSION_TTL_SECONDS
    stale = [k for k, v in typed.items() if v.get("timestamp", 0) < cutoff]
    for k in stale:
        del typed[k]
    return typed


# ---------------------------------------------------------------------------
# Allowed yt-dlp format selector tokens (alphanumeric, +, /, -, .)
# This allow-list prevents arbitrary shell-like strings from reaching yt-dlp.
# ---------------------------------------------------------------------------
_FORMAT_ID_RE = re.compile(r"^[a-zA-Z0-9_.+/\-]{1,64}$")

# Allowed URL schemes for user-supplied URLs.
_ALLOWED_SCHEMES = {"https", "http"}

# Private / loopback address networks that must never be contacted (SSRF guard).
_PRIVATE_NETS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
]


def _validate_url(url: str) -> bool:
    """Returns True only for safe, public HTTP/HTTPS URLs.

    Args:
        url: URL string to validate.

    Returns:
        True if the URL scheme is http/https and the host is not a private or
        loopback address.
    """
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in _ALLOWED_SCHEMES:
        return False
    hostname = parsed.hostname
    if not hostname:
        return False
    # Reject bare IP literals that point to private/loopback ranges.
    try:
        addr = ipaddress.ip_address(hostname)
        return not any(addr in net for net in _PRIVATE_NETS)
    except ValueError:
        # Hostname is a domain name — accepted (DNS resolution happens later).
        return True


def _validate_format_id(format_id: str) -> bool:
    """Returns True only when format_id consists of allowed yt-dlp selector chars.

    Args:
        format_id: Format selector string from callback data.

    Returns:
        True if the format selector matches the safe allow-list pattern.
    """
    return bool(_FORMAT_ID_RE.match(format_id))


def _normalize_vcodec(codec: str) -> str:
    """Maps a raw yt-dlp vcodec string to a short human-readable display name.

    Matching is prefix-based and case-insensitive. Unknown codecs are returned
    unchanged so the user still sees something meaningful.

    Args:
        codec: Raw vcodec string from yt-dlp format metadata.

    Returns:
        Short display name (e.g. "H.264", "VP9") or the original string.
    """
    lower = codec.lower()
    if lower.startswith(("avc1", "avc", "h264")):
        return "H.264"
    if lower.startswith(("hvc1", "hvc", "hevc", "hev", "h265")):
        return "H.265"
    if lower.startswith(("vp09", "vp9")):
        return "VP9"
    if lower.startswith(("vp08", "vp8")):
        return "VP8"
    if lower.startswith(("av01", "av1")):
        return "AV1"
    if lower.startswith("mp4v"):
        return "MPEG-4"
    return codec


def _normalize_acodec(codec: str) -> str:
    """Maps a raw yt-dlp acodec string to a short human-readable display name.

    Matching is prefix-based and case-insensitive. Unknown codecs are returned
    unchanged.

    Args:
        codec: Raw acodec string from yt-dlp format metadata.

    Returns:
        Short display name (e.g. "AAC", "opus") or the original string.
    """
    lower = codec.lower()
    if lower.startswith(("mp4a", "aac")):
        return "AAC"
    if lower.startswith("opus"):
        return "opus"
    if lower.startswith("vorbis"):
        return "vorbis"
    if lower.startswith("mp3"):
        return "MP3"
    if lower.startswith(("ac-3", "ac3")):
        return "AC-3"
    if lower.startswith(("ec-3", "ec3")):
        return "E-AC-3"
    if lower.startswith("flac"):
        return "FLAC"
    return codec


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

    ytdl_state = _get_ytdl_state(client)
    ytsearch_state = _get_ytsearch_state(client)
    input_text = " ".join(message.command[1:])

    parsed = urllib.parse.urlparse(input_text)
    is_url = bool(parsed.scheme and parsed.netloc)

    if is_url:
        if not _validate_url(input_text):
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
    ytdl_state = _get_ytdl_state(client)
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
                norm = _normalize_vcodec(raw_vcodec)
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
                    norm_vc = _normalize_vcodec(str(raw_vc)) if raw_vc else ""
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
                norm_ac = _normalize_acodec(raw_acodec)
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
                    norm_ac = _normalize_acodec(str(raw_ac)) if raw_ac else ""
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
    ytdl_state = _get_ytdl_state(client)
    short_id = query.matches[0].group(1)
    format_id = query.matches[0].group(2)

    if not _validate_format_id(format_id):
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
        await _safe_edit_status_message(query.message, "❌ Session data is invalid.")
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

    await _safe_edit_status_message(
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
        await _safe_edit_status_message(
            query.message,
            _build_download_status_text(format_id, status_state),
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
                await _safe_edit_status_message(
                    query.message,
                    _build_download_status_text(format_id, status_state),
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
        await _safe_edit_status_message(
            query.message,
            "⚙️ **Processing media...**\n"
            f"**Format:** `{format_id}`",
        )
        logger.info("[%s] phase=processing", short_id)

        file_path = dl_info["file_path"]
        resolved_file_path = file_path
        if not resolved_file_path:
            raise OSError("Download completed without a valid file path")

        await _safe_edit_status_message(query.message, "📤 **Uploading...**")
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

        await _safe_edit_status_message(query.message, "✅ **Completed**")
        logger.info("[%s] phase=completed", short_id)
        await asyncio.sleep(2.0)
        await query.message.delete()

    except (DownloadError, OSError, RuntimeError, ValueError) as err:
        logger.error(f"ytdl error: {err}", exc_info=True)
        await _safe_edit_status_message(query.message, f"❌ **An error occurred:**\n{err}")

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
    ytdl_state = _get_ytdl_state(client)
    ytsearch_state = _get_ytsearch_state(client)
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

    if not video_url or not _validate_url(video_url):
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
    duration_text = _format_duration(cast(int | float | None, selected_video.get("duration")))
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
    ytdl_state = _get_ytdl_state(client)
    short_id = query.matches[0].group(1)

    if short_id in ytdl_state:
        caller_id = query.from_user.id if query.from_user else 0
        if ytdl_state[short_id].get("user_id") != caller_id:
            await query.answer("This session belongs to another user.", show_alert=True)
            return
        del ytdl_state[short_id]

    await query.answer("Cancelled")
    await query.message.delete()

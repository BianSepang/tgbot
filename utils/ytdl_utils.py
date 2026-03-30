"""yt-dlp utility functions: download workers, validation, and media formatting."""

import asyncio
import ipaddress
import json
import logging
import os
import re
import shutil
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Callable, TypedDict, cast

import aiofiles.os
import yt_dlp

from core.config import YTDL_COOKIES_FILE

logger = logging.getLogger(__name__)

_DOWNLOADS_DIR = Path("downloads").resolve()


def _cookies_opts() -> dict[str, str]:
    """Returns a yt-dlp options fragment with cookiefile when configured.

    Returns:
        Dict containing ``{"cookiefile": <path>}`` when a cookies file is
        available, or an empty dict otherwise.
    """
    if YTDL_COOKIES_FILE is not None:
        return {"cookiefile": YTDL_COOKIES_FILE}
    return {}

# Common file-extension lists used when the predicted file path doesn't exist.
_AUDIO_EXTENSIONS: list[str] = [".m4a", ".ogg", ".opus", ".webm", ".mp4"]
_VIDEO_EXTENSIONS: list[str] = [
    ".mp4",
    ".mkv",
    ".webm",
    ".mov",
    ".avi",
    ".flv",
    ".3gp",
    ".m4v",
    ".ts",
]

# Thumbnail post-processing limits required by Telegram.
_THUMBNAIL_EXTENSIONS: list[str] = [".jpg", ".jpeg", ".webp", ".png"]
_THUMB_MAX_DIM: int = 320
_THUMB_MAX_BYTES: int = 200 * 1024


async def _find_file_by_extensions(
    base_path: str,
    extensions: list[str],
) -> str | None:
    """Searches for an existing file by trying each extension against a base path.

    Args:
        base_path: File path without an extension (stem only).
        extensions: Ordered list of extensions to try (e.g. ``[".mp4", ".webm"]``).

    Returns:
        The first matching path that exists on disk, or ``None`` if no match.
    """
    for ext in extensions:
        candidate = base_path + ext
        if await aiofiles.os.path.exists(candidate):
            return candidate
    return None


async def _ffprobe_metadata(file_path: str) -> dict[str, int | None]:
    """Extracts duration, width, and height from a media file via ffprobe.

    Uses ``shutil.which`` to detect ffprobe at runtime; returns all ``None``
    values gracefully when ffprobe is unavailable or the probe fails.

    Args:
        file_path: Absolute path to the media file to probe.

    Returns:
        Dict with ``"duration"``, ``"width"``, and ``"height"`` keys; each
        value is an ``int`` when successfully extracted, or ``None`` otherwise.
    """
    result: dict[str, int | None] = {
        "duration": None,
        "width": None,
        "height": None,
    }
    ffprobe_bin = await asyncio.to_thread(shutil.which, "ffprobe")
    if not ffprobe_bin:
        return result
    try:
        proc = await asyncio.create_subprocess_exec(
            ffprobe_bin,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            file_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return result
        if proc.returncode != 0:
            return result
        data: object = json.loads(stdout.decode())
        if not isinstance(data, dict):
            return result
        fmt = data.get("format")
        if isinstance(fmt, dict):
            dur_str = fmt.get("duration")
            if isinstance(dur_str, str):
                try:
                    result["duration"] = int(float(dur_str))
                except ValueError:
                    pass
        streams = data.get("streams")
        if isinstance(streams, list):
            for stream in streams:
                if not isinstance(stream, dict):
                    continue
                if stream.get("codec_type") != "video":
                    continue
                w = stream.get("width")
                h = stream.get("height")
                if isinstance(w, int):
                    result["width"] = w
                if isinstance(h, int):
                    result["height"] = h
                # Some containers store duration per-stream only.
                if result["duration"] is None:
                    dur_str = stream.get("duration")
                    if isinstance(dur_str, str):
                        try:
                            result["duration"] = int(float(dur_str))
                        except ValueError:
                            pass
                break
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return result


async def _process_thumbnail(media_path: str) -> str | None:
    """Locates the yt-dlp thumbnail alongside a media file and returns a path
    suitable for Telegram's ``thumb=`` parameter.

    When Pillow is available the thumbnail is converted to a JPEG with the
    longest side ≤ 320 px and size ≤ 200 KB, the original source file is
    deleted, and the processed path is returned.

    When Pillow is **not** available, or when conversion fails, the raw
    source thumbnail (as written by yt-dlp) is returned directly so that
    Telegram still receives a thumbnail.  In either fallback case the caller
    (via the ``finally`` cleanup block) will delete whichever file path is
    returned.

    The original source thumbnail is always cleaned up inside this function
    when Pillow processing succeeds, preventing orphaned files.

    The returned path is validated to remain inside ``_DOWNLOADS_DIR``.

    Args:
        media_path: Absolute path to the downloaded media file; used to derive
            the thumbnail filename stem.

    Returns:
        Absolute path to a thumbnail file for upload, or ``None`` when no
        thumbnail was written by yt-dlp or the path fails validation.
    """
    base = os.path.splitext(media_path)[0]
    thumb_src: str | None = await _find_file_by_extensions(
        base,
        _THUMBNAIL_EXTENSIONS,
    )
    if thumb_src is None:
        return None

    async def _validated(path: str) -> str | None:
        """Returns ``path`` only if it resolves inside ``_DOWNLOADS_DIR``."""
        resolved = Path(path).resolve()
        if not str(resolved).startswith(str(_DOWNLOADS_DIR)):
            try:
                await aiofiles.os.remove(path)
            except OSError:
                pass
            return None
        return str(resolved)

    # --- Pillow path ---
    try:
        from PIL import Image  # type: ignore[import-untyped]
    except ImportError:
        # Pillow not installed — send the raw source file as-is.
        return await _validated(thumb_src)

    thumb_dst = base + "_thumb.jpg"

    def _pillow_convert() -> bool:
        """Runs Pillow thumbnail conversion synchronously.

        Returns:
            True on success, False on failure.
        """
        try:
            with Image.open(thumb_src) as img:
                rgb_img = img.convert("RGB")
                w, h = rgb_img.size
                if w > _THUMB_MAX_DIM or h > _THUMB_MAX_DIM:
                    scale = _THUMB_MAX_DIM / max(w, h)
                    new_size = (int(w * scale), int(h * scale))
                    rgb_img = rgb_img.resize(new_size, Image.LANCZOS)  # type: ignore[attr-defined]
                quality = 85
                while quality >= 20:
                    rgb_img.save(
                        thumb_dst,
                        "JPEG",
                        quality=quality,
                        optimize=True,
                    )
                    if os.path.getsize(thumb_dst) <= _THUMB_MAX_BYTES:
                        break
                    quality -= 10
        except (OSError, ValueError, RuntimeError):
            return False
        return True

    success = await asyncio.to_thread(_pillow_convert)
    if not success:
        # Conversion failed — fall back to the raw source file.
        return await _validated(thumb_src)

    # Conversion succeeded: remove the original source thumbnail now so that
    # only the processed _thumb.jpg needs cleanup by the caller.
    if thumb_src != thumb_dst:
        try:
            await aiofiles.os.remove(thumb_src)
        except OSError:
            pass

    return await _validated(thumb_dst)


class _DownloadResultOptional(TypedDict, total=False):
    """Optional metadata fields for DownloadResult."""

    duration: int | None
    width: int | None
    height: int | None
    performer: str | None
    track_title: str | None
    thumbnail_path: str | None


class DownloadResult(_DownloadResultOptional):
    """Represents downloaded media metadata used by upload handlers."""

    file_path: str
    title: str
    ext: str


class YdlAudioPostprocessor(TypedDict):
    """Shape of the FFmpeg audio postprocessor options."""

    key: str
    preferredcodec: str
    preferredquality: str


class YdlVideoRemuxer(TypedDict):
    """Shape of the FFmpeg video remuxer postprocessor options."""

    key: str
    preferedformat: str


class YdlOptions(TypedDict, total=False):
    """Subset of yt-dlp options used by this bot."""

    quiet: bool
    no_warnings: bool
    format: str
    outtmpl: str
    restrictfilenames: bool
    writethumbnail: bool
    postprocessors: list[YdlAudioPostprocessor | YdlVideoRemuxer]
    extract_flat: str
    merge_output_format: str
    progress_hooks: list[Callable[[dict[str, object]], None]]
    external_downloader: str
    cookiefile: str


class DownloadProgress(TypedDict, total=False):
    """Represents a progress event emitted by yt-dlp."""

    status: str
    downloaded_bytes: float
    total_bytes: float
    total_bytes_estimate: float
    speed: float
    eta: float
    filename: str


async def fetch_formats(url: str) -> Mapping[str, object]:
    """Extracts available stream formats for a given media URL.

    Args:
        url: URL for media to inspect.

    Returns:
        Mapping with metadata and available formats.

    Raises:
        ValueError: If yt-dlp returns unexpected non-dict metadata.
    """
    options: YdlOptions = {
        "quiet": True,
        "no_warnings": True,
        **_cookies_opts(),  # pyright: ignore[reportArgumentType]
    }

    def _extract() -> Mapping[str, object]:
        with yt_dlp.YoutubeDL(options) as ydl:  # pyright: ignore[reportArgumentType]
            info = ydl.extract_info(url, download=False)
        if isinstance(info, dict):
            return info
        raise ValueError("yt-dlp returned an unexpected metadata type")

    return await asyncio.to_thread(_extract)


async def download_video(
    url: str,
    format_id: str,
    is_audio: bool,
    progress_hook: Callable[[DownloadProgress], None] | None = None,
    convert_to_mp3: bool = False,
    convert_to_mp4: bool = False,
) -> DownloadResult:
    """Downloads selected media and returns upload metadata.

    Args:
        url: Source media URL.
        format_id: yt-dlp format selector.
        is_audio: True for audio conversion workflow.
        progress_hook: Optional callback receiving yt-dlp progress payloads.
        convert_to_mp3: When True and is_audio is also True, transcodes the
            downloaded audio to MP3 via FFmpeg. When False the native
            container is preserved. Ignored when is_audio is False.
        convert_to_mp4: When True and is_audio is False, sets
            merge_output_format to ``"mp4"`` and adds the FFmpegVideoRemuxer
            postprocessor to guarantee an MP4 output container. Ignored
            when is_audio is True.

    Returns:
        DownloadResult containing file path and title.
    """
    options: YdlOptions = {
        "format": format_id,
        # Use media ID (not title) to prevent path-traversal via crafted titles.
        "outtmpl": "downloads/%(id)s.%(ext)s",
        "restrictfilenames": True,
        "quiet": True,
        "no_warnings": True,
        "writethumbnail": True,
        **_cookies_opts(),  # pyright: ignore[reportArgumentType]
    }

    # Use aria2c as external downloader when available for faster downloads.
    if await asyncio.to_thread(shutil.which, "aria2c"):
        options["external_downloader"] = "aria2c"

    if is_audio:
        options["format"] = format_id if format_id else "bestaudio/best"
        if convert_to_mp3:
            options["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                },
            ]
    elif convert_to_mp4:
        # Prefer AAC/M4A audio so the merged streams are MP4-compatible.
        # Opus audio cannot be cleanly muxed into MP4 containers, which causes
        # yt-dlp to silently fall back to webm/mkv even when
        # merge_output_format is set.
        if "+" in format_id:
            video_part = format_id.split("+")[0]
            options["format"] = (
                f"{video_part}+bestaudio[ext=m4a]"
                f"/{video_part}+bestaudio[acodec^=mp4a]"
                f"/{format_id}"
            )
        options["merge_output_format"] = "mp4"
        options["postprocessors"] = [
            {
                "key": "FFmpegVideoRemuxer",
                "preferedformat": "mp4",
            },
        ]

    if progress_hook is not None:

        def _progress_hook(payload: dict[str, object]) -> None:
            progress_hook(cast(DownloadProgress, payload))

        options["progress_hooks"] = [_progress_hook]

    def _run_ytdlp() -> tuple[dict[str, object], str]:
        """Runs yt-dlp extract_info synchronously in a thread.

        Returns:
            Tuple of (info dict, predicted file path).
        """
        with yt_dlp.YoutubeDL(options) as ydl:  # pyright: ignore[reportArgumentType]
            info = ydl.extract_info(url, download=True)
            file_path = ydl.prepare_filename(info)
            return (dict(info), file_path)

    info, file_path = await asyncio.to_thread(_run_ytdlp)

    # Prefer the filepath reported by yt-dlp's requested_downloads over
    # the template prediction.  Postprocessors (remuxer, audio extractor)
    # may write a file with a different extension than prepare_filename
    # returns (which reflects the *original* format, not the final output).
    _requested = info.get("requested_downloads")
    if isinstance(_requested, list) and _requested:
        _first = _requested[-1]
        if isinstance(_first, dict):
            _actual = _first.get("filepath")
            if isinstance(_actual, str) and await aiofiles.os.path.exists(
                _actual,
            ):
                file_path = _actual

    if is_audio:
        if convert_to_mp3:
            # After FFmpegExtractAudio the extension is always .mp3
            # regardless of the original container — resolve explicitly.
            base_path = os.path.splitext(file_path)[0]
            mp3_path = base_path + ".mp3"
            if await aiofiles.os.path.exists(mp3_path):
                file_path = mp3_path
            else:
                file_path = (
                    await _find_file_by_extensions(
                        base_path,
                        _AUDIO_EXTENSIONS,
                    )
                    or file_path
                )
        elif not await aiofiles.os.path.exists(file_path):
            # Native container — locate the file yt-dlp actually wrote.
            logger.warning(
                "Expected audio file not found: %s; scanning for alternatives",
                file_path,
            )
            base_path = os.path.splitext(file_path)[0]
            file_path = (
                await _find_file_by_extensions(
                    base_path,
                    _AUDIO_EXTENSIONS,
                )
                or file_path
            )
    elif not await aiofiles.os.path.exists(file_path):
        logger.warning(
            "Expected video file not found: %s; scanning for alternatives",
            file_path,
        )
        base_path = os.path.splitext(file_path)[0]
        file_path = (
            await _find_file_by_extensions(base_path, _VIDEO_EXTENSIONS) or file_path
        )

    # Guard against path-traversal: ensure the resolved path stays inside
    # the downloads directory.
    resolved = Path(file_path).resolve()
    if not str(resolved).startswith(str(_DOWNLOADS_DIR)):
        raise OSError(
            f"Resolved file path escapes downloads directory: {resolved}",
        )

    title = str(info.get("title", "Unknown Media"))
    ext = os.path.splitext(str(resolved))[1].lstrip(".")

    # Extract duration / width / height from yt-dlp info.
    raw_duration = info.get("duration")
    duration: int | None = (
        int(raw_duration) if isinstance(raw_duration, (int, float)) else None
    )
    raw_width = info.get("width")
    width: int | None = raw_width if isinstance(raw_width, int) else None
    raw_height = info.get("height")
    height: int | None = raw_height if isinstance(raw_height, int) else None

    # Fill any remaining gaps with ffprobe.
    if duration is None or width is None or height is None:
        probe = await _ffprobe_metadata(str(resolved))
        if duration is None:
            duration = probe["duration"]
        if width is None:
            width = probe["width"]
        if height is None:
            height = probe["height"]

    # performer: artist → uploader → channel
    raw_artist = info.get("artist")
    raw_uploader = info.get("uploader")
    raw_channel = info.get("channel")
    performer: str | None = (
        str(raw_artist)
        if isinstance(raw_artist, str)
        else str(raw_uploader)
        if isinstance(raw_uploader, str)
        else str(raw_channel)
        if isinstance(raw_channel, str)
        else None
    )

    # track_title: track → title
    raw_track = info.get("track")
    track_title: str | None = str(raw_track) if isinstance(raw_track, str) else title

    # Locate + convert the yt-dlp-written thumbnail.
    thumbnail_path = await _process_thumbnail(str(resolved))

    result: DownloadResult = {
        "file_path": str(resolved),
        "title": title,
        "ext": ext,
        "duration": duration,
        "width": width,
        "height": height,
        "performer": performer,
        "track_title": track_title,
        "thumbnail_path": thumbnail_path,
    }
    return result


async def fetch_search_results(query: str) -> Mapping[str, object]:
    """Searches YouTube and returns result metadata.

    Args:
        query: Free-text YouTube search query.

    Returns:
        Mapping with extracted search entries.

    Raises:
        ValueError: If yt-dlp returns unexpected non-dict metadata.
    """
    options: YdlOptions = {
        "extract_flat": "in_playlist",
        "quiet": True,
        "no_warnings": True,
        **_cookies_opts(),  # pyright: ignore[reportArgumentType]
    }

    def _search() -> dict[str, object]:
        with yt_dlp.YoutubeDL(options) as ydl:  # pyright: ignore[reportArgumentType]
            info = ydl.extract_info(f"ytsearch10:{query}", download=False)
        if isinstance(info, dict):
            return dict(info)
        raise ValueError("yt-dlp returned an unexpected search payload type")

    return await asyncio.to_thread(_search)


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------

# Allowed yt-dlp format selector tokens (alphanumeric, +, /, -, .)
# This allow-list prevents arbitrary shell-like strings from reaching yt-dlp.
FORMAT_ID_RE: re.Pattern[str] = re.compile(r"^[a-zA-Z0-9_.+/\-]{1,64}$")

# Allowed URL schemes for user-supplied URLs.
ALLOWED_SCHEMES: frozenset[str] = frozenset({"https", "http"})

# Private / loopback address networks that must never be contacted (SSRF guard).
_PRIVATE_NETS: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
]


def validate_url(url: str) -> bool:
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
    if parsed.scheme not in ALLOWED_SCHEMES:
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


def validate_format_id(format_id: str) -> bool:
    """Returns True only when format_id consists of allowed yt-dlp selector chars.

    Args:
        format_id: Format selector string from callback data.

    Returns:
        True if the format selector matches the safe allow-list pattern.
    """
    return bool(FORMAT_ID_RE.match(format_id))


# ---------------------------------------------------------------------------
# Codec normalisation
# ---------------------------------------------------------------------------


def normalize_vcodec(codec: str) -> str:
    """Maps a raw yt-dlp vcodec string to a short human-readable display name.

    Matching is prefix-based and case-insensitive. Unknown codecs are returned
    unchanged so the user still sees something meaningful.

    Args:
        codec: Raw vcodec string from yt-dlp format metadata.

    Returns:
        Short display name (e.g. ``"H.264"``, ``"VP9"``) or the original string.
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


def normalize_acodec(codec: str) -> str:
    """Maps a raw yt-dlp acodec string to a short human-readable display name.

    Matching is prefix-based and case-insensitive. Unknown codecs are returned
    unchanged.

    Args:
        codec: Raw acodec string from yt-dlp format metadata.

    Returns:
        Short display name (e.g. ``"AAC"``, ``"opus"``) or the original string.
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

"""yt-dlp utility functions: download workers, validation, and media formatting."""

import ipaddress
import re
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Callable, TypedDict, cast
import os

import yt_dlp

_DOWNLOADS_DIR = Path("downloads").resolve()


class DownloadResult(TypedDict):
    """Represents downloaded media metadata used by upload handlers."""

    file_path: str
    title: str


class YdlAudioPostprocessor(TypedDict):
    """Shape of the FFmpeg audio postprocessor options."""

    key: str
    preferredcodec: str
    preferredquality: str


class YdlOptions(TypedDict, total=False):
    """Subset of yt-dlp options used by this bot."""

    quiet: bool
    no_warnings: bool
    format: str
    outtmpl: str
    restrictfilenames: bool
    postprocessors: list[YdlAudioPostprocessor]
    extract_flat: str
    progress_hooks: list[Callable[[dict[str, object]], None]]


class DownloadProgress(TypedDict, total=False):
    """Represents a progress event emitted by yt-dlp."""

    status: str
    downloaded_bytes: float
    total_bytes: float
    total_bytes_estimate: float
    speed: float
    eta: float
    filename: str


def fetch_formats(url: str) -> Mapping[str, object]:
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
    }
    with yt_dlp.YoutubeDL(options) as ydl:  # pyright: ignore[reportArgumentType]
        info = ydl.extract_info(url, download=False)
    if isinstance(info, dict):
        return info
    raise ValueError("yt-dlp returned an unexpected metadata type")


def download_video(
    url: str,
    format_id: str,
    is_audio: bool,
    progress_hook: Callable[[DownloadProgress], None] | None = None,
) -> DownloadResult:
    """Downloads selected media and returns upload metadata.

    Args:
        url: Source media URL.
        format_id: yt-dlp format selector.
        is_audio: True for audio conversion workflow.
        progress_hook: Optional callback receiving yt-dlp progress payloads.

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
    }

    if is_audio:
        options["format"] = format_id if format_id else "bestaudio/best"
        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            },
        ]

    if progress_hook is not None:
        def _progress_hook(payload: dict[str, object]) -> None:
            progress_hook(cast(DownloadProgress, payload))

        options["progress_hooks"] = [_progress_hook]

    with yt_dlp.YoutubeDL(options) as ydl:  # pyright: ignore[reportArgumentType]
        info = ydl.extract_info(url, download=True)
        file_path = ydl.prepare_filename(info)

        if is_audio:
            # After FFmpegExtractAudio the extension is always .mp3 regardless
            # of the original container — resolve it explicitly.
            base_path = os.path.splitext(file_path)[0]
            mp3_path = base_path + ".mp3"
            if os.path.exists(mp3_path):
                file_path = mp3_path
            else:
                # Fallback: search for any audio file written by yt-dlp.
                for ext in [".m4a", ".ogg", ".opus", ".webm"]:
                    candidate = base_path + ext
                    if os.path.exists(candidate):
                        file_path = candidate
                        break
        elif not os.path.exists(file_path):
            base_path = os.path.splitext(file_path)[0]
            for ext in [".mkv", ".mp4", ".webm"]:
                if os.path.exists(base_path + ext):
                    file_path = base_path + ext
                    break

        # Guard against path-traversal: ensure the resolved path stays inside
        # the downloads directory.
        resolved = Path(file_path).resolve()
        if not str(resolved).startswith(str(_DOWNLOADS_DIR)):
            raise OSError(
                f"Resolved file path escapes downloads directory: {resolved}"
            )

        return {
            "file_path": str(resolved),
            "title": str(info.get("title", "Unknown Media")),
        }


def fetch_search_results(query: str) -> Mapping[str, object]:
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
    }
    with yt_dlp.YoutubeDL(options) as ydl:  # pyright: ignore[reportArgumentType]
        info = ydl.extract_info(f"ytsearch10:{query}", download=False)
    if isinstance(info, dict):
        return info
    raise ValueError("yt-dlp returned an unexpected search payload type")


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


# ---------------------------------------------------------------------------
# Media duration formatting
# ---------------------------------------------------------------------------


def format_duration(duration_seconds: int | float | None) -> str:
    """Formats a duration value into a human-readable HH:MM:SS or MM:SS string.

    Args:
        duration_seconds: Duration in seconds, or ``None`` / negative values for
            unknown durations.

    Returns:
        Formatted duration string, e.g. ``"03:47"`` or ``"1:02:30"``.
        Returns ``"Unknown"`` when the input is missing or invalid.
    """
    if not isinstance(duration_seconds, (int, float)) or duration_seconds < 0:
        return "Unknown"
    total = int(duration_seconds)
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"

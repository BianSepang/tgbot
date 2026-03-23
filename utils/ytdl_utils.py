"""Blocking yt-dlp utility functions executed via asyncio executors."""

from collections.abc import Mapping
import os
from pathlib import Path
from typing import Callable, TypedDict, cast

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

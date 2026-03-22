"""Blocking yt-dlp utility functions executed via asyncio executors."""

from collections.abc import Mapping
import os
from typing import Callable, TypedDict, cast

import yt_dlp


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
        "outtmpl": "downloads/%(title)s.%(ext)s",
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
            base_path = os.path.splitext(file_path)[0]
            if os.path.exists(base_path + ".mp3"):
                file_path = base_path + ".mp3"
        elif not os.path.exists(file_path):
            base_path = os.path.splitext(file_path)[0]
            for ext in [".mkv", ".mp4", ".webm"]:
                if os.path.exists(base_path + ext):
                    file_path = base_path + ext
                    break

        return {
            "file_path": file_path,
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

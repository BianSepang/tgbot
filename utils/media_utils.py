"""Generic media metadata and thumbnail helpers.

These helpers are used by both upload flows and yt-dlp post-processing, so
they live outside the yt-dlp utility module.
"""

import asyncio
import json
import logging
import os
import shutil
from typing import TypedDict

from core.config import DOWNLOAD_DIR_PATH
from utils.fileio import file_exists, remove_file
from utils.path_utils import find_file_by_extensions, resolve_path_within

logger = logging.getLogger(__name__)

_DOWNLOADS_DIR = DOWNLOAD_DIR_PATH

_THUMBNAIL_EXTENSIONS: list[str] = [".jpg", ".jpeg", ".webp", ".png"]
_THUMB_MAX_DIM: int = 320
_THUMB_MAX_BYTES: int = 200 * 1024

FFMPEG_AVAILABLE: bool = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
"""Whether both ``ffmpeg`` and ``ffprobe`` are resolvable on ``PATH``.

Guards features that depend on transcoding, remuxing, or HLS downloads.
Missing binaries should only disable the related feature, not crash the bot.
"""


class MediaMetadata(TypedDict):
    """Metadata returned by :func:`ffprobe_metadata`."""

    duration: int | None
    width: int | None
    height: int | None
    title: str | None
    performer: str | None


async def ffprobe_metadata(file_path: str) -> MediaMetadata:
    """Extracts duration, dimensions, and audio tags from a media file via ffprobe.

    Args:
        file_path: Absolute path to the media file to probe.

    Returns:
        Media metadata with duration, dimensions, title, and performer.
    """
    result: MediaMetadata = {
        "duration": None,
        "width": None,
        "height": None,
        "title": None,
        "performer": None,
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
        except TimeoutError:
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
            tags = fmt.get("tags")
            if isinstance(tags, dict):
                raw_title = tags.get("title") or tags.get("TITLE")
                if isinstance(raw_title, str) and raw_title.strip():
                    result["title"] = raw_title.strip()
                raw_artist = (
                    tags.get("artist")
                    or tags.get("ARTIST")
                    or tags.get("album_artist")
                    or tags.get("ALBUM_ARTIST")
                )
                if isinstance(raw_artist, str) and raw_artist.strip():
                    result["performer"] = raw_artist.strip()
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


async def process_thumbnail(media_path: str) -> str | None:
    """Locates and prepares a thumbnail suitable for Telegram uploads.

    Args:
        media_path: Absolute path to the downloaded media file.

    Returns:
        Absolute path to a prepared thumbnail file, or ``None``.
    """
    base = os.path.splitext(media_path)[0]
    thumb_src = await find_file_by_extensions(base, _THUMBNAIL_EXTENSIONS)
    if thumb_src is None:
        return None

    async def _validated(path: str) -> str | None:
        resolved = resolve_path_within(_DOWNLOADS_DIR, path)
        if resolved is None:
            try:
                await remove_file(path)
            except OSError:
                pass
            return None
        return str(resolved)

    try:
        from PIL import Image  # type: ignore[import-untyped]
    except ImportError:
        return await _validated(thumb_src)

    thumb_dst = base + "_thumb.jpg"

    def _pillow_convert() -> bool:
        try:
            with Image.open(thumb_src) as img:
                rgb_img = img.convert("RGB")
                width, height = rgb_img.size
                if width > _THUMB_MAX_DIM or height > _THUMB_MAX_DIM:
                    scale = _THUMB_MAX_DIM / max(width, height)
                    new_size = (int(width * scale), int(height * scale))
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
        return await _validated(thumb_src)

    if thumb_src != thumb_dst:
        try:
            await remove_file(thumb_src)
        except OSError:
            pass

    return await _validated(thumb_dst)


async def extract_video_thumbnail(media_path: str) -> str | None:
    """Extracts a thumbnail from a video file using ffmpeg.

    Args:
        media_path: Absolute path to the video file.

    Returns:
        Absolute path to the generated JPEG thumbnail, or ``None``.
    """
    ffmpeg_bin = await asyncio.to_thread(shutil.which, "ffmpeg")
    if not ffmpeg_bin:
        return None

    base = os.path.splitext(media_path)[0]
    thumb_dst = base + "_thumb.jpg"
    resolved_dst = resolve_path_within(_DOWNLOADS_DIR, thumb_dst)
    if resolved_dst is None:
        return None

    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-y",
            "-ss",
            "1",
            "-i",
            media_path,
            "-vf",
            "scale='min(320,iw)':'min(320,ih)':force_original_aspect_ratio=decrease",
            "-vframes",
            "1",
            str(resolved_dst),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.communicate(), timeout=30)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return None
        if proc.returncode != 0:
            return None
    except OSError:
        return None

    if not await file_exists(str(resolved_dst)):
        return None
    return str(resolved_dst)

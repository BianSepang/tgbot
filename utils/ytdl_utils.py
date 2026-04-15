"""yt-dlp utility functions: download workers, validation, and media formatting."""

import asyncio
import ipaddress
import json
import logging
import os
import re
import shutil
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TypedDict, cast

import yt_dlp

from core.config import DOWNLOAD_DIR_PATH, YTDL_COOKIES_FILE
from utils.fileio import file_exists, remove_file

logger = logging.getLogger(__name__)

_DOWNLOADS_DIR = DOWNLOAD_DIR_PATH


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
        if await file_exists(candidate):
            return candidate
    return None


class MediaMetadata(TypedDict):
    """Metadata returned by :func:`ffprobe_metadata`.

    Attributes:
        duration: Duration in seconds, or ``None`` when unavailable.
        width: Video frame width in pixels, or ``None`` for audio-only files.
        height: Video frame height in pixels, or ``None`` for audio-only files.
        title: Title tag from the container metadata, or ``None``.
        performer: Artist / performer tag, or ``None``.
    """

    duration: int | None
    width: int | None
    height: int | None
    title: str | None
    performer: str | None


async def ffprobe_metadata(file_path: str) -> MediaMetadata:
    """Extracts duration, dimensions, and audio tags from a media file via ffprobe.

    Uses ``shutil.which`` to detect ffprobe at runtime; returns all ``None``
    values gracefully when ffprobe is unavailable or the probe fails.

    Args:
        file_path: Absolute path to the media file to probe.

    Returns:
        A :class:`MediaMetadata` dict with ``"duration"``, ``"width"``,
        ``"height"``, ``"title"``, and ``"performer"`` keys; each value is
        ``None`` when not available or on any probe failure.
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


async def process_thumbnail(media_path: str) -> str | None:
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
                await remove_file(path)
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
            await remove_file(thumb_src)
        except OSError:
            pass

    return await _validated(thumb_dst)


async def extract_video_thumbnail(media_path: str) -> str | None:
    """Extracts a thumbnail from a video file using ffmpeg.

    Seeks to the 1-second mark and captures one video frame, scaled to fit
    within 320 x 320 pixels while preserving the original aspect ratio.  The
    result is written as ``{stem}_thumb.jpg`` alongside the source file.

    Falls back gracefully (returns ``None``) when ffmpeg is unavailable, when
    the output path escapes ``_DOWNLOADS_DIR``, or when ffmpeg exits non-zero.
    The caller is responsible for deleting the returned thumbnail file after use.

    Args:
        media_path: Absolute path to the video file.

    Returns:
        Absolute path to the generated JPEG thumbnail, or ``None`` on failure.
    """
    ffmpeg_bin = await asyncio.to_thread(shutil.which, "ffmpeg")
    if not ffmpeg_bin:
        return None

    base = os.path.splitext(media_path)[0]
    thumb_dst = base + "_thumb.jpg"
    resolved_dst = Path(thumb_dst).resolve()
    if not str(resolved_dst).startswith(str(_DOWNLOADS_DIR)):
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


# Protocols that require yt-dlp's built-in segment downloader and cannot be
# handled by aria2c (which only fetches a single URL).
_ARIA2C_UNSUPPORTED_PROTOCOLS: frozenset[str] = frozenset(
    {"m3u8", "m3u8_native", "http_dash_segments", "ism", "f4m"},
)


class _AdaptiveStreamError(ValueError):
    """Raised when a stream uses an adaptive protocol aria2c cannot handle.

    Callers catching this error should fall back to yt-dlp's built-in
    downloader which handles HLS and DASH segment concatenation natively.
    """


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
    }
    options.update(cast(YdlOptions, _cookies_opts()))

    def _extract() -> Mapping[str, object]:
        with yt_dlp.YoutubeDL(options) as ydl:  # pyright: ignore[reportArgumentType]
            info = ydl.extract_info(url, download=False)
        if isinstance(info, dict):
            return info
        raise ValueError("yt-dlp returned an unexpected metadata type")

    return await asyncio.to_thread(_extract)


# ---------------------------------------------------------------------------
# aria2c RPC download path — types and helpers
# ---------------------------------------------------------------------------


class StreamTask(TypedDict):
    """Describes a single media stream to download via the aria2c RPC daemon."""

    url: str
    filename: str
    headers: dict[str, str]
    format_id: str
    ext: str
    is_video_stream: bool


class ExtractResult(TypedDict):
    """Result produced by :func:`extract_for_aria2`."""

    streams: list[StreamTask]
    info: dict[str, object]
    merge_required: bool
    final_ext: str
    video_id: str


async def extract_for_aria2(
    url: str,
    format_id: str,
    is_audio: bool,
    convert_to_mp3: bool = False,
    convert_to_mp4: bool = False,
) -> ExtractResult:
    """Resolves direct stream URLs for a media URL without downloading.

    Uses yt-dlp's ``extract_info(download=False)`` to resolve format URLs,
    returning one or two :class:`StreamTask` entries suitable for submission
    to the aria2c RPC daemon.  Applies the same format-selector logic as
    :func:`download_video` for consistency.

    Args:
        url: Source media URL.
        format_id: yt-dlp format selector string.
        is_audio: ``True`` when the workflow produces an audio file.
        convert_to_mp3: ``True`` to produce an MP3 after downloading the
            audio stream.  Ignored when ``is_audio`` is ``False``.
        convert_to_mp4: ``True`` to remux the final output to MP4.  Ignored
            when ``is_audio`` is ``True``.

    Returns:
        :class:`ExtractResult` describing the streams and media metadata.

    Raises:
        ValueError: When yt-dlp returns an unexpected metadata type or no
            download URL can be resolved from the info dict.
    """
    options: YdlOptions = {
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
    }
    options.update(cast(YdlOptions, _cookies_opts()))

    if is_audio:
        options["format"] = format_id if format_id else "bestaudio/best"
    elif convert_to_mp4 and "+" in format_id:
        video_part = format_id.split("+")[0]
        options["format"] = (
            f"{video_part}+bestaudio[ext=m4a]"
            f"/{video_part}+bestaudio[acodec^=mp4a]"
            f"/{video_part}+bestaudio"
            f"/{video_part}"
        )
    else:
        options["format"] = format_id

    def _extract() -> dict[str, object]:
        with yt_dlp.YoutubeDL(options) as ydl:  # pyright: ignore[reportArgumentType]
            info = ydl.extract_info(url, download=False)
        if isinstance(info, dict):
            return dict(info)
        raise ValueError("yt-dlp returned an unexpected metadata type")

    info = await asyncio.to_thread(_extract)
    video_id = str(info.get("id", "unknown"))

    requested_formats = info.get("requested_formats")
    streams: list[StreamTask] = []
    merge_required = False

    if isinstance(requested_formats, list) and len(requested_formats) > 1:
        merge_required = True
        for i, fmt in enumerate(requested_formats):
            if not isinstance(fmt, dict):
                continue
            fmt_url = fmt.get("url")
            if not isinstance(fmt_url, str) or not fmt_url:
                raise ValueError(f"No download URL in requested_formats[{i}]")
            proto = str(fmt.get("protocol", ""))
            if proto in _ARIA2C_UNSUPPORTED_PROTOCOLS:
                raise _AdaptiveStreamError(
                    f"Stream {i} uses adaptive protocol '{proto}' unsupported by aria2c"
                )
            fmt_ext = str(fmt.get("ext", "bin"))
            raw_vcodec = fmt.get("vcodec")
            is_video = isinstance(raw_vcodec, str) and raw_vcodec != "none"
            stream_type = "video" if is_video else "audio"
            fmt_id = str(fmt.get("format_id", f"stream{i}"))
            http_headers = fmt.get("http_headers")
            headers: dict[str, str] = (
                {str(k): str(v) for k, v in http_headers.items()}
                if isinstance(http_headers, dict)
                else {}
            )
            filename = f"{video_id}_{stream_type}.{fmt_ext}"
            streams.append(
                StreamTask(
                    url=fmt_url,
                    filename=filename,
                    headers=headers,
                    format_id=fmt_id,
                    ext=fmt_ext,
                    is_video_stream=is_video,
                )
            )
    else:
        single_fmt: dict[str, object]
        if isinstance(requested_formats, list) and len(requested_formats) == 1:
            rf = requested_formats[0]
            single_fmt = dict(rf) if isinstance(rf, dict) else info
        else:
            single_fmt = info

        fmt_url = single_fmt.get("url")
        if not isinstance(fmt_url, str) or not fmt_url:
            raise ValueError("No download URL resolved by yt-dlp")
        proto = str(single_fmt.get("protocol", ""))
        if proto in _ARIA2C_UNSUPPORTED_PROTOCOLS:
            raise _AdaptiveStreamError(
                f"Stream uses adaptive protocol '{proto}' unsupported by aria2c"
            )
        fmt_ext = str(single_fmt.get("ext", "bin"))
        http_headers = single_fmt.get("http_headers")
        single_headers: dict[str, str] = (
            {str(k): str(v) for k, v in http_headers.items()}
            if isinstance(http_headers, dict)
            else {}
        )
        fmt_id = str(single_fmt.get("format_id", format_id))
        raw_vcodec = single_fmt.get("vcodec")
        is_video = isinstance(raw_vcodec, str) and raw_vcodec != "none"
        filename = f"{video_id}.{fmt_ext}"
        streams.append(
            StreamTask(
                url=fmt_url,
                filename=filename,
                headers=single_headers,
                format_id=fmt_id,
                ext=fmt_ext,
                is_video_stream=is_video,
            )
        )

    if is_audio and convert_to_mp3:
        final_ext = "mp3"
    elif is_audio:
        final_ext = streams[0]["ext"] if streams else "m4a"
    elif convert_to_mp4:
        final_ext = "mp4"
    elif merge_required:
        has_mp4_video = any(s["ext"] == "mp4" for s in streams if s["is_video_stream"])
        final_ext = "mp4" if has_mp4_video else "mkv"
    else:
        final_ext = streams[0]["ext"] if streams else "bin"

    return ExtractResult(
        streams=streams,
        info=info,
        merge_required=merge_required,
        final_ext=final_ext,
        video_id=video_id,
    )


async def _run_ffmpeg(args: list[str]) -> bool:
    """Runs ffmpeg with the given arguments.

    Args:
        args: ffmpeg arguments (excluding the binary name).

    Returns:
        ``True`` when ffmpeg exits with code 0, ``False`` otherwise or when
        the binary is not found.
    """
    ffmpeg_bin = await asyncio.to_thread(shutil.which, "ffmpeg")
    if not ffmpeg_bin:
        logger.warning("ffmpeg not found; skipping postprocessing step")
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.communicate(), timeout=600)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return False
    except OSError:
        return False
    return proc.returncode == 0


async def _merge_streams(
    video_path: str,
    audio_path: str,
    output_path: str,
) -> bool:
    """Merges a video stream and an audio stream into a single container.

    Args:
        video_path: Absolute path to the downloaded video stream file.
        audio_path: Absolute path to the downloaded audio stream file.
        output_path: Destination path for the merged output file.

    Returns:
        ``True`` on success, ``False`` on failure.
    """
    return await _run_ffmpeg(
        [
            "-y",
            "-i",
            video_path,
            "-i",
            audio_path,
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            output_path,
        ]
    )


async def _transcode_to_mp3(input_path: str, output_path: str) -> bool:
    """Transcodes the audio content of a media file to MP3 via ffmpeg.

    Args:
        input_path: Path to the source media file.
        output_path: Destination path for the generated MP3 file.

    Returns:
        ``True`` on success, ``False`` on failure.
    """
    return await _run_ffmpeg(
        [
            "-y",
            "-i",
            input_path,
            "-acodec",
            "libmp3lame",
            "-ar",
            "44100",
            "-ab",
            "192k",
            output_path,
        ]
    )


async def _remux_to_mp4(input_path: str, output_path: str) -> bool:
    """Remuxes a media file to an MP4 container via ffmpeg without re-encoding.

    Args:
        input_path: Path to the source media file.
        output_path: Destination path for the MP4 output file.

    Returns:
        ``True`` on success, ``False`` on failure.
    """
    return await _run_ffmpeg(
        [
            "-y",
            "-i",
            input_path,
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            output_path,
        ]
    )


async def _download_thumbnail_for_info(
    info: dict[str, object],
    media_base_path: str,
) -> None:
    """Downloads the thumbnail URL from a yt-dlp info dict to disk.

    Saves the image as ``{media_base_path}.jpg`` so that
    :func:`process_thumbnail` can locate and process it.  Skips silently
    when no thumbnail URL is present or when the URL fails validation.

    Args:
        info: yt-dlp info dict that may contain a ``"thumbnail"`` key.
        media_base_path: Filesystem path of the media file without its
            extension (used to derive the thumbnail output path).

    Returns:
        None
    """
    thumb_url = info.get("thumbnail")
    if not isinstance(thumb_url, str) or not thumb_url:
        return
    if not validate_url(thumb_url):
        return

    thumb_dest = media_base_path + ".jpg"

    def _fetch() -> None:
        req = urllib.request.Request(
            thumb_url,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data: bytes = resp.read()
            with open(thumb_dest, "wb") as fh:
                fh.write(data)
        except (OSError, ValueError):
            pass

    await asyncio.to_thread(_fetch)


async def postprocess_aria2_download(
    extract_result: ExtractResult,
    downloaded_paths: list[str],
    is_audio: bool,
    convert_to_mp3: bool = False,
    convert_to_mp4: bool = False,
) -> DownloadResult:
    """Runs ffmpeg postprocessing on aria2c-downloaded files and returns metadata.

    Called after all streams have been confirmed complete by the aria2c RPC
    daemon.  Merges video+audio streams when required, applies any requested
    transcoding, processes the thumbnail, and returns a fully populated
    :class:`DownloadResult` ready for Telegram upload.

    Args:
        extract_result: Output of :func:`extract_for_aria2` describing the
            expected streams and resolved yt-dlp info.
        downloaded_paths: Absolute file paths for each downloaded stream,
            ordered parallel to ``extract_result["streams"]``.
        is_audio: ``True`` when the result should be an audio file.
        convert_to_mp3: When ``True`` and ``is_audio`` is also ``True``,
            transcodes the audio stream to MP3 via ffmpeg.
        convert_to_mp4: When ``True`` and ``is_audio`` is ``False``, remuxes
            the merged or single output stream to an MP4 container.

    Returns:
        :class:`DownloadResult` with the final file path and media metadata.

    Raises:
        OSError: When a required postprocessing step fails and no usable
            output file can be produced, or when the resolved path escapes
            the downloads directory.
    """
    info = extract_result["info"]
    video_id = extract_result["video_id"]
    merge_required = extract_result["merge_required"]
    final_ext = extract_result["final_ext"]
    streams = extract_result["streams"]

    final_path = str(_DOWNLOADS_DIR / f"{video_id}.{final_ext}")

    video_path: str | None = None
    audio_path: str | None = None
    for path, stream in zip(downloaded_paths, streams, strict=False):
        if stream["is_video_stream"]:
            video_path = path
        else:
            audio_path = path

    if merge_required and video_path and audio_path:
        ok = await _merge_streams(video_path, audio_path, final_path)
        if not ok:
            raise OSError("ffmpeg stream merge failed; cannot produce output file")
        for path in downloaded_paths:
            try:
                await remove_file(path)
            except OSError:
                pass

    elif is_audio and convert_to_mp3:
        source = downloaded_paths[0] if downloaded_paths else None
        if source is None:
            raise OSError("No downloaded audio file found for MP3 transcoding")
        ok = await _transcode_to_mp3(source, final_path)
        if not ok:
            logger.warning("MP3 transcode failed; using native audio file as-is")
            final_path = source
        elif source != final_path:
            try:
                await remove_file(source)
            except OSError:
                pass

    elif not is_audio and convert_to_mp4 and not merge_required:
        source = downloaded_paths[0] if downloaded_paths else None
        if source is None:
            raise OSError("No downloaded video file found for MP4 remux")
        if source == final_path:
            # Source is already in the target container — no remux needed.
            pass
        else:
            ok = await _remux_to_mp4(source, final_path)
            if not ok:
                logger.warning("MP4 remux failed; using native container as-is")
                final_path = source
            elif source != final_path:
                try:
                    await remove_file(source)
                except OSError:
                    pass

    else:
        source = downloaded_paths[0] if downloaded_paths else None
        if source is None:
            raise OSError("No downloaded file found")
        final_path = source

    resolved = Path(final_path).resolve()
    if not str(resolved).startswith(str(_DOWNLOADS_DIR)):
        raise OSError(f"Resolved file path escapes downloads directory: {resolved}")

    base_path = os.path.splitext(str(resolved))[0]
    await _download_thumbnail_for_info(info, base_path)
    thumbnail_path = await process_thumbnail(str(resolved))

    title = str(info.get("title", "Unknown Media"))
    ext = os.path.splitext(str(resolved))[1].lstrip(".")

    raw_duration = info.get("duration")
    duration: int | None = int(raw_duration) if isinstance(raw_duration, (int, float)) else None
    raw_width = info.get("width")
    width: int | None = raw_width if isinstance(raw_width, int) else None
    raw_height = info.get("height")
    height: int | None = raw_height if isinstance(raw_height, int) else None

    if duration is None or width is None or height is None:
        probe = await ffprobe_metadata(str(resolved))
        if duration is None:
            duration = probe["duration"]
        if width is None:
            width = probe["width"]
        if height is None:
            height = probe["height"]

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

    raw_track = info.get("track")
    track_title: str | None = str(raw_track) if isinstance(raw_track, str) else title

    return DownloadResult(
        file_path=str(resolved),
        title=title,
        ext=ext,
        duration=duration,
        width=width,
        height=height,
        performer=performer,
        track_title=track_title,
        thumbnail_path=thumbnail_path,
    )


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
        "outtmpl": str(_DOWNLOADS_DIR / "%(id)s.%(ext)s"),
        "restrictfilenames": True,
        "quiet": True,
        "no_warnings": True,
        "writethumbnail": True,
    }
    options.update(cast(YdlOptions, _cookies_opts()))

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
                f"/{video_part}+bestaudio"
                f"/{video_part}"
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
            if isinstance(_actual, str) and await file_exists(
                _actual,
            ):
                file_path = _actual

    if is_audio:
        if convert_to_mp3:
            # After FFmpegExtractAudio the extension is always .mp3
            # regardless of the original container — resolve explicitly.
            base_path = os.path.splitext(file_path)[0]
            mp3_path = base_path + ".mp3"
            if await file_exists(mp3_path):
                file_path = mp3_path
            else:
                file_path = (
                    await _find_file_by_extensions(
                        base_path,
                        _AUDIO_EXTENSIONS,
                    )
                    or file_path
                )
        elif not await file_exists(file_path):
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
    elif not await file_exists(file_path):
        logger.warning(
            "Expected video file not found: %s; scanning for alternatives",
            file_path,
        )
        base_path = os.path.splitext(file_path)[0]
        file_path = await _find_file_by_extensions(base_path, _VIDEO_EXTENSIONS) or file_path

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
    duration: int | None = int(raw_duration) if isinstance(raw_duration, (int, float)) else None
    raw_width = info.get("width")
    width: int | None = raw_width if isinstance(raw_width, int) else None
    raw_height = info.get("height")
    height: int | None = raw_height if isinstance(raw_height, int) else None

    # Fill any remaining gaps with ffprobe.
    if duration is None or width is None or height is None:
        probe = await ffprobe_metadata(str(resolved))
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
    thumbnail_path = await process_thumbnail(str(resolved))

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
    }
    options.update(cast(YdlOptions, _cookies_opts()))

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

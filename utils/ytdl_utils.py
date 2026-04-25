"""yt-dlp utility functions: download workers, validation, and media formatting."""

import asyncio
import ipaddress
import logging
import os
import re
import shutil
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import TypedDict, cast

import yt_dlp
from pyrogram.client import Client
from pyrogram.types import InlineKeyboardButton

from core.config import DOWNLOAD_DIR_PATH, YTDL_COOKIES_FILE
from core.message import SafeCallbackQuery
from utils import aria2_client as _aria2
from utils.download_upload import (
    MediaType,
    StatusEntry,
    TelegramUploadMetadata,
    send_telegram_media,
)
from utils.fileio import file_exists, remove_file, write_bytes
from utils.media_utils import ffprobe_metadata, process_thumbnail
from utils.path_utils import find_file_by_extensions, require_path_within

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


def _title_from_info(info: Mapping[str, object]) -> str:
    """Returns the best-effort media title from yt-dlp metadata.

    Args:
        info: yt-dlp metadata mapping.

    Returns:
        Media title, or ``"Unknown Media"`` when absent.
    """
    return str(info.get("title", "Unknown Media"))


def _performer_from_info(info: Mapping[str, object]) -> str | None:
    """Returns the most useful performer label from yt-dlp metadata.

    Args:
        info: yt-dlp metadata mapping.

    Returns:
        Artist, uploader, or channel name, in that order, or ``None``.
    """
    for key in ("artist", "uploader", "channel"):
        raw_value = info.get(key)
        if isinstance(raw_value, str) and raw_value:
            return raw_value
    return None


def _track_title_from_info(info: Mapping[str, object], *, fallback_title: str) -> str:
    """Returns the track title from yt-dlp metadata or a fallback title.

    Args:
        info: yt-dlp metadata mapping.
        fallback_title: Title used when no explicit track name exists.

    Returns:
        Track title string.
    """
    raw_track = info.get("track")
    if isinstance(raw_track, str) and raw_track:
        return raw_track
    return fallback_title


async def _media_dimensions_from_info(
    info: Mapping[str, object],
    resolved_path: Path,
) -> tuple[int | None, int | None, int | None]:
    """Returns duration and dimensions using yt-dlp metadata with ffprobe fallback.

    Args:
        info: yt-dlp metadata mapping.
        resolved_path: Final validated media path.

    Returns:
        Tuple of ``(duration, width, height)``.
    """
    raw_duration = info.get("duration")
    duration: int | None = int(raw_duration) if isinstance(raw_duration, (int, float)) else None
    raw_width = info.get("width")
    width: int | None = raw_width if isinstance(raw_width, int) else None
    raw_height = info.get("height")
    height: int | None = raw_height if isinstance(raw_height, int) else None

    if duration is None or width is None or height is None:
        probe = await ffprobe_metadata(str(resolved_path))
        if duration is None:
            duration = probe["duration"]
        if width is None:
            width = probe["width"]
        if height is None:
            height = probe["height"]

    return duration, width, height


async def _build_download_result(
    info: Mapping[str, object],
    media_path: str | Path,
    *,
    fetch_thumbnail: bool = False,
) -> "DownloadResult":
    """Builds a normalized download result from yt-dlp metadata and a file path.

    Args:
        info: yt-dlp metadata mapping.
        media_path: Downloaded media file path.
        fetch_thumbnail: Whether to fetch the thumbnail URL before processing.

    Returns:
        Normalized :class:`DownloadResult` for upload handlers.

    Raises:
        OSError: If the media path escapes the downloads directory.
    """
    resolved = require_path_within(_DOWNLOADS_DIR, media_path, label="downloads directory")
    if fetch_thumbnail:
        media_base_path = str(resolved.parent / resolved.stem)
        await _download_thumbnail_for_info(info, media_base_path)

    title = _title_from_info(info)
    duration, width, height = await _media_dimensions_from_info(info, resolved)

    return DownloadResult(
        file_path=str(resolved),
        title=title,
        ext=resolved.suffix.lstrip("."),
        duration=duration,
        width=width,
        height=height,
        performer=_performer_from_info(info),
        track_title=_track_title_from_info(info, fallback_title=title),
        thumbnail_path=await process_thumbnail(str(resolved)),
    )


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
    concurrent_fragment_downloads: int


class DownloadProgress(TypedDict, total=False):
    """Represents a progress event emitted by yt-dlp."""

    status: str
    downloaded_bytes: float
    total_bytes: float
    total_bytes_estimate: float
    speed: float
    eta: float
    filename: str


# HLS protocols that aria2c cannot handle natively but can be downloaded via
# ffmpeg as an external subprocess when ffmpeg is available on PATH.
_HLS_PROTOCOLS: frozenset[str] = frozenset({"m3u8", "m3u8_native"})

# Adaptive/segmented protocols that neither aria2c nor the ffmpeg-assisted path
# support.  Downloads using these protocols fall back to yt-dlp's built-in
# downloader.
_ARIA2C_UNSUPPORTED_PROTOCOLS: frozenset[str] = frozenset(
    {"http_dash_segments", "ism", "f4m"},
)


class _AdaptiveStreamError(ValueError):
    """Raised when a stream uses an adaptive protocol aria2c cannot handle.

    Callers catching this error should fall back to yt-dlp's built-in
    downloader which handles HLS and DASH segment concatenation natively.
    """


STATUS_UPDATE_INTERVAL_SECONDS: float = 5.0

type RefreshStatusCallback = Callable[[], Coroutine[object, object, None]]
type UploadProgressCallback = Callable[[int, int], Coroutine[object, object, None]]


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
    is_hls: bool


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
    else:
        # Always prefer M4A/AAC audio for video downloads so the merged
        # container is broadly compatible.  Falls back through lower-quality
        # m4a, then any bestaudio, then video-only if no audio exists.
        video_part = format_id.split("+")[0] if "+" in format_id else format_id
        options["format"] = (
            f"{video_part}+bestaudio[ext=m4a]"
            f"/{video_part}+bestaudio[acodec^=mp4a]"
            f"/{video_part}+bestaudio"
            f"/{video_part}"
        )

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
            fmt_is_hls = proto in _HLS_PROTOCOLS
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
                    is_hls=fmt_is_hls,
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
        single_is_hls = proto in _HLS_PROTOCOLS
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
                is_hls=single_is_hls,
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
    info: Mapping[str, object],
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

    def _fetch() -> bytes | None:
        req = urllib.request.Request(
            thumb_url,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except (OSError, ValueError):
            return None

    thumb_bytes = await asyncio.to_thread(_fetch)
    if thumb_bytes is None:
        return
    try:
        await write_bytes(thumb_dest, thumb_bytes)
    except OSError:
        pass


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

    return await _build_download_result(info, final_path, fetch_thumbnail=True)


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
        # Download up to 4 fragments in parallel for HLS/DASH streams.  This
        # prevents the apparent speed collapse near the end of a fragmented
        # download where trailing segments are individually very small.
        "concurrent_fragment_downloads": 4,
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
    else:
        # Always prefer M4A/AAC audio for video downloads — AAC is broadly
        # container-compatible and avoids silent fallback to webm/mkv when
        # Opus audio is paired with an MP4 video stream.
        video_part = format_id.split("+")[0] if "+" in format_id else format_id
        options["format"] = (
            f"{video_part}+bestaudio[ext=m4a]"
            f"/{video_part}+bestaudio[acodec^=mp4a]"
            f"/{video_part}+bestaudio"
            f"/{video_part}"
        )
        if convert_to_mp4:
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
                    await find_file_by_extensions(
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
                await find_file_by_extensions(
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
        file_path = await find_file_by_extensions(base_path, _VIDEO_EXTENSIONS) or file_path

    return await _build_download_result(info, file_path)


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


def raise_if_ytdl_cancelled(
    cancel_event: asyncio.Event,
    status_entry: StatusEntry | None = None,
) -> None:
    """Raises ``CancelledError`` once an active ytdl operation is cancelled.

    Args:
        cancel_event: Event set by the cancel command.
        status_entry: Optional status entry to mark as cancelled first.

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


async def validate_session_owner(
    query: SafeCallbackQuery,
    state: Mapping[str, Mapping[str, object]],
    short_id: str,
) -> bool:
    """Checks that the callback user owns the given ytdl session.

    Args:
        query: Incoming callback query.
        state: Session dict keyed by short IDs.
        short_id: Session identifier extracted from callback data.

    Returns:
        ``True`` when ownership is confirmed, otherwise ``False``.
    """
    if short_id not in state:
        await query.answer("Session expired or invalid.", show_alert=True)
        return False
    if not query.from_user:
        await query.answer("Session expired or invalid.", show_alert=True)
        return False
    if state[short_id].get("user_id") != query.from_user.id:
        await query.answer("This session belongs to another user.", show_alert=True)
        return False
    return True


def build_video_format_buttons(
    formats: list[dict[str, object]],
    short_id: str,
) -> list[list[InlineKeyboardButton]]:
    """Builds inline keyboard buttons for available video formats.

    Args:
        formats: Raw format dicts extracted by yt-dlp.
        short_id: Session identifier for callback data routing.

    Returns:
        Nested button list ready for ``InlineKeyboardMarkup``.
    """
    best_video: dict[tuple[int, str, bool], dict[str, object]] = {}
    for fmt in formats:
        raw_vcodec = fmt.get("vcodec")
        height = fmt.get("height")
        if not isinstance(raw_vcodec, str) or raw_vcodec == "none":
            continue
        if not isinstance(height, int) or height <= 0:
            continue
        norm = normalize_vcodec(raw_vcodec)
        # Include is_hls in the dedup key so HLS and non-HLS formats at the
        # same resolution are kept as separate entries instead of one
        # silently replacing the other.
        proto = str(fmt.get("protocol", ""))
        is_hls_fmt = proto in _HLS_PROTOCOLS
        key = (height, norm, is_hls_fmt)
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
        key=lambda fmt: (
            int(height) if isinstance(height := fmt.get("height"), int) else 0,
            float(vbr) if isinstance(vbr := fmt.get("vbr"), (int, float)) else 0.0,
        ),
        reverse=True,
    )[:8]

    if not sorted_video:
        return [
            [
                InlineKeyboardButton(
                    "🌟 Best Video+Audio",
                    callback_data=f"ytdl_dl_{short_id}_best",
                ),
            ],
        ]

    buttons: list[list[InlineKeyboardButton]] = []
    for fmt in sorted_video:
        format_id_val = fmt.get("format_id")
        if not isinstance(format_id_val, str) or not validate_format_id(format_id_val):
            continue
        height_val = fmt["height"]
        raw_vcodec = fmt.get("vcodec", "")
        norm_vcodec = normalize_vcodec(str(raw_vcodec)) if raw_vcodec else ""
        ext_val = fmt.get("ext")
        vbr_val = fmt.get("vbr")

        label = f"🎬 {height_val}p"
        if norm_vcodec and norm_vcodec != "none":
            label += f" • {norm_vcodec}"
        if isinstance(ext_val, str) and ext_val:
            label += f" • {ext_val}"
        if isinstance(vbr_val, (int, float)) and vbr_val > 0:
            label += f" • {float(vbr_val):.1f}K"
        if len(label) > 64:
            label = label[:61] + "..."

        buttons.append(
            [
                InlineKeyboardButton(
                    label,
                    callback_data=f"ytdl_dl_{short_id}_{format_id_val}",
                ),
            ],
        )
    return buttons


def build_audio_format_buttons(
    formats: list[dict[str, object]],
    short_id: str,
) -> list[list[InlineKeyboardButton]]:
    """Builds inline keyboard buttons for available audio-only formats.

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
        norm_acodec = normalize_acodec(raw_acodec)
        dedup_key = (norm_acodec, abr_int)
        if dedup_key in seen_audio:
            continue
        seen_audio.add(dedup_key)
        audio_formats.append(fmt)

    audio_formats.sort(
        key=lambda fmt: float(abr) if isinstance(abr := fmt.get("abr"), (int, float)) else 0.0,
        reverse=True,
    )

    if not audio_formats:
        return [
            [
                InlineKeyboardButton(
                    "🎵 High Quality (MP3)",
                    callback_data=f"ytdl_dl_{short_id}_bestaudio",
                ),
            ],
        ]

    buttons: list[list[InlineKeyboardButton]] = []
    for fmt in audio_formats:
        format_id_val = fmt.get("format_id")
        if not isinstance(format_id_val, str):
            continue
        raw_acodec = fmt.get("acodec", "")
        norm_acodec = normalize_acodec(str(raw_acodec)) if raw_acodec else ""
        abr_val = fmt.get("abr")
        asr_val = fmt.get("asr")
        ext_val = fmt.get("ext")

        label = "🎵"
        if isinstance(abr_val, (int, float)) and abr_val > 0:
            label += f" {int(abr_val)} kbps"
        if norm_acodec and norm_acodec != "none":
            label += f" • {norm_acodec}"
        if isinstance(asr_val, (int, float)) and asr_val > 0:
            label += f" • {int(asr_val / 1000)} kHz"
        if isinstance(ext_val, str) and ext_val:
            label += f" • .{ext_val}"
        if len(label) > 64:
            label = label[:61] + "..."

        buttons.append(
            [
                InlineKeyboardButton(
                    label,
                    callback_data=f"ytdl_dl_{short_id}_{format_id_val}",
                ),
            ],
        )
    return buttons


async def monitor_download_progress(
    download_future: asyncio.Future[DownloadResult],
    progress_queue: asyncio.Queue[DownloadProgress],
    status_entry: StatusEntry,
    refresh: RefreshStatusCallback,
    short_id: str,
    start_time: float,
) -> DownloadResult:
    """Drains the progress queue and updates the UI while a yt-dlp download runs.

    Args:
        download_future: Future wrapping the ``download_video`` executor call.
        progress_queue: Queue receiving yt-dlp progress payloads.
        status_entry: Mutable status entry tracking download progress.
        refresh: Async callable that re-renders the shared status panel.
        short_id: Session identifier for logging.
        start_time: Unix timestamp when the download phase started.

    Returns:
        The completed ``DownloadResult``.
    """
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
                update_status = update.get("status")

                if update_status == "finished":
                    # All fragments have been fetched; yt-dlp is now in its
                    # post-processing phase (concatenating or muxing with
                    # ffmpeg).  Transition the panel to "processing" so the
                    # user sees meaningful feedback instead of a stalled
                    # near-zero speed bar.
                    status_entry["status"] = "processing"
                    status_entry["speed"] = 0.0
                    status_entry["eta"] = 0.0
                    status_entry["progress_pct"] = 100.0
                    status_entry["elapsed"] = time.time() - start_time
                else:
                    # Active download — update all transfer metrics.
                    for update_key, entry_key in (
                        ("downloaded_bytes", "current_bytes"),
                        ("total_bytes", "total_bytes"),
                        ("speed", "speed"),
                        ("eta", "eta"),
                    ):
                        val = update.get(update_key)
                        if isinstance(val, (int, float)):
                            status_entry[entry_key] = float(val)  # type: ignore[literal-required]

                    if status_entry["total_bytes"] == 0.0:
                        total_estimate = update.get("total_bytes_estimate")
                        if isinstance(total_estimate, (int, float)):
                            status_entry["total_bytes"] = float(total_estimate)

                    downloaded = status_entry["current_bytes"]
                    total = status_entry["total_bytes"]
                    status_entry["progress_pct"] = (
                        (downloaded * 100.0 / total) if total > 0 else 0.0
                    )
                    status_entry["elapsed"] = time.time() - start_time

            if drained:
                await refresh()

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


async def monitor_aria2_downloads(
    gids: list[str],
    status_entry: StatusEntry,
    refresh: RefreshStatusCallback,
    short_id: str,
    start_time: float,
) -> None:
    """Polls aria2c for a set of GIDs and updates the shared status entry.

    Args:
        gids: aria2c download GIDs to monitor.
        status_entry: Mutable status entry used for progress display.
        refresh: Async callable that re-renders the shared status panel.
        short_id: Session identifier for log context.
        start_time: Unix timestamp when the download phase started.

    Returns:
        None

    Raises:
        RuntimeError: When any aria2c download reports an error or removal.
    """
    await refresh()

    while True:
        total_bytes = 0.0
        completed_bytes = 0.0
        total_speed = 0.0
        all_done = True

        for gid in gids:
            try:
                status = await _aria2.tell_status(gid)
            except Exception:
                all_done = False
                continue

            aria2_status = str(status.get("status", ""))
            if aria2_status == "error":
                err_msg = (
                    str(status.get("errorMessage", ""))
                    or f"error code {status.get('errorCode', '?')}"
                )
                raise RuntimeError(f"aria2c download error: {err_msg}")
            if aria2_status == "removed":
                raise RuntimeError("aria2c download was removed externally")

            if aria2_status != "complete":
                all_done = False

            total_bytes += int(status.get("totalLength", 0))
            completed_bytes += int(status.get("completedLength", 0))
            total_speed += int(status.get("downloadSpeed", 0))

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

        if not all_done:
            await refresh()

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


async def _download_hls_ffmpeg(
    stream: StreamTask,
    output_path: str,
    status_entry: StatusEntry,
    refresh: RefreshStatusCallback,
    short_id: str,
    start_time: float,
) -> None:
    """Downloads an HLS/m3u8 stream to disk using ffmpeg.

    Runs ``ffmpeg -i <m3u8_url> -c copy <output_path>`` as an async
    subprocess and monitors download progress by polling the output file
    size.  Because the total size of an HLS stream is not known in advance,
    ``status_entry["total_bytes"]`` is left at ``0.0`` and
    ``progress_pct`` is reported as ``0.0`` throughout; the panel still
    shows live download speed and elapsed time.

    Args:
        stream: HLS stream descriptor from :func:`extract_for_aria2`.
        output_path: Absolute path where ffmpeg should write the output file.
        status_entry: Mutable status entry used for progress display.
        refresh: Async callable that re-renders the shared status panel.
        short_id: Session identifier for log context.
        start_time: Unix timestamp when the download phase started.

    Returns:
        None

    Raises:
        OSError: When ffmpeg is not found on PATH or the download fails.
    """
    ffmpeg_bin = await asyncio.to_thread(shutil.which, "ffmpeg")
    if not ffmpeg_bin:
        raise OSError("ffmpeg not found on PATH; cannot download HLS stream")

    # Build the ffmpeg command.  HTTP headers (e.g. cookies, referer) are
    # forwarded via the -headers option so authenticated HLS playlists work.
    cmd: list[str] = [ffmpeg_bin, "-y"]
    if stream["headers"]:
        header_str = "\r\n".join(f"{k}: {v}" for k, v in stream["headers"].items())
        cmd += ["-headers", header_str]
    cmd += ["-i", stream["url"], "-c", "copy", output_path]

    logger.info(
        "[%s] hls-ffmpeg start filename=%s",
        short_id,
        stream["filename"],
    )

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )

    last_size = 0.0
    last_tick = time.time()

    try:
        while True:
            # Check if ffmpeg has finished.
            done = proc.returncode is not None
            if not done:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                    done = True
                except TimeoutError:
                    pass

            # Update progress from output file size.
            try:
                size = float(os.path.getsize(output_path))
            except OSError:
                size = 0.0

            now = time.time()
            elapsed_tick = now - last_tick
            speed = (size - last_size) / elapsed_tick if elapsed_tick > 0 else 0.0
            last_size = size
            last_tick = now

            status_entry["current_bytes"] = size
            status_entry["total_bytes"] = 0.0  # Unknown for HLS
            status_entry["speed"] = max(speed, 0.0)
            status_entry["progress_pct"] = 0.0
            status_entry["eta"] = 0.0
            status_entry["elapsed"] = now - start_time
            await refresh()

            if done:
                break

    except asyncio.CancelledError:
        proc.kill()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except TimeoutError:
            pass
        raise

    if proc.returncode != 0:
        raise OSError(
            f"ffmpeg HLS download failed with exit code {proc.returncode} for {stream['filename']}"
        )

    logger.info(
        "[%s] hls-ffmpeg complete filename=%s size=%d",
        short_id,
        stream["filename"],
        int(last_size),
    )


async def download_via_aria2c(
    url: str,
    format_id: str,
    is_audio: bool,
    convert_to_mp3: bool,
    convert_to_mp4: bool,
    status_entry: StatusEntry,
    refresh: RefreshStatusCallback,
    short_id: str,
    start_time: float,
) -> DownloadResult:
    """Extracts stream URLs, downloads via aria2c RPC, and postprocesses them.

    Args:
        url: Source media URL.
        format_id: yt-dlp format selector string.
        is_audio: Whether the result should be treated as audio.
        convert_to_mp3: Whether to transcode audio output to MP3.
        convert_to_mp4: Whether to remux video output to MP4.
        status_entry: Mutable status entry used for progress display.
        refresh: Async callable that re-renders the shared status panel.
        short_id: Session identifier for log context.
        start_time: Unix timestamp when the download phase started.

    Returns:
        Completed download result ready for Telegram upload.
    """
    extract_result: ExtractResult = await extract_for_aria2(
        url,
        format_id,
        is_audio,
        convert_to_mp3,
        convert_to_mp4,
    )
    streams = extract_result["streams"]

    # Partition streams into HLS (handled by ffmpeg subprocess) and regular
    # (handled by the aria2c RPC daemon).
    hls_streams: list[tuple[int, StreamTask, str]] = []  # (index, stream, path)
    aria2c_streams: list[tuple[int, StreamTask, str]] = []  # (index, stream, path)

    stream_paths: list[str] = []
    for i, stream in enumerate(streams):
        path = str(DOWNLOAD_DIR_PATH / stream["filename"])
        stream_paths.append(path)
        if stream["is_hls"]:
            hls_streams.append((i, stream, path))
        else:
            aria2c_streams.append((i, stream, path))

    gids: list[str] = []
    for _, stream, _ in aria2c_streams:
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

    async def _cleanup_partial_downloads() -> None:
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
        # Download HLS streams sequentially via ffmpeg, then wait for any
        # non-HLS streams queued in aria2c.
        for _, stream, path in hls_streams:
            await _download_hls_ffmpeg(
                stream,
                path,
                status_entry,
                refresh,
                short_id,
                start_time,
            )

        if gids:
            await monitor_aria2_downloads(
                gids,
                status_entry,
                refresh,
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


async def send_download_result(
    client: Client,
    *,
    chat_id: int,
    file_path: str,
    file_name: str,
    title: str,
    thumbnail_path: str | None,
    is_audio: bool,
    duration: int | None,
    performer: str | None,
    track_title: str | None,
    width: int | None,
    height: int | None,
    reply_to_message_id: int | None,
    progress: UploadProgressCallback,
) -> None:
    """Uploads a completed ytdl result to Telegram with reply fallback.

    Args:
        client: Active bot client.
        chat_id: Destination chat identifier.
        file_path: Downloaded local file path.
        file_name: Filename to expose in Telegram.
        title: Media title for the caption.
        thumbnail_path: Optional thumbnail file path.
        is_audio: Whether the payload should be sent as audio.
        duration: Media duration in seconds.
        performer: Audio performer tag.
        track_title: Audio track title.
        width: Video width in pixels.
        height: Video height in pixels.
        reply_to_message_id: Optional message ID to reply to.
        progress: Upload progress callback.

    Returns:
        None
    """
    media_type: MediaType = "audio" if is_audio else "video"
    metadata: TelegramUploadMetadata = {
        "duration": duration if duration is not None else 0,
        "width": width if width is not None else 0,
        "height": height if height is not None else 0,
        "performer": performer,
        "track_title": track_title,
        "thumbnail_path": thumbnail_path,
    }
    caption_prefix = "🎵" if is_audio else "🎥"
    await send_telegram_media(
        client,
        chat_id=chat_id,
        file_path=Path(file_path),
        file_name=file_name,
        caption=f"{caption_prefix} **{title}**",
        media_type=media_type,
        progress=progress,
        metadata=metadata,
        reply_to_message_id=reply_to_message_id,
    )

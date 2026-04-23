"""Helpers for detecting and fetching torrent/magnet inputs."""

import asyncio
import os
import tempfile
import urllib.parse

import aiohttp

from utils.ytdl_utils import validate_url

_TORRENT_MAX_SIZE: int = 10 * 1024 * 1024  # 10 MB limit for .torrent files


def is_magnet(uri: str) -> bool:
    """Returns ``True`` when *uri* looks like a valid magnet link.

    Args:
        uri: Input string to test.

    Returns:
        ``True`` if the string starts with ``magnet:?`` and contains a
        BitTorrent info-hash parameter.
    """
    return uri.startswith("magnet:?") and "xt=urn:btih:" in uri.lower()


def is_torrent_url(url: str) -> bool:
    """Returns ``True`` when *url* points to a ``.torrent`` file over HTTP(S).

    Args:
        url: URL string to test.

    Returns:
        ``True`` if the URL passes ``validate_url`` and the path ends with
        ``.torrent``.
    """
    if not validate_url(url):
        return False
    parsed = urllib.parse.urlparse(url)
    return parsed.path.lower().endswith(".torrent")


async def download_torrent_file(url: str) -> str:
    """Downloads a remote ``.torrent`` file to a temporary path.

    Uses ``aiohttp`` for a fully non-blocking download.  A bounded read of
    ``_TORRENT_MAX_SIZE + 1`` bytes caps memory usage regardless of how much
    data the remote server attempts to send.

    Args:
        url: HTTP/HTTPS URL pointing to a ``.torrent`` file.

    Returns:
        Absolute path to the downloaded temporary ``.torrent`` file.

    Raises:
        ValueError: If the response exceeds the size limit or is empty.
        aiohttp.ClientError: On network-level failures.
    """
    async with aiohttp.ClientSession() as session, session.get(url) as resp:
        resp.raise_for_status()
        data = await resp.content.read(_TORRENT_MAX_SIZE + 1)
        if not data:
            raise ValueError("Empty response when downloading .torrent file")
        if len(data) > _TORRENT_MAX_SIZE:
            raise ValueError(f".torrent file exceeds {_TORRENT_MAX_SIZE // (1024 * 1024)} MB limit")

    # Write to a temp file using asyncio.to_thread to avoid blocking.
    fd, tmp_path = await asyncio.to_thread(tempfile.mkstemp, suffix=".torrent")

    def _write_and_close() -> None:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)

    await asyncio.to_thread(_write_and_close)
    return tmp_path

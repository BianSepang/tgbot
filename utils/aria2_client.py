"""aria2c RPC daemon lifecycle, async client, and per-chat download state."""

import asyncio
import base64
import logging
import os
import shutil
import time
import urllib.parse
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypedDict, cast

import aiohttp
from pyrogram.client import Client
from pyrogram.types import ReplyParameters

from core.config import DOWNLOAD_DIR, STATUS_MESSAGE_EDIT_INTERVAL_SECONDS
from core.message import SafeMessage
from utils.download_upload import StatusEntry, build_panel_text
from utils.fileio import (
    file_exists,
    is_dir,
    list_dir,
    read_bytes,
    remove_dir,
    remove_file,
    unlink,
)

logger = logging.getLogger(__name__)

type GenericOperationKind = Literal["upload", "ytdl"]

# ---------------------------------------------------------------------------
# Module-level daemon state
# ---------------------------------------------------------------------------

ARIA2_AVAILABLE: bool = False
"""Set to ``True`` after the aria2c daemon starts successfully."""

_JSONRPC_URL: str = "http://localhost:6800/jsonrpc"
_TRACKER_LIST_URL: str = "https://ngosang.github.io/trackerslist/trackers_all_http.txt"
_process: asyncio.subprocess.Process | None = None
_session: aiohttp.ClientSession | None = None


def _is_expected_shutdown_disconnect(exc: BaseException) -> bool:
    """Returns whether an RPC error is expected while the daemon is stopping."""

    return isinstance(exc, aiohttp.ClientConnectionError)


class Aria2RPCError(Exception):
    """Raised when aria2c JSON-RPC endpoint returns an error object.

    Attributes:
        code: JSON-RPC error code from the response.
        message: Human-readable error description from the response.
    """

    def __init__(self, code: int, message: str) -> None:
        """Initialises the error with code and message from the JSON-RPC response.

        Args:
            code: JSON-RPC error code.
            message: Human-readable error description.
        """
        super().__init__(f"aria2 RPC error {code}: {message}")
        self.code: int = code
        self.message: str = message


def is_available() -> bool:
    """Returns whether the aria2c daemon is currently available.

    Checks both the module-level flag and, when a process handle exists,
    confirms the subprocess has not exited unexpectedly.

    Returns:
        bool: ``True`` if aria2c is ready to accept RPC calls.
    """
    if not ARIA2_AVAILABLE:
        return False
    return not (_process is not None and _process.returncode is not None)


# ---------------------------------------------------------------------------
# Daemon lifecycle
# ---------------------------------------------------------------------------


async def _fetch_tracker_list() -> str | None:
    """Fetches an HTTP BitTorrent tracker list and returns a comma-separated URI string.

    Connects to the ngosang tracker list, parses non-empty lines, and joins
    them with commas in the format expected by aria2c's ``--bt-tracker`` option.
    Failures are non-fatal: a warning is logged and ``None`` is returned so
    the daemon starts without extra trackers.

    Returns:
        Comma-separated tracker URI string, or ``None`` when the fetch fails
        or the list is empty.
    """
    try:
        async with aiohttp.ClientSession() as session:
            async with asyncio.timeout(10.0):
                async with session.get(_TRACKER_LIST_URL) as resp:
                    resp.raise_for_status()
                    text = await resp.text()
        trackers = [line.strip() for line in text.splitlines() if line.strip()]
        if not trackers:
            return None
        logger.info("Fetched %d BitTorrent trackers for aria2c.", len(trackers))
        return ",".join(trackers)
    except Exception as exc:
        logger.warning("Could not fetch BitTorrent tracker list (best-effort): %s", exc)
        return None


async def start_daemon() -> None:
    """Starts the aria2c RPC daemon if the binary is available.

    Looks up ``aria2c`` via ``shutil.which``.  When the binary is absent
    a warning is logged and ``ARIA2_AVAILABLE`` remains ``False``.

    The daemon listens only on localhost (``--rpc-listen-all=false``) to
    prevent network exposure. Downloads land in the configured download
    directory prepared during bot startup.

    Returns:
        None
    """
    global _process, _session, ARIA2_AVAILABLE

    aria2c_bin = await asyncio.to_thread(shutil.which, "aria2c")
    if aria2c_bin is None:
        logger.warning("aria2c binary not found on PATH. /download command will be unavailable.")
        ARIA2_AVAILABLE = False
        return

    tracker_list = await _fetch_tracker_list()

    cmd: list[str] = [
        aria2c_bin,
        # RPC
        "--enable-rpc=true",
        "--rpc-listen-all=false",
        "--rpc-listen-port=6800",
        "--rpc-max-request-size=1024M",
        # Download behaviour
        f"--dir={DOWNLOAD_DIR}",
        "--allow-overwrite=true",
        "--auto-file-renaming=true",
        "--continue=true",
        "--check-integrity=true",
        "--reuse-uri=true",
        "--disk-cache=40M",
        "--split=10",
        "--min-split-size=10M",
        "--max-connection-per-server=10",
        "--max-concurrent-downloads=1000",
        "--optimize-concurrent-downloads=true",
        "--max-file-not-found=0",
        "--max-tries=20",
        "--http-accept-gzip=true",
        "--check-certificate=false",
        "--content-disposition-default-utf8=true",
        "--user-agent=Wget/1.12",
        # BitTorrent
        "--enable-dht=true",
        "--bt-enable-lpd=true",
        "--bt-detach-seed-only=true",
        "--bt-remove-unselected-file=true",
        "--bt-max-peers=0",
        "--seed-time=0",
        "--follow-torrent=mem",
        "--peer-id-prefix=-qB4520-",
        "--peer-agent=qBittorrent/4.5.2",
        # Output
        "--quiet=true",
        "--summary-interval=0",
        "--max-upload-limit=1K",
    ]

    if tracker_list:
        cmd.append(f"--bt-tracker={tracker_list}")

    try:
        _process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:
        logger.error("Failed to start aria2c daemon: %s", exc)
        ARIA2_AVAILABLE = False
        return

    _session = aiohttp.ClientSession()

    # Verify the RPC endpoint is reachable (retry a few times).
    for attempt in range(1, 6):
        try:
            await _json_rpc("aria2.getVersion", [], rpc_timeout=2.0)
            ARIA2_AVAILABLE = True
            logger.info("aria2c daemon started on port 6800 (pid=%d)", _process.pid)
            return
        except (aiohttp.ClientError, OSError, TimeoutError):
            await asyncio.sleep(0.4 * attempt)

    logger.error("aria2c process started but RPC is unreachable after retries.")
    await stop_daemon()
    ARIA2_AVAILABLE = False


def _extract_partial_paths(
    download_entries: list[dict[str, object]],
) -> tuple[set[str], set[str]]:
    """Extracts file and directory paths of in-progress downloads for cleanup.

    Inspects the ``files`` array from aria2c RPC responses to determine which
    files and directories were created by active or waiting downloads.
    Multi-file torrents (more than one file entry) are detected and their
    top-level directory — the immediate child of ``DOWNLOAD_DIR`` — is marked
    for recursive removal.

    Args:
        download_entries: Raw response dicts from ``aria2.tellActive`` or
            ``aria2.tellWaiting``.

    Returns:
        A tuple of ``(file_paths, dir_paths)`` where *file_paths* are
        individual files to remove and *dir_paths* are directories to
        remove recursively.
    """
    files_to_delete: set[str] = set()
    dirs_to_delete: set[str] = set()
    download_dir_resolved = Path(DOWNLOAD_DIR).resolve()

    for entry in download_entries:
        files_raw = entry.get("files")
        if not isinstance(files_raw, list) or not files_raw:
            continue

        paths: list[str] = []
        for f in files_raw:
            if isinstance(f, dict):
                path = f.get("path")
                if isinstance(path, str) and path:
                    paths.append(path)

        if not paths:
            continue

        if len(paths) > 1:
            # Multi-file torrent: find the torrent root directory.
            first_resolved = Path(paths[0]).resolve()
            try:
                rel = first_resolved.relative_to(download_dir_resolved)
            except ValueError:
                continue
            if len(rel.parts) > 1:
                torrent_root = str(download_dir_resolved / rel.parts[0])
                dirs_to_delete.add(torrent_root)
            else:
                # All files directly in DOWNLOAD_DIR (unusual); delete individually.
                files_to_delete.update(paths)
        else:
            files_to_delete.add(paths[0])

    return files_to_delete, dirs_to_delete


async def _cleanup_partial_downloads(
    file_paths: set[str],
    dir_paths: set[str],
) -> int:
    """Removes partial download files and directories from disk.

    Files that do not exist are silently skipped.  Each deletion is
    individually guarded so that a failure on one path does not prevent
    cleanup of the remaining paths.  The companion ``.aria2`` control file
    is also removed for every individual file.

    Args:
        file_paths: Absolute paths of individual files to remove.
        dir_paths: Absolute paths of directories to remove recursively.

    Returns:
        The total number of files and directories successfully removed.
    """
    count = 0
    download_dir_resolved = Path(DOWNLOAD_DIR).resolve()

    for fpath in file_paths:
        try:
            resolved = Path(fpath).resolve()
            if not resolved.is_relative_to(download_dir_resolved):
                logger.warning("Skipping cleanup outside download dir: %s", fpath)
                continue
            if await file_exists(fpath):
                await remove_file(fpath)
                count += 1
                logger.info("Cleaned up partial download: %s", fpath)
            aria2_sidecar = fpath + ".aria2"
            if await file_exists(aria2_sidecar):
                await remove_file(aria2_sidecar)
                count += 1
        except OSError as exc:
            logger.warning("Failed to clean up %s: %s", fpath, exc)

    for dpath in dir_paths:
        try:
            resolved = Path(dpath).resolve()
            if not resolved.is_relative_to(download_dir_resolved):
                logger.warning("Skipping cleanup outside download dir: %s", dpath)
                continue
            if resolved == download_dir_resolved:
                logger.warning("Refusing to delete download directory itself: %s", dpath)
                continue
            if await is_dir(dpath):
                await remove_dir(dpath)
                count += 1
                logger.info("Cleaned up partial torrent directory: %s", dpath)
        except OSError as exc:
            logger.warning("Failed to clean up directory %s: %s", dpath, exc)

    return count


async def stop_daemon() -> None:
    """Terminates the aria2c subprocess if it is running.

    Before killing the subprocess, performs four cleanup steps:

    1. Collects file paths of all in-progress downloads via RPC.
    2. Force-removes all active and waiting downloads via RPC and purges
       completed / errored / removed results from aria2's memory.
    3. Deletes orphaned ``.aria2`` control files from the configured
       download directory.
    4. Removes partially downloaded files and torrent directories that
       were still in progress when the daemon was stopped.

    Each step is individually guarded so that errors in one step do not
    prevent the remaining steps or the final process termination.

    Returns:
        None
    """
    global _process, _session, ARIA2_AVAILABLE

    partial_files: set[str] = set()
    partial_dirs: set[str] = set()

    # ------------------------------------------------------------------
    # 1. RPC cleanup: cancel all active + waiting downloads, purge results
    # ------------------------------------------------------------------
    if ARIA2_AVAILABLE and _session is not None and not _session.closed:
        try:
            gids: list[str] = []
            rpc_cleanup_available = True

            def _handle_cleanup_rpc_error(action: str, exc: BaseException) -> None:
                nonlocal rpc_cleanup_available
                if _is_expected_shutdown_disconnect(exc):
                    if rpc_cleanup_available and gids:
                        logger.info(
                            "aria2 RPC cleanup ended early during shutdown while %s: "
                            "daemon is already disconnecting (%s)",
                            action,
                            exc,
                        )
                    rpc_cleanup_available = False
                    return
                logger.warning("Could not %s during cleanup: %s", action, exc)

            if rpc_cleanup_available:
                try:
                    active_raw = cast(
                        list[dict[str, object]],
                        await _json_rpc("aria2.tellActive", [], rpc_timeout=3.0),
                    )
                    gids.extend(str(entry["gid"]) for entry in active_raw if entry.get("gid"))
                    _pf, _pd = _extract_partial_paths(active_raw)
                    partial_files.update(_pf)
                    partial_dirs.update(_pd)
                except (Aria2RPCError, TimeoutError, aiohttp.ClientError) as exc:
                    _handle_cleanup_rpc_error("fetch active downloads", exc)

            if rpc_cleanup_available:
                try:
                    waiting_raw = cast(
                        list[dict[str, object]],
                        await _json_rpc("aria2.tellWaiting", [0, 1000], rpc_timeout=3.0),
                    )
                    gids.extend(str(entry["gid"]) for entry in waiting_raw if entry.get("gid"))
                    _pf, _pd = _extract_partial_paths(waiting_raw)
                    partial_files.update(_pf)
                    partial_dirs.update(_pd)
                except (Aria2RPCError, TimeoutError, aiohttp.ClientError) as exc:
                    _handle_cleanup_rpc_error("fetch waiting downloads", exc)

            for gid in gids:
                if not rpc_cleanup_available:
                    break
                try:
                    await _json_rpc("aria2.forceRemove", [gid], rpc_timeout=3.0)
                except aiohttp.ClientConnectionError as exc:
                    _handle_cleanup_rpc_error(f"cancel download {gid}", exc)
                    break
                except (Aria2RPCError, TimeoutError, aiohttp.ClientError):
                    pass

            if gids:
                logger.info("Cancelled %d aria2 download(s) on shutdown.", len(gids))

            if rpc_cleanup_available:
                try:
                    await _json_rpc("aria2.purgeDownloadResult", [], rpc_timeout=3.0)
                except (Aria2RPCError, TimeoutError, aiohttp.ClientError) as exc:
                    _handle_cleanup_rpc_error("purge aria2 download results", exc)

        except Exception as exc:
            logger.warning("Unexpected error during aria2 RPC cleanup: %s", exc)

    # ------------------------------------------------------------------
    # 2. Delete orphaned .aria2 control files from the configured download dir
    # ------------------------------------------------------------------
    try:
        dir_entries = await list_dir(DOWNLOAD_DIR)
    except OSError:
        dir_entries = []

    deleted = 0
    for name in dir_entries:
        if name.endswith(".aria2"):
            ctrl_path = os.path.join(DOWNLOAD_DIR, name)
            try:
                await unlink(ctrl_path)
                deleted += 1
            except OSError as exc:
                logger.warning("Could not delete .aria2 file %s: %s", ctrl_path, exc)
    if deleted:
        logger.info("Deleted %d orphaned .aria2 control file(s).", deleted)

    # ------------------------------------------------------------------
    # 3. Remove partial download files / torrent directories
    # ------------------------------------------------------------------
    if partial_files or partial_dirs:
        cleaned = await _cleanup_partial_downloads(partial_files, partial_dirs)
        if cleaned:
            logger.info("Cleaned up %d partial download(s) on shutdown.", cleaned)

    # ------------------------------------------------------------------
    # 4. Close aiohttp session and terminate the subprocess
    # ------------------------------------------------------------------
    if _session is not None:
        await _session.close()
        _session = None

    if _process is not None:
        try:
            _process.terminate()
            await asyncio.wait_for(_process.wait(), timeout=5)
        except TimeoutError:
            _process.kill()
            try:
                await asyncio.wait_for(_process.wait(), timeout=3)
            except TimeoutError:
                logger.warning(
                    "aria2c process (pid=%d) did not exit after SIGKILL",
                    _process.pid,
                )
        except OSError:
            pass
        logger.info("aria2c daemon stopped.")
        _process = None
    ARIA2_AVAILABLE = False


# ---------------------------------------------------------------------------
# Async RPC helpers (fully non-blocking via aiohttp JSON-RPC)
# ---------------------------------------------------------------------------


class Aria2Status(TypedDict, total=False):
    """Subset of fields returned by ``aria2.tellStatus``."""

    gid: str
    status: str
    totalLength: str
    completedLength: str
    downloadSpeed: str
    files: list[dict[str, object]]
    errorCode: str
    errorMessage: str
    # BitTorrent-specific fields
    bittorrent: dict[str, object]
    numSeeders: str
    connections: str
    numPieces: str
    pieceLength: str
    followedBy: list[str]  # GIDs spawned after magnet metadata-fetch completes


async def _json_rpc(
    method: str,
    params: Sequence[object],
    *,
    rpc_timeout: float = 10.0,
) -> object:
    """Sends a JSON-RPC 2.0 request to the aria2c daemon and returns the result.

    Args:
        method: aria2 JSON-RPC method name, e.g. ``"aria2.addUri"``.
        params: Positional parameters for the method.
        rpc_timeout: Request timeout in seconds.  Defaults to ``10.0``.

    Returns:
        The ``"result"`` value from the JSON-RPC response.

    Raises:
        Aria2RPCError: If the response contains a JSON-RPC ``"error"`` field.
        TimeoutError: If the request exceeds ``rpc_timeout`` seconds.
        aiohttp.ClientError: On network-level failures.
        RuntimeError: If the aiohttp session has not been initialised.
    """
    if _session is None:
        raise RuntimeError("aiohttp session is not initialised; aria2c daemon may not be running")

    payload: dict[str, object] = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": method,
        "params": list(params),
    }

    async with asyncio.timeout(rpc_timeout):
        async with _session.post(_JSONRPC_URL, json=payload) as resp:
            resp.raise_for_status()
            data = cast(dict[str, object], await resp.json())

    if "error" in data:
        err = cast(dict[str, object], data["error"])
        raise Aria2RPCError(
            code=cast(int, err.get("code", -1)),
            message=str(err.get("message", "unknown error")),
        )

    return data.get("result")


async def add_uri(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    out: str | None = None,
) -> str:
    """Adds a download URI and returns the assigned GID.

    **Security:** Callers MUST validate ``url`` with
    ``ytdl_utils.validate_url()`` (or equivalent) before invoking this
    function.  No URL validation is performed here because this layer is
    transport-only.

    Args:
        url: HTTP/HTTPS URL to download.  Must be pre-validated.
        headers: Optional HTTP request headers forwarded to aria2c, e.g.
            ``{"Referer": "https://www.youtube.com/"}``.  Each entry is
            serialised as ``"Key: Value"`` per the aria2c RPC spec.
        out: Optional output filename override (basename only, no path
            separators).  When set, aria2c saves the file under this name
            inside the configured download directory.

    Returns:
        The GID string assigned by aria2c.
    """
    options: dict[str, object] = {}
    if headers:
        options["header"] = [f"{k}: {v}" for k, v in headers.items()]
    if out:
        options["out"] = out

    params: list[object] = [[url]]
    if options:
        params.append(options)

    try:
        result = await _json_rpc("aria2.addUri", params)
        return str(result)
    except TimeoutError as exc:
        raise TimeoutError("aria2c RPC timed out while adding URI") from exc


async def add_torrent(torrent_file_path: str) -> str:
    """Adds a BitTorrent download from a local ``.torrent`` file and returns the GID.

    The torrent file is read from disk and base64-encoded before being sent
    to the aria2c RPC endpoint via ``aria2.addTorrent``.

    Args:
        torrent_file_path: Absolute path to a ``.torrent`` file on disk.

    Returns:
        The GID string assigned by aria2c.

    Raises:
        TimeoutError: If the RPC call exceeds the default timeout.
        FileNotFoundError: If the torrent file does not exist.
    """
    raw = await read_bytes(torrent_file_path)
    encoded = await asyncio.to_thread(base64.b64encode, raw)
    torrent_b64 = encoded.decode("ascii")

    try:
        result = await _json_rpc("aria2.addTorrent", [torrent_b64])
        return str(result)
    except TimeoutError as exc:
        raise TimeoutError("aria2c RPC timed out while adding torrent") from exc


async def add_magnet(magnet_uri: str) -> str:
    """Adds a magnet link download and returns the assigned GID.

    Magnet URIs are passed to ``aria2.addUri`` like any other URI.  The
    caller should validate the URI format before invoking this function.

    Args:
        magnet_uri: A ``magnet:?xt=urn:btih:...`` URI string.

    Returns:
        The GID string assigned by aria2c.

    Raises:
        TimeoutError: If the RPC call exceeds the default timeout.
    """
    try:
        result = await _json_rpc("aria2.addUri", [[magnet_uri]])
        return str(result)
    except TimeoutError as exc:
        raise TimeoutError("aria2c RPC timed out while adding magnet link") from exc


async def remove_download(gid: str) -> None:
    """Removes or force-removes a download by GID.

    Tries a graceful ``aria2.remove`` first, falling back to
    ``aria2.forceRemove`` if the download is still active.

    Args:
        gid: Download GID to cancel.

    Returns:
        None
    """
    try:
        try:
            await _json_rpc("aria2.remove", [gid])
        except Aria2RPCError:
            try:
                await _json_rpc("aria2.forceRemove", [gid])
            except Aria2RPCError:
                pass
    except TimeoutError as exc:
        raise TimeoutError("aria2c RPC timed out while cancelling download") from exc


async def tell_status(gid: str) -> Aria2Status:
    """Queries the current status of a download.

    Args:
        gid: Download GID.

    Returns:
        ``Aria2Status`` dict with progress fields.
    """
    try:
        raw = cast(
            dict[str, object],
            await _json_rpc("aria2.tellStatus", [gid], rpc_timeout=5.0),
        )
        files = cast(list[dict[str, object]], raw.get("files", []))
        result = Aria2Status(
            gid=str(raw.get("gid", "")),
            status=str(raw.get("status", "")),
            totalLength=str(raw.get("totalLength", "0")),
            completedLength=str(raw.get("completedLength", "0")),
            downloadSpeed=str(raw.get("downloadSpeed", "0")),
            files=files,
            errorCode=str(raw.get("errorCode", "")),
            errorMessage=str(raw.get("errorMessage", "")),
        )
        # Populate BitTorrent-specific fields when present.
        bt = raw.get("bittorrent")
        if isinstance(bt, dict):
            result["bittorrent"] = bt
        for key in ("numSeeders", "connections", "numPieces", "pieceLength"):
            val = raw.get(key)
            if val is not None:
                result[key] = str(val)  # pyright: ignore[reportIndexIssue]
        followed = raw.get("followedBy")
        if isinstance(followed, list):
            result["followedBy"] = [str(g) for g in followed]
        return result
    except TimeoutError as exc:
        raise TimeoutError(f"aria2c RPC timed out while querying status for {gid}") from exc


async def get_option(gid: str) -> dict[str, str]:
    """Returns the current download options for a GID.

    Calls ``aria2.getOption`` and returns the result as a flat string dict.
    The ``out`` key, when set, contains the filename that aria2c will write
    (honouring a ``Content-Disposition`` header if the server sent one).

    Args:
        gid: Download GID.

    Returns:
        Dict of option names to their string values.

    Raises:
        TimeoutError: If the RPC call exceeds the 5-second timeout.
    """
    try:
        raw = cast(
            dict[str, str],
            await _json_rpc("aria2.getOption", [gid], rpc_timeout=5.0),
        )
        return raw
    except TimeoutError as exc:
        raise TimeoutError(f"aria2c RPC timed out while querying options for {gid}") from exc


async def tell_active() -> list[Aria2Status]:
    """Returns status dicts for all currently active downloads.

    Returns:
        List of ``Aria2Status`` dicts.
    """
    try:
        raw_list = cast(
            list[dict[str, object]],
            await _json_rpc("aria2.tellActive", [], rpc_timeout=5.0),
        )
        results: list[Aria2Status] = []
        for raw in raw_list:
            files = cast(list[dict[str, object]], raw.get("files", []))
            results.append(
                Aria2Status(
                    gid=str(raw.get("gid", "")),
                    status=str(raw.get("status", "")),
                    totalLength=str(raw.get("totalLength", "0")),
                    completedLength=str(raw.get("completedLength", "0")),
                    downloadSpeed=str(raw.get("downloadSpeed", "0")),
                    files=files,
                    errorCode=str(raw.get("errorCode", "")),
                    errorMessage=str(raw.get("errorMessage", "")),
                ),
            )
        return results
    except TimeoutError as exc:
        raise TimeoutError("aria2c RPC timed out while querying active downloads") from exc


async def health_check() -> bool:
    """Performs a live RPC health check and restarts the daemon if needed.

    Calls ``aria2.getVersion()`` over RPC with a short timeout.  On failure,
    attempts a clean restart (``stop_daemon`` then ``start_daemon``).

    Returns:
        bool: ``True`` if the daemon is healthy or successfully restarted,
        ``False`` if the daemon is unavailable after the restart attempt.
    """

    try:
        await _json_rpc("aria2.getVersion", [], rpc_timeout=5.0)
        return True
    except (TimeoutError, aiohttp.ClientError, OSError):
        logger.warning("aria2c health check failed; attempting restart...")

    await stop_daemon()
    await start_daemon()
    return ARIA2_AVAILABLE


# ---------------------------------------------------------------------------
# Per-chat download state
# ---------------------------------------------------------------------------

type EntryStatus = Literal[
    "pending",
    "downloading",
    "complete",
    "error",
    "cancelled",
]


class DownloadEntry(TypedDict):
    """Tracks a single aria2c download within a chat."""

    gid: str
    url: str
    user_id: int
    command_message_id: int
    status: EntryStatus
    filename: str
    progress_pct: float
    speed: float
    error_msg: str
    started_at: float
    total_bytes: float
    downloaded_bytes: float
    bt_seeders: int
    bt_leechers: int
    panel_ready: bool


def filename_from_aria2(status: Aria2Status) -> str:
    """Extracts the download filename from an aria2c status response.

    Falls back to parsing the first URI when no local path is available yet.

    Args:
        status: ``Aria2Status`` dict returned by ``tell_status``.

    Returns:
        A human-readable filename string, or ``"download"`` as a fallback.
    """
    files = status.get("files")
    if isinstance(files, list) and files:
        first = files[0]
        if isinstance(first, dict):
            path = first.get("path")
            if isinstance(path, str) and path:
                return os.path.basename(path)
            uris = first.get("uris")
            if isinstance(uris, list) and uris:
                uri_entry = uris[0]
                if isinstance(uri_entry, dict):
                    uri = uri_entry.get("uri")
                    if isinstance(uri, str):
                        parsed = urllib.parse.urlparse(uri)
                        return os.path.basename(parsed.path) or "download"
    return "download"


def bt_name_from_aria2(status: Aria2Status) -> str | None:
    """Extracts the torrent name from an aria2c status response.

    Looks for the ``bittorrent.info.name`` path in the status dict.  Returns
    ``None`` when the download is not a BitTorrent transfer or when metadata
    has not been fetched yet (common for magnet links at startup).

    Args:
        status: ``Aria2Status`` dict returned by ``tell_status``.

    Returns:
        The torrent name string, or ``None`` if unavailable.
    """
    bt = status.get("bittorrent")
    if not isinstance(bt, dict):
        return None
    info = bt.get("info")
    if not isinstance(info, dict):
        return None
    name = info.get("name")
    return str(name) if isinstance(name, str) and name else None


async def filepath_from_aria2(status: Aria2Status) -> str | None:
    """Extracts and validates the absolute file path from an aria2c status response.

    Args:
        status: ``Aria2Status`` dict returned by ``tell_status``.

    Returns:
        Absolute file path string if the file exists on disk, or ``None``.
    """
    files = status.get("files")
    if isinstance(files, list) and files:
        first = files[0]
        if isinstance(first, dict):
            path = first.get("path")
            if isinstance(path, str) and path and await file_exists(path):
                return path
    return None


async def dirpath_from_aria2(status: Aria2Status) -> str | None:
    """Returns the download path for a completed torrent or HTTP download.

    For multi-file torrents (more than one entry in ``files``), returns the
    parent directory of the first file after confirming the directory exists.
    For single-file downloads, returns the file path itself (same behaviour as
    ``filepath_from_aria2``).

    Args:
        status: ``Aria2Status`` dict returned by ``tell_status``.

    Returns:
        Absolute directory path (for multi-file), absolute file path (for
        single-file), or ``None`` when the path cannot be determined.
    """
    files = status.get("files")
    if not isinstance(files, list) or not files:
        return None

    if len(files) > 1:
        first = files[0]
        if not isinstance(first, dict):
            return None
        raw_path = first.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            return None
        dir_path = os.path.dirname(raw_path)
        if dir_path and await is_dir(dir_path):
            return dir_path
        return None

    # Single-file: delegate to filepath_from_aria2.
    return await filepath_from_aria2(status)


async def cleanup_file(path: str | Path, file_logger: logging.Logger) -> None:
    """Removes a file and its aria2c sidecar from disk, logging the outcome.

    Silently succeeds when either file does not exist. The companion
    ``<path>.aria2`` control file is removed after the primary file so that
    orphaned control files are never left behind on cancellation or error.

    Args:
        path: Filesystem path to remove.
        file_logger: Logger instance for status/warning messages.

    Returns:
        None
    """
    try:
        await remove_file(path)
        file_logger.info("Cleaned up file: %s", path)
    except FileNotFoundError:
        pass
    except OSError as err:
        file_logger.warning("Failed to cleanup %s: %s", path, err)

    aria2_control = Path(path).with_suffix(Path(path).suffix + ".aria2")
    try:
        await remove_file(aria2_control)
        file_logger.info("Cleaned up aria2 control file: %s", aria2_control)
    except FileNotFoundError:
        pass
    except OSError as err:
        file_logger.warning("Failed to cleanup %s: %s", aria2_control, err)


@dataclass
class ChatDownloadState:
    """Manages all active downloads and the consolidated status message for a chat."""

    status_message: SafeMessage | None = None
    entries: dict[str, DownloadEntry] = field(default_factory=dict)
    tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_edit: float = 0.0
    # Generic task entries (uploads, ytdl) shown alongside aria2c downloads.
    generic_entries: dict[str, StatusEntry] = field(default_factory=dict)
    generic_tasks: dict[str, "GenericTaskEntry"] = field(default_factory=dict)


@dataclass
class GenericTaskEntry:
    """Tracks a cancellable non-aria2 operation rendered in the shared panel."""

    task: asyncio.Task[None]
    user_id: int
    kind: GenericOperationKind
    cancel_event: asyncio.Event | None = None


_chat_states: dict[int, ChatDownloadState] = {}

_STATUS_EDIT_INTERVAL: float = STATUS_MESSAGE_EDIT_INTERVAL_SECONDS
"""Minimum seconds between consecutive Telegram status-panel edits."""


def get_chat_state(chat_id: int) -> ChatDownloadState:
    """Returns or creates the download state for a chat.

    Args:
        chat_id: Telegram chat identifier.

    Returns:
        The ``ChatDownloadState`` for the given chat.
    """
    if chat_id not in _chat_states:
        _chat_states[chat_id] = ChatDownloadState()
    return _chat_states[chat_id]


def _entry_to_status(entry: DownloadEntry) -> StatusEntry:
    """Converts a ``DownloadEntry`` to a generic ``StatusEntry`` for panel rendering.

    Args:
        entry: aria2c download entry containing current progress data.

    Returns:
        A ``StatusEntry`` populated from the download entry fields.
    """
    started = entry["started_at"]
    elapsed = time.time() - started if started > 0 else 0.0
    total = entry["total_bytes"]
    downloaded = entry["downloaded_bytes"]
    speed = entry["speed"]
    eta = (total - downloaded) / speed if speed > 0 and total > downloaded else 0.0
    return StatusEntry(
        id=entry["gid"][:8],
        filename=entry["filename"],
        status=entry["status"],
        progress_pct=entry["progress_pct"],
        current_bytes=downloaded,
        total_bytes=total,
        speed=speed,
        eta=eta,
        elapsed=elapsed,
        error_msg=entry["error_msg"],
        bt_seeders=entry["bt_seeders"],
        bt_leechers=entry["bt_leechers"],
    )


async def refresh_status_message(
    client: Client,
    chat_id: int,
    state: ChatDownloadState,
    reply_to_message_id: int | None = None,
) -> None:
    """Rebuilds and edits the single consolidated status panel for a chat.

    Renders both aria2c download entries and generic task entries (uploads,
    ytdl) into one ``build_panel_text`` call.  Rate-limited to one Telegram
    edit per ``_STATUS_EDIT_INTERVAL`` seconds.  Creates a new message when
    the previous one is missing.

    Must be called while ``state.lock`` is held by the caller.

    Args:
        client: Active bot client.
        chat_id: Target chat identifier.
        state: Per-chat download/task state.
        reply_to_message_id: When set, the new status message is sent as a
            reply to this message ID.  Only used when creating a fresh
            status message (``state.status_message is None``).

    Returns:
        None
    """
    # Only render entries that are ready to be shown (name resolved).
    entries: list[StatusEntry] = [
        _entry_to_status(e) for e in state.entries.values() if e["panel_ready"]
    ] + list(state.generic_entries.values())

    if not entries:
        # Nothing ready to display — delete the panel if it exists, then bail.
        if state.status_message is not None:
            try:
                await state.status_message.delete()
            except Exception:
                pass
            state.status_message = None
        return

    now = time.time()
    if now - state.last_edit < _STATUS_EDIT_INTERVAL:
        return

    text = build_panel_text(entries)

    if state.status_message is not None:
        await state.status_message.edit_text(text)
    else:
        sent_message = await client.send_message(
            chat_id,
            text,
            reply_parameters=(
                ReplyParameters(message_id=reply_to_message_id)
                if reply_to_message_id is not None
                else None
            ),
        )
        state.status_message = SafeMessage(sent_message) if sent_message is not None else None
    state.last_edit = now


async def refresh_chat_status_panel(
    client: Client,
    chat_id: int,
    state: ChatDownloadState,
    *,
    force: bool = False,
    reply_to_message_id: int | None = None,
) -> None:
    """Refreshes the shared chat status panel while handling lock ownership.

    Args:
        client: Active bot client.
        chat_id: Target chat identifier.
        state: Per-chat download/task state.
        force: When ``True``, bypass the edit-rate gate for this refresh.
        reply_to_message_id: Optional message ID used when a fresh panel must
            be created.

    Returns:
        None
    """
    async with state.lock:
        if force:
            state.last_edit = 0.0
        await refresh_status_message(
            client,
            chat_id,
            state,
            reply_to_message_id=reply_to_message_id,
        )


async def replace_status_panel(
    client: Client,
    chat_id: int,
    state: ChatDownloadState,
    *,
    reply_to_message_id: int | None = None,
) -> None:
    """Deletes the current status panel, if any, and sends a fresh one.

    Args:
        client: Active bot client.
        chat_id: Target chat identifier.
        state: Per-chat download/task state.
        reply_to_message_id: Optional message ID used for the fresh panel.

    Returns:
        None
    """
    async with state.lock:
        if state.status_message is not None:
            try:
                await state.status_message.delete()
            except Exception:
                pass
            state.status_message = None
        state.last_edit = 0.0
        await refresh_status_message(
            client,
            chat_id,
            state,
            reply_to_message_id=reply_to_message_id,
        )


async def cleanup_generic_status_entry(
    client: Client,
    chat_id: int,
    state: ChatDownloadState,
    *,
    entry_id: str,
    task_id: str | None = None,
) -> None:
    """Removes a generic task entry and refreshes or deletes the panel.

    Args:
        client: Active bot client.
        chat_id: Target chat identifier.
        state: Per-chat download/task state.
        entry_id: Generic entry key to remove from the panel.
        task_id: Optional generic task key to remove from the registry.

    Returns:
        None
    """
    final_message: SafeMessage | None = None
    async with state.lock:
        if task_id is not None:
            state.generic_tasks.pop(task_id, None)
        state.generic_entries.pop(entry_id, None)
        if not state.entries and not state.generic_entries and state.status_message is not None:
            final_message = state.status_message
            state.status_message = None
        elif state.generic_entries or state.entries:
            state.last_edit = 0.0
            try:
                await refresh_status_message(client, chat_id, state)
            except Exception:
                pass
    if final_message is not None:
        try:
            await final_message.delete()
        except Exception:
            pass


async def cleanup_download_status_entry(
    client: Client,
    chat_id: int,
    state: ChatDownloadState,
    *,
    entry_id: str,
) -> None:
    """Removes a download entry and updates or retires the shared panel.

    Args:
        client: Active bot client.
        chat_id: Target chat identifier.
        state: Per-chat download/task state.
        entry_id: Download entry and task key to remove.

    Returns:
        None
    """
    final_message: SafeMessage | None = None
    async with state.lock:
        state.entries.pop(entry_id, None)
        state.tasks.pop(entry_id, None)
        if state.entries or state.generic_entries:
            state.last_edit = 0.0
            try:
                await refresh_status_message(client, chat_id, state)
            except Exception:
                pass
        elif state.status_message is not None:
            final_message = state.status_message
            state.status_message = None

    if final_message is None:
        return

    try:
        await final_message.delete()
    except (ConnectionError, asyncio.CancelledError):
        pass

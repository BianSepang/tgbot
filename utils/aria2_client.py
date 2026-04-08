"""aria2c RPC daemon lifecycle, async client, and per-chat download state."""

import asyncio
import logging
import os
import shutil
import urllib.parse
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, TypedDict, cast

import aiohttp

from core.message import SafeMessage
from utils.fileio import file_exists

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level daemon state
# ---------------------------------------------------------------------------

ARIA2_AVAILABLE: bool = False
"""Set to ``True`` after the aria2c daemon starts successfully."""

_JSONRPC_URL: str = "http://localhost:6800/jsonrpc"
_process: asyncio.subprocess.Process | None = None
_session: aiohttp.ClientSession | None = None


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


async def start_daemon() -> None:
    """Starts the aria2c RPC daemon if the binary is available.

    Looks up ``aria2c`` via ``shutil.which``.  When the binary is absent
    a warning is logged and ``ARIA2_AVAILABLE`` remains ``False``.

    The daemon listens only on localhost (``--rpc-listen-all=false``) to
    prevent network exposure.  Downloads land in the existing ``downloads/``
    directory.

    Returns:
        None
    """
    global _process, _session, ARIA2_AVAILABLE

    aria2c_bin = await asyncio.to_thread(shutil.which, "aria2c")
    if aria2c_bin is None:
        logger.warning("aria2c binary not found on PATH. /download command will be unavailable.")
        ARIA2_AVAILABLE = False
        return

    downloads_dir = os.path.join(os.getcwd(), "downloads")
    await asyncio.to_thread(os.makedirs, downloads_dir, exist_ok=True)

    try:
        _process = await asyncio.create_subprocess_exec(
            aria2c_bin,
            "--enable-rpc=true",
            "--rpc-listen-all=false",
            "--rpc-listen-port=6800",
            f"--dir={downloads_dir}",
            "--allow-overwrite=true",
            "--auto-file-renaming=true",
            "--split=8",
            "--max-connection-per-server=8",
            "--min-split-size=1048576",
            "--quiet=true",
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


async def stop_daemon() -> None:
    """Terminates the aria2c subprocess if it is running.

    Returns:
        None
    """
    global _process, _session, ARIA2_AVAILABLE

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
        return Aria2Status(
            gid=str(raw.get("gid", "")),
            status=str(raw.get("status", "")),
            totalLength=str(raw.get("totalLength", "0")),
            completedLength=str(raw.get("completedLength", "0")),
            downloadSpeed=str(raw.get("downloadSpeed", "0")),
            files=files,
            errorCode=str(raw.get("errorCode", "")),
            errorMessage=str(raw.get("errorMessage", "")),
        )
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


@dataclass
class ChatDownloadState:
    """Manages all active downloads and the consolidated status message for a chat."""

    status_message: SafeMessage | None = None
    entries: dict[str, DownloadEntry] = field(default_factory=dict)
    tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_edit: float = 0.0


_chat_states: dict[int, ChatDownloadState] = {}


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

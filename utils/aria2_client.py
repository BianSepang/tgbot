"""aria2c RPC daemon lifecycle, async client, and per-chat download state."""

import asyncio
import logging
import os
import shutil
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, TypedDict, cast

import aiohttp

from core.message import SafeMessage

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
    if _process is not None and _process.returncode is not None:
        return False
    return True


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
    global _process, _session, ARIA2_AVAILABLE  # noqa: PLW0603

    aria2c_bin = await asyncio.to_thread(shutil.which, "aria2c")
    if aria2c_bin is None:
        logger.warning(
            "aria2c binary not found on PATH. /download command will be unavailable."
        )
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
            await _json_rpc("aria2.getVersion", [], timeout=2.0)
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
    global _process, _session, ARIA2_AVAILABLE  # noqa: PLW0603

    if _session is not None:
        await _session.close()
        _session = None

    if _process is not None:
        try:
            _process.terminate()
            await asyncio.wait_for(_process.wait(), timeout=5)
        except asyncio.TimeoutError:
            _process.kill()
            try:
                await asyncio.wait_for(_process.wait(), timeout=3)
            except asyncio.TimeoutError:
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
    timeout: float = 10.0,
) -> object:
    """Sends a JSON-RPC 2.0 request to the aria2c daemon and returns the result.

    Args:
        method: aria2 JSON-RPC method name, e.g. ``"aria2.addUri"``.
        params: Positional parameters for the method.
        timeout: Request timeout in seconds.  Defaults to ``10.0``.

    Returns:
        The ``"result"`` value from the JSON-RPC response.

    Raises:
        Aria2RPCError: If the response contains a JSON-RPC ``"error"`` field.
        TimeoutError: If the request exceeds ``timeout`` seconds.
        aiohttp.ClientError: On network-level failures.
        RuntimeError: If the aiohttp session has not been initialised.
    """
    if _session is None:
        raise RuntimeError(
            "aiohttp session is not initialised; aria2c daemon may not be running"
        )

    payload: dict[str, object] = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": method,
        "params": list(params),
    }

    async with asyncio.timeout(timeout):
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
    except asyncio.TimeoutError as exc:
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
    except asyncio.TimeoutError as exc:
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
            await _json_rpc("aria2.tellStatus", [gid], timeout=5.0),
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
    except asyncio.TimeoutError as exc:
        raise TimeoutError(
            f"aria2c RPC timed out while querying status for {gid}"
        ) from exc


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
            await _json_rpc("aria2.getOption", [gid], timeout=5.0),
        )
        return raw
    except asyncio.TimeoutError as exc:
        raise TimeoutError(
            f"aria2c RPC timed out while querying options for {gid}"
        ) from exc


async def tell_active() -> list[Aria2Status]:
    """Returns status dicts for all currently active downloads.

    Returns:
        List of ``Aria2Status`` dicts.
    """
    try:
        raw_list = cast(
            list[dict[str, object]],
            await _json_rpc("aria2.tellActive", [], timeout=5.0),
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
    except asyncio.TimeoutError as exc:
        raise TimeoutError(
            "aria2c RPC timed out while querying active downloads"
        ) from exc


async def health_check() -> bool:
    """Performs a live RPC health check and restarts the daemon if needed.

    Calls ``aria2.getVersion()`` over RPC with a short timeout.  On failure,
    attempts a clean restart (``stop_daemon`` then ``start_daemon``).

    Returns:
        bool: ``True`` if the daemon is healthy or successfully restarted,
        ``False`` if the daemon is unavailable after the restart attempt.
    """

    try:
        await _json_rpc("aria2.getVersion", [], timeout=5.0)
        return True
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError):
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
    "uploading",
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
    upload_pct: float
    upload_speed: float
    upload_elapsed: float
    upload_eta: float
    upload_current_bytes: float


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


def _format_eta(speed: float, remaining: float) -> str:
    """Estimates time remaining and formats it as a human-readable string.

    Args:
        speed: Current download speed in bytes per second.
        remaining: Remaining bytes to download.

    Returns:
        Human-readable ETA string, e.g. ``"~25s"`` or ``"~2m 30s"``.
    """
    if speed <= 0 or remaining <= 0:
        return "unknown"
    eta_secs = int(remaining / speed)
    if eta_secs < 60:
        return f"~{eta_secs}s"
    if eta_secs < 3600:
        mins, secs = divmod(eta_secs, 60)
        return f"~{mins}m {secs}s"
    hours, remainder = divmod(eta_secs, 3600)
    mins = remainder // 60
    return f"~{hours}h {mins}m"


def _format_elapsed(started_at: float) -> str:
    """Formats elapsed wall-clock time since a download started.

    Args:
        started_at: ``time.time()`` timestamp when the download began.

    Returns:
        Human-readable elapsed string, or ``"—"`` if not started.
    """
    if started_at <= 0:
        return "—"
    elapsed = int(time.time() - started_at)
    if elapsed < 0:
        return "—"
    if elapsed < 60:
        return f"~{elapsed}s"
    if elapsed < 3600:
        mins, secs = divmod(elapsed, 60)
        return f"~{mins}m {secs}s"
    hours, remainder = divmod(elapsed, 3600)
    mins = remainder // 60
    return f"~{hours}h {mins}m"


def build_status_text(state: ChatDownloadState) -> str:
    """Renders a detailed multi-line block per download in a chat.

    Each entry shows GID, status, progress bar, size, speed, ETA, and
    elapsed time where applicable.

    Args:
        state: Chat download state containing entries to render.

    Returns:
        Markdown text suitable for a Telegram status message.
    """
    from utils.download_upload import build_progress_bar, format_size

    if not state.entries:
        return "📋 **Downloads** — no active downloads."

    blocks: list[str] = ["📋 **Downloads**"]
    for idx, entry in enumerate(state.entries.values(), start=1):
        status = entry["status"]
        filename = entry["filename"] or "unknown"
        display_name = filename[:40] + "…" if len(filename) > 40 else filename
        gid_short = entry["gid"][:8]

        match status:
            case "pending":
                blocks.append(
                    f"{idx}. `{display_name}`\n"
                    f"   **GID:** `{gid_short}` | **Status:** ⏳ Queued"
                )
            case "downloading":
                pct = entry["progress_pct"]
                bar = build_progress_bar(pct)
                total = entry["total_bytes"]
                downloaded = entry["downloaded_bytes"]
                speed = entry["speed"]
                remaining = total - downloaded if total > 0 else 0.0
                eta_text = _format_eta(speed, remaining)
                elapsed_text = _format_elapsed(entry["started_at"])

                size_line = (
                    f"   **Size:** {format_size(downloaded)} / {format_size(total)}"
                    if total > 0
                    else f"   **Downloaded:** {format_size(downloaded)}"
                )
                speed_text = (
                    f" | **Speed:** {format_size(speed)}/s" if speed > 0 else ""
                )

                blocks.append(
                    f"{idx}. `{display_name}`\n"
                    f"   **GID:** `{gid_short}` | **Status:** Downloading\n"
                    f"   {bar} **{pct:.1f}%**\n"
                    f"{size_line}{speed_text}\n"
                    f"   **ETA:** {eta_text} | **Elapsed:** {elapsed_text}"
                )
            case "uploading":
                up_pct = entry["upload_pct"]
                up_speed = entry["upload_speed"]
                if up_pct > 0.0 or up_speed > 0.0:
                    bar = build_progress_bar(up_pct)
                    total = entry["total_bytes"]
                    uploaded = entry["upload_current_bytes"]
                    remaining = total - uploaded if total > 0 else 0.0
                    eta_text = _format_eta(up_speed, remaining)
                    up_elapsed = entry["upload_elapsed"]
                    if up_elapsed > 0:
                        el_int = int(up_elapsed)
                        if el_int < 60:
                            el_text = f"~{el_int}s"
                        elif el_int < 3600:
                            m, s = divmod(el_int, 60)
                            el_text = f"~{m}m {s}s"
                        else:
                            h, rem = divmod(el_int, 3600)
                            m = rem // 60
                            el_text = f"~{h}h {m}m"
                    else:
                        el_text = "—"

                    size_line = (
                        f"   **Size:** {format_size(uploaded)} / {format_size(total)}"
                        if total > 0
                        else f"   **Uploaded:** {format_size(uploaded)}"
                    )
                    speed_text = (
                        f" | **Speed:** {format_size(up_speed)}/s"
                        if up_speed > 0
                        else ""
                    )

                    blocks.append(
                        f"{idx}. `{display_name}`\n"
                        f"   **GID:** `{gid_short}`"
                        f" | **Status:** 📤 Uploading\n"
                        f"   {bar} **{up_pct:.1f}%**\n"
                        f"{size_line}{speed_text}\n"
                        f"   **ETA:** {eta_text}"
                        f" | **Elapsed:** {el_text}"
                    )
                else:
                    blocks.append(
                        f"{idx}. `{display_name}`\n"
                        f"   **GID:** `{gid_short}`"
                        f" | **Status:** 📤 Uploading…"
                    )
            case "complete":
                total = entry["total_bytes"]
                elapsed_text = _format_elapsed(entry["started_at"])
                size_text = f" | **Size:** {format_size(total)}" if total > 0 else ""
                blocks.append(
                    f"{idx}. `{display_name}`\n"
                    f"   **GID:** `{gid_short}` | **Status:** ✅ Complete"
                    f"{size_text} | **Elapsed:** {elapsed_text}"
                )
            case "error":
                err = entry["error_msg"] or "unknown error"
                blocks.append(
                    f"{idx}. `{display_name}`\n   **GID:** `{gid_short}` | ❌ {err}"
                )
            case "cancelled":
                blocks.append(
                    f"{idx}. `{display_name}`\n   **GID:** `{gid_short}` | 🚫 Cancelled"
                )

    return "\n\n".join(blocks)

"""Google Drive API client utilities.

All HTTP calls use ``aiohttp`` for fully non-blocking operation.
Service-account credentials are exchanged for a short-lived Bearer token
using ``google-auth`` JWT utilities, with an in-memory cache so the token
is refreshed at most once per hour.
"""

import asyncio
import json
import mimetypes
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any, TypedDict

import aiofiles
import aiohttp

_SCOPES: list[str] = ["https://www.googleapis.com/auth/drive.file"]

# 10 MB per resumable-upload chunk — ensures regular progress callbacks
# and avoids the 100 MB default that uploads the whole file in one shot
# (which silently swallows all progress ticks).
_CHUNK_SIZE: int = 10 * 1024 * 1024

_TOKEN_URI: str = "https://oauth2.googleapis.com/token"
_GRANT_TYPE: str = "urn:ietf:params:oauth:grant-type:jwt-bearer"
_DRIVE_UPLOAD_URL: str = "https://www.googleapis.com/upload/drive/v3/files"
_DRIVE_FILES_URL: str = "https://www.googleapis.com/drive/v3/files"

# Exponential back-off delays (seconds) between retries — 5 sleeps = 6 total attempts.
_BACKOFF_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 16.0)

# Proactively refresh the Bearer token this many seconds before it expires.
_TOKEN_REFRESH_MARGIN: int = 60

# Module-level token cache — the only permitted global mutable state in this module.
_cached_token: str = ""
_token_expiry: float = 0.0
_token_lock: asyncio.Lock = asyncio.Lock()


class DriveFileResult(TypedDict):
    """Metadata returned after a successful Google Drive file upload.

    Attributes:
        id: Unique file identifier assigned by Drive.
        name: Name of the file as stored in Drive.
        webViewLink: URL for opening the file in a browser.
        size: File size in bytes as a string (Drive API returns strings).
    """

    id: str
    name: str
    webViewLink: str
    size: str


async def _get_access_token(session: aiohttp.ClientSession) -> str:
    """Returns a valid Bearer token for the configured service account.

    Checks the in-memory cache first; performs an async JWT-bearer token
    exchange only when the token is absent or within ``_TOKEN_REFRESH_MARGIN``
    seconds of expiry.  The refresh request is serialised via ``_token_lock``
    to prevent redundant concurrent exchanges on start-up.

    Args:
        session: Active ``aiohttp`` session used for the token POST request.

    Returns:
        A valid OAuth 2.0 Bearer token string.

    Raises:
        RuntimeError: When Google Drive is not configured or the token
            exchange with Google's OAuth 2.0 endpoint fails.
    """
    global _cached_token, _token_expiry  # noqa: PLW0603

    now = time.time()
    if _cached_token and now < _token_expiry - _TOKEN_REFRESH_MARGIN:
        return _cached_token

    async with _token_lock:
        # Double-check after acquiring the lock in case another coroutine
        # already refreshed the token while this one was waiting.
        now = time.time()
        if _cached_token and now < _token_expiry - _TOKEN_REFRESH_MARGIN:
            return _cached_token

        from core.config import GDRIVE_SERVICE_ACCOUNT_FILE  # noqa: PLC0415

        if GDRIVE_SERVICE_ACCOUNT_FILE is None:
            raise RuntimeError(
                "Google Drive is not configured. "
                "Set [gdrive] service_account_file in config.toml."
            )

        from google.auth import crypt as google_crypt  # type: ignore[import-untyped]
        from google.auth import jwt as google_jwt  # type: ignore[import-untyped]

        async with aiofiles.open(GDRIVE_SERVICE_ACCOUNT_FILE) as sa_fh:
            sa_info: dict[str, str] = json.loads(await sa_fh.read())

        signer: object = google_crypt.RSASigner.from_service_account_info(sa_info)
        iat = int(time.time())
        payload: dict[str, object] = {
            "iss": sa_info["client_email"],
            "sub": sa_info["client_email"],
            "scope": " ".join(_SCOPES),
            "aud": _TOKEN_URI,
            "iat": iat,
            "exp": iat + 3600,
        }
        assertion_raw: object = google_jwt.encode(signer, payload)
        assertion = (
            assertion_raw.decode()  # type: ignore[union-attr]
            if isinstance(assertion_raw, bytes)
            else str(assertion_raw)
        )

        async with session.post(
            _TOKEN_URI,
            data={"grant_type": _GRANT_TYPE, "assertion": assertion},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            if resp.status != 200:
                body = await resp.text()
                raise RuntimeError(
                    f"Token refresh failed ({resp.status}): {body[:300]}"
                )
            token_data: dict[str, str | int] = await resp.json()

        _cached_token = str(token_data["access_token"])
        _token_expiry = time.time() + int(token_data.get("expires_in", 3600))
        return _cached_token


async def _check_upload_status(
    session: aiohttp.ClientSession,
    upload_url: str,
    total_bytes: int,
) -> tuple[int, dict[str, object] | None]:
    """Queries a resumable upload session to determine its current state.

    Sends a status probe (empty ``PUT`` with ``bytes */<total>`` range) and
    parses the server response to find where the upload can safely resume.

    Args:
        session: Active ``aiohttp`` session.
        upload_url: Resumable upload session URI from the initiation step.
        total_bytes: Total expected file size in bytes.

    Returns:
        A tuple of ``(next_byte_to_send, metadata_or_None)``.  When
        ``metadata_or_None`` is not ``None`` the upload is already complete
        and its value is the Drive file metadata JSON.  Falls back to
        ``(0, None)`` on any query failure so the caller retries from the
        start of the current chunk.
    """
    try:
        async with session.put(
            upload_url,
            headers={
                "Content-Range": f"bytes */{total_bytes}",
                "Content-Length": "0",
            },
        ) as resp:
            if resp.status in (200, 201):
                meta: dict[str, object] = await resp.json()
                return total_bytes, meta
            if resp.status == 308:
                range_header = resp.headers.get("Range", "")
                if range_header.startswith("bytes=0-"):
                    last_confirmed = int(range_header.split("-", 1)[1])
                    return last_confirmed + 1, None
                return 0, None
    except Exception:  # noqa: BLE001
        pass
    return 0, None


async def _upload_chunk_with_retry(
    session: aiohttp.ClientSession,
    upload_url: str,
    chunk: bytes,
    start: int,
    total: int,
) -> dict[str, object] | None:
    """Uploads a single chunk to a Drive resumable session with exponential back-off.

    Retries up to ``len(_BACKOFF_DELAYS)`` times on transient network errors
    (``TimeoutError``, ``aiohttp.ClientError``) and 5xx / 408 HTTP responses.
    After each network failure the upload session is queried via
    ``_check_upload_status`` in case the chunk arrived despite the error.

    Args:
        session: Active ``aiohttp`` session.
        upload_url: Resumable upload session URI.
        chunk: Raw bytes for this chunk.
        start: Zero-based byte offset of the first byte in ``chunk``.
        total: Total file size in bytes (used for the ``Content-Range`` header).

    Returns:
        Drive file metadata dict when the server confirms completion (HTTP
        200/201), or ``None`` when it acknowledges the chunk and expects more
        data (HTTP 308).

    Raises:
        RuntimeError: When the server returns a non-retryable error status.
        aiohttp.ClientError: When all retry attempts are exhausted on network
            errors.
    """
    end = start + len(chunk) - 1
    last_exc: Exception | None = None

    for attempt in range(len(_BACKOFF_DELAYS) + 1):
        try:
            async with session.put(
                upload_url,
                data=chunk,
                headers={"Content-Range": f"bytes {start}-{end}/{total}"},
            ) as resp:
                if resp.status in (200, 201):
                    result: dict[str, object] = await resp.json()  # type: ignore[assignment]
                    return result
                if resp.status == 308:
                    return None
                body = await resp.text()
                if resp.status in (500, 502, 503, 504, 408):
                    raise aiohttp.ClientResponseError(
                        resp.request_info,
                        resp.history,
                        status=resp.status,
                        message=body[:200],
                    )
                raise RuntimeError(
                    f"Drive upload chunk error {resp.status}: {body[:200]}"
                )
        except (TimeoutError, aiohttp.ClientError) as exc:
            last_exc = exc
            # Query the session — the chunk may have arrived despite the error.
            _confirmed, resume_meta = await _check_upload_status(
                session, upload_url, total
            )
            if resume_meta is not None:
                # Upload completed; we just missed the 200/201 response.
                return resume_meta
            if attempt < len(_BACKOFF_DELAYS):
                await asyncio.sleep(_BACKOFF_DELAYS[attempt])
            else:
                raise

    raise last_exc or RuntimeError("Chunk upload exhausted all retries.")


async def upload_to_drive(
    file_path: str | Path,
    file_name: str,
    mime_type: str | None = None,
    folder_id: str | None = None,
    progress_callback: Callable[[int, int], Coroutine[Any, Any, None]] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> DriveFileResult:
    """Uploads a local file to Google Drive using a resumable multipart upload.

    All I/O is fully non-blocking: the file is read with ``aiofiles`` and all
    HTTP traffic uses ``aiohttp``.  Progress callbacks are dispatched as
    fire-and-forget ``asyncio`` tasks so a slow Telegram edit can never stall
    the upload loop.

    Args:
        file_path: Path to the local file to upload.
        file_name: Filename to use in Drive (may differ from the local name).
        mime_type: MIME type for the uploaded file. Auto-detected when ``None``.
        folder_id: Drive folder ID to place the file in. Falls back to
            ``GDRIVE_FOLDER_ID`` from config, then uploads to root when absent.
        progress_callback: Async callable receiving ``(bytes_uploaded, total_bytes)``
            after each chunk. Scheduled as a non-blocking fire-and-forget task.
        cancel_event: When set between chunks the upload is aborted by raising
            ``asyncio.CancelledError``.

    Returns:
        A ``DriveFileResult`` dict containing ``id``, ``name``, ``webViewLink``,
        and ``size`` fields from the Drive API response.

    Raises:
        RuntimeError: When Google Drive is not configured or the upload
            session cannot be initiated.
        aiohttp.ClientError: On unrecoverable network errors after all retries.
        OSError: When the source file cannot be read.
    """
    from core.config import GDRIVE_FOLDER_ID  # noqa: PLC0415

    resolved_path = Path(file_path)
    resolved_folder_id: str | None = folder_id or GDRIVE_FOLDER_ID

    if mime_type:
        resolved_mime = mime_type
    else:
        guessed, _ = mimetypes.guess_type(str(resolved_path))
        resolved_mime = guessed or "application/octet-stream"

    total_bytes: int = resolved_path.stat().st_size
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=120)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        token = await _get_access_token(session)

        # ── Step 1: Initiate the resumable upload session ──────────────────
        file_metadata: dict[str, object] = {"name": file_name}
        if resolved_folder_id:
            file_metadata["parents"] = [resolved_folder_id]

        async with session.post(
            _DRIVE_UPLOAD_URL,
            params={
                "uploadType": "resumable",
                "supportsAllDrives": "true",
                "fields": "id,name,webViewLink,size",
            },
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-Upload-Content-Type": resolved_mime,
                "X-Upload-Content-Length": str(total_bytes),
            },
            json=file_metadata,
        ) as init_resp:
            if init_resp.status not in (200, 201):
                body = await init_resp.text()
                raise RuntimeError(
                    f"Failed to initiate resumable upload: "
                    f"{init_resp.status} {body[:300]}"
                )
            upload_url: str = init_resp.headers["Location"]

        # ── Step 2: Upload file in chunks ───────────────────────────────────
        bytes_sent: int = 0

        async with aiofiles.open(str(resolved_path), "rb") as fh:
            while bytes_sent < total_bytes:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError("Upload cancelled by user.")

                await fh.seek(bytes_sent)
                chunk = await fh.read(_CHUNK_SIZE)
                if not chunk:
                    raise RuntimeError("Unexpected end of file during upload.")

                meta_or_none = await _upload_chunk_with_retry(
                    session, upload_url, chunk, bytes_sent, total_bytes
                )

                if meta_or_none is not None:
                    # Final chunk acknowledged by Drive — fire completion callback.
                    if progress_callback is not None:
                        asyncio.create_task(
                            progress_callback(total_bytes, total_bytes)
                        )
                    return {
                        "id": str(meta_or_none.get("id", "")),
                        "name": str(meta_or_none.get("name", file_name)),
                        "webViewLink": str(meta_or_none.get("webViewLink", "")),
                        "size": str(meta_or_none.get("size", total_bytes)),
                    }

                # 308 Resume Incomplete — advance cursor and report progress.
                bytes_sent += len(chunk)
                if progress_callback is not None:
                    asyncio.create_task(progress_callback(bytes_sent, total_bytes))

    raise RuntimeError("Upload loop completed without a final response from Drive.")


async def set_public_permission(file_id: str) -> None:
    """Grants anyone-with-the-link read access to a Drive file.

    Args:
        file_id: The Drive file identifier returned by ``upload_to_drive``.

    Returns:
        None

    Raises:
        RuntimeError: When Google Drive is not configured.
        aiohttp.ClientResponseError: On Drive API errors.
    """
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        token = await _get_access_token(session)
        async with session.post(
            f"{_DRIVE_FILES_URL}/{file_id}/permissions",
            params={"supportsAllDrives": "true", "fields": "id"},
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json={"type": "anyone", "role": "reader"},
        ) as resp:
            if resp.status not in (200, 201):
                body = await resp.text()
                raise aiohttp.ClientResponseError(
                    resp.request_info,
                    resp.history,
                    status=resp.status,
                    message=body[:300],
                )


async def get_shareable_link(file_id: str) -> str:
    """Fetches the public web-view link for a Drive file.

    Args:
        file_id: The Drive file identifier.

    Returns:
        The ``webViewLink`` URL string, or an empty string when unavailable.

    Raises:
        RuntimeError: When Google Drive is not configured.
        aiohttp.ClientResponseError: On Drive API errors.
    """
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        token = await _get_access_token(session)
        async with session.get(
            f"{_DRIVE_FILES_URL}/{file_id}",
            params={"fields": "webViewLink", "supportsAllDrives": "true"},
            headers={"Authorization": f"Bearer {token}"},
        ) as resp:
            if resp.status != 200:
                body = await resp.text()
                raise aiohttp.ClientResponseError(
                    resp.request_info,
                    resp.history,
                    status=resp.status,
                    message=body[:300],
                )
            result: dict[str, str] = await resp.json()  # type: ignore[assignment]
            return result.get("webViewLink", "")

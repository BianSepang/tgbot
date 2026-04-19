"""Google Drive API client utilities.

All HTTP calls use ``aiohttp`` for fully non-blocking operation.
The client accepts either a Google service-account JSON key or an OAuth2
authorized-user credentials JSON with a refresh token, then exchanges that
credential for a short-lived Bearer token with an in-memory cache so the
token is refreshed at most once per hour.
"""

import asyncio
import json
import mimetypes
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TypedDict

import aiohttp
from pyrogram.types import InlineKeyboardButton, InlineKeyboardButtonBuy, InlineKeyboardMarkup

from utils.download_upload import format_size
from utils.fileio import close_file, file_size, open_binary, read_text, seek_and_read

_SCOPES: list[str] = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive.metadata.readonly",
    "https://www.googleapis.com/auth/drive",
]

# 10 MB per resumable-upload chunk — ensures regular progress callbacks
# and avoids the 100 MB default that uploads the whole file in one shot
# (which silently swallows all progress ticks).
_CHUNK_SIZE: int = 10 * 1024 * 1024

_TOKEN_URI: str = "https://oauth2.googleapis.com/token"
_JWT_GRANT_TYPE: str = "urn:ietf:params:oauth:grant-type:jwt-bearer"
_REFRESH_TOKEN_GRANT_TYPE: str = "refresh_token"
_DRIVE_UPLOAD_URL: str = "https://www.googleapis.com/upload/drive/v3/files"
_DRIVE_FILES_URL: str = "https://www.googleapis.com/drive/v3/files"
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
_UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=120)

# Exponential back-off delays (seconds) between retries — 5 sleeps = 6 total attempts.
_BACKOFF_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 16.0)

# Proactively refresh the Bearer token this many seconds before it expires.
_TOKEN_REFRESH_MARGIN: int = 60

# Module-level token cache — the only permitted global mutable state in this module.
_cached_token: str = ""
_token_expiry: float = 0.0
_token_lock: asyncio.Lock = asyncio.Lock()

type ProgressCallback = Callable[[int, int], Coroutine[object, object, None]]


def _authorization_headers(access_token: str) -> dict[str, str]:
    """Builds the standard Drive Authorization header.

    Args:
        access_token: Valid OAuth 2.0 Bearer token.

    Returns:
        Header mapping containing the bearer token.
    """
    return {"Authorization": f"Bearer {access_token}"}


@asynccontextmanager
async def _authorized_session(
    *,
    client_timeout: aiohttp.ClientTimeout = _REQUEST_TIMEOUT,
) -> AsyncIterator[tuple[aiohttp.ClientSession, dict[str, str]]]:
    """Creates an ``aiohttp`` session and yields it with auth headers.

    Args:
        client_timeout: Timeout configuration for the session.

    Yields:
        Tuple of ``(session, authorization_headers)``.
    """
    async with aiohttp.ClientSession(timeout=client_timeout) as session:
        token = await _get_access_token(session)
        yield session, _authorization_headers(token)


class _LoadedCredentials(TypedDict):
    """Parsed Google Drive credentials loaded from the configured JSON file."""

    kind: str
    data: dict[str, object]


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


class DriveListItem(TypedDict):
    """Metadata for a single item returned by a Drive folder listing.

    Attributes:
        id: Unique file/folder identifier assigned by Drive.
        name: Display name of the file or folder.
        mimeType: MIME type string; use ``"application/vnd.google-apps.folder"``
            to detect folders.
        size: File size in bytes as a string, or an empty string for folders
            and Google Workspace documents that have no binary size.
        webViewLink: URL for opening the item in a browser.
    """

    id: str
    name: str
    mimeType: str
    size: str
    webViewLink: str


_DRIVE_FOLDER_MIME: str = "application/vnd.google-apps.folder"


def build_gdlist_text(
    items: list[DriveListItem],
    *,
    page_num: int,
    search: str | None,
) -> str:
    """Renders a Google Drive folder listing as Telegram Markdown text.

    Args:
        items: Drive items returned by :func:`list_drive_folder`.
        page_num: Current 1-based page number shown in the header.
        search: Active search term, or ``None`` for an unfiltered listing.

    Returns:
        Markdown-formatted listing suitable for ``message.edit_text``.
    """
    header = f"📂 **Page {page_num}**"
    if search:
        header += f' — Search: "{search}"'
    lines: list[str] = [header, ""]
    for index, item in enumerate(items, start=1):
        name = item["name"]
        link = item["webViewLink"]
        is_folder = item["mimeType"] == _DRIVE_FOLDER_MIME
        size_str = item["size"]
        icon = "📁" if is_folder else "📄"
        size_part = ""
        if size_str and not is_folder:
            try:
                size_part = f" ({format_size(float(size_str))})"
            except ValueError:
                pass
        entry = f"{icon} [{name}]({link}){size_part}" if link else f"{icon} `{name}`{size_part}"
        lines.append(f"{index}. {entry}")
    return "\n".join(lines)


def build_gdlist_keyboard(
    short_id: str,
    next_page_token: str | None,
    *,
    has_prev: bool,
    prev_token: str | None = None,
) -> InlineKeyboardMarkup | None:
    """Builds the Prev / Next inline keyboard for ``/gdlist`` pagination.

    Callback data format: ``gdlist:{direction}:{short_id}:{page_token_or_empty}``.

    Args:
        short_id: 8-character hex session identifier.
        next_page_token: Drive page token for the next page, or ``None`` when
            the current page is the last one.
        has_prev: Whether a previous page exists.
        prev_token: Drive page token needed to fetch the previous page, or
            ``None`` for the first page.

    Returns:
        :class:`~pyrogram.types.InlineKeyboardMarkup` when at least one
        navigation button is needed, otherwise ``None``.
    """
    buttons: list[InlineKeyboardButton | InlineKeyboardButtonBuy] = []
    if has_prev:
        token_str = prev_token or ""
        buttons.append(
            InlineKeyboardButton(
                "◀ Prev",
                callback_data=f"gdlist:prev:{short_id}:{token_str}",
            )
        )
    if next_page_token is not None:
        buttons.append(
            InlineKeyboardButton(
                "Next ▶",
                callback_data=f"gdlist:next:{short_id}:{next_page_token}",
            )
        )
    if not buttons:
        return None
    return InlineKeyboardMarkup([list(buttons)])


def _require_string_field(data: dict[str, object], field_name: str, label: str) -> str:
    """Returns a non-empty string field from a parsed credentials payload.

    Args:
        data: Parsed JSON object from the configured credentials file.
        field_name: Key expected to be present and populated.
        label: Human-readable credential type used in error messages.

    Returns:
        The field value as a non-empty string.

    Raises:
        RuntimeError: When the field is missing or empty.
    """
    value = data.get(field_name)
    if isinstance(value, str) and value:
        return value
    raise RuntimeError(f"{label} is missing required field '{field_name}'.")


def _is_service_account_credentials(data: dict[str, object]) -> bool:
    """Detects a Google service-account credentials payload.

    Args:
        data: Parsed credentials JSON object.

    Returns:
        ``True`` when the payload looks like a service-account key file.
    """
    credential_type = data.get("type")
    return credential_type == "service_account" or (
        isinstance(data.get("private_key"), str) and isinstance(data.get("client_email"), str)
    )


def _is_authorized_user_credentials(data: dict[str, object]) -> bool:
    """Detects a Google OAuth2 authorized-user credentials payload.

    Args:
        data: Parsed credentials JSON object.

    Returns:
        ``True`` when the payload looks like an authorized-user credentials file.
    """
    credential_type = data.get("type")
    return credential_type == "authorized_user" or (
        isinstance(data.get("refresh_token"), str)
        and isinstance(data.get("client_id"), str)
        and isinstance(data.get("client_secret"), str)
    )


async def _load_credentials() -> _LoadedCredentials:
    """Loads and classifies the configured Google Drive credentials file.

    Returns:
        A typed dict containing the credential kind and parsed JSON payload.

    Raises:
        RuntimeError: When Drive is not configured or the JSON shape is unsupported.
    """
    from core.config import GDRIVE_CREDENTIALS_FILE

    if GDRIVE_CREDENTIALS_FILE is None:
        raise RuntimeError(
            "Google Drive is not configured. Set [gdrive] credentials_file in config.toml."
        )

    loaded = json.loads(await read_text(GDRIVE_CREDENTIALS_FILE))
    if not isinstance(loaded, dict):
        raise RuntimeError("Google Drive credentials file must contain a JSON object.")

    if _is_service_account_credentials(loaded):
        return _LoadedCredentials(kind="service_account", data=loaded)

    if _is_authorized_user_credentials(loaded):
        return _LoadedCredentials(kind="authorized_user", data=loaded)

    if isinstance(loaded.get("installed"), dict) or isinstance(loaded.get("web"), dict):
        raise RuntimeError(
            "Google Drive OAuth2 client-secret files are not enough by themselves. "
            "Use an authorized-user credentials JSON that already contains a refresh_token."
        )

    raise RuntimeError(
        "Unsupported Google Drive credentials file. Use a service-account JSON key or an "
        "OAuth2 authorized-user JSON with refresh_token."
    )


async def _refresh_service_account_token(
    session: aiohttp.ClientSession,
    credentials: dict[str, object],
) -> tuple[str, int]:
    """Refreshes an access token from a service-account credentials file.

    Args:
        session: Active ``aiohttp`` session used for the token POST request.
        credentials: Parsed service-account JSON object.

    Returns:
        A tuple of ``(access_token, expires_in_seconds)``.

    Raises:
        RuntimeError: When the credentials file is malformed or token refresh fails.
    """
    from google.auth import crypt as google_crypt  # type: ignore[import-untyped]
    from google.auth import jwt as google_jwt  # type: ignore[import-untyped]

    label = "Google service-account credentials"
    client_email = _require_string_field(credentials, "client_email", label)
    token_uri = str(credentials.get("token_uri") or _TOKEN_URI)

    signer: object = google_crypt.RSASigner.from_service_account_info(credentials)
    iat = int(time.time())
    payload: dict[str, object] = {
        "iss": client_email,
        "sub": client_email,
        "scope": " ".join(_SCOPES),
        "aud": token_uri,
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
        token_uri,
        data={"grant_type": _JWT_GRANT_TYPE, "assertion": assertion},
        timeout=_REQUEST_TIMEOUT,
    ) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise RuntimeError(f"Token refresh failed ({resp.status}): {body[:300]}")
        token_data: dict[str, str | int] = await resp.json()

    return str(token_data["access_token"]), int(token_data.get("expires_in", 3600))


async def _refresh_authorized_user_token(
    session: aiohttp.ClientSession,
    credentials: dict[str, object],
) -> tuple[str, int]:
    """Refreshes an access token from OAuth2 authorized-user credentials.

    Args:
        session: Active ``aiohttp`` session used for the token POST request.
        credentials: Parsed authorized-user JSON object.

    Returns:
        A tuple of ``(access_token, expires_in_seconds)``.

    Raises:
        RuntimeError: When the credentials file is malformed or token refresh fails.
    """
    label = "Google OAuth2 credentials"
    token_uri = str(credentials.get("token_uri") or _TOKEN_URI)

    async with session.post(
        token_uri,
        data={
            "grant_type": _REFRESH_TOKEN_GRANT_TYPE,
            "client_id": _require_string_field(credentials, "client_id", label),
            "client_secret": _require_string_field(credentials, "client_secret", label),
            "refresh_token": _require_string_field(credentials, "refresh_token", label),
        },
        timeout=_REQUEST_TIMEOUT,
    ) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise RuntimeError(f"OAuth2 token refresh failed ({resp.status}): {body[:300]}")
        token_data: dict[str, str | int] = await resp.json()

    return str(token_data["access_token"]), int(token_data.get("expires_in", 3600))


async def _get_access_token(session: aiohttp.ClientSession) -> str:
    """Returns a valid Bearer token for the configured Google credentials.

    Checks the in-memory cache first; performs a token exchange only when the
    token is absent or within ``_TOKEN_REFRESH_MARGIN`` seconds of expiry. The
    refresh request is serialised via ``_token_lock`` to prevent redundant
    concurrent exchanges on start-up.

    Args:
        session: Active ``aiohttp`` session used for the token POST request.

    Returns:
        A valid OAuth 2.0 Bearer token string.

    Raises:
        RuntimeError: When Drive is not configured or token refresh fails.
    """
    global _cached_token, _token_expiry

    now = time.time()
    if _cached_token and now < _token_expiry - _TOKEN_REFRESH_MARGIN:
        return _cached_token

    async with _token_lock:
        now = time.time()
        if _cached_token and now < _token_expiry - _TOKEN_REFRESH_MARGIN:
            return _cached_token

        loaded_credentials = await _load_credentials()
        if loaded_credentials["kind"] == "service_account":
            access_token, expires_in = await _refresh_service_account_token(
                session,
                loaded_credentials["data"],
            )
        else:
            access_token, expires_in = await _refresh_authorized_user_token(
                session,
                loaded_credentials["data"],
            )

        _cached_token = access_token
        _token_expiry = time.time() + expires_in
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
    except Exception:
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
                raise RuntimeError(f"Drive upload chunk error {resp.status}: {body[:200]}")
        except (TimeoutError, aiohttp.ClientError) as exc:
            last_exc = exc
            # Query the session — the chunk may have arrived despite the error.
            _confirmed, resume_meta = await _check_upload_status(session, upload_url, total)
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
    progress_callback: ProgressCallback | None = None,
    cancel_event: asyncio.Event | None = None,
) -> DriveFileResult:
    """Uploads a local file to Google Drive using a resumable multipart upload.

    All I/O is fully non-blocking: the file is read with ``asyncio.to_thread``-backed
    helpers from ``utils.fileio`` and all HTTP traffic uses ``aiohttp``.  Progress
    callbacks are dispatched as fire-and-forget ``asyncio`` tasks so a slow Telegram
    edit can never stall the upload loop.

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
    from core.config import GDRIVE_FOLDER_ID

    resolved_path = Path(file_path)
    resolved_folder_id: str | None = folder_id or GDRIVE_FOLDER_ID

    if mime_type:
        resolved_mime = mime_type
    else:
        guessed, _ = mimetypes.guess_type(str(resolved_path))
        resolved_mime = guessed or "application/octet-stream"

    total_bytes = await file_size(resolved_path)
    async with _authorized_session(client_timeout=_UPLOAD_TIMEOUT) as (session, auth_headers):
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
                **auth_headers,
                "X-Upload-Content-Type": resolved_mime,
                "X-Upload-Content-Length": str(total_bytes),
            },
            json=file_metadata,
        ) as init_resp:
            if init_resp.status not in (200, 201):
                body = await init_resp.text()
                raise RuntimeError(
                    f"Failed to initiate resumable upload: {init_resp.status} {body[:300]}"
                )
            upload_url: str = init_resp.headers["Location"]

        # ── Step 2: Upload file in chunks ───────────────────────────────────
        bytes_sent: int = 0
        fh = await open_binary(str(resolved_path))
        try:
            while bytes_sent < total_bytes:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError("Upload cancelled by user.")

                chunk = await seek_and_read(fh, bytes_sent, _CHUNK_SIZE)
                if not chunk:
                    raise RuntimeError("Unexpected end of file during upload.")

                meta_or_none = await _upload_chunk_with_retry(
                    session, upload_url, chunk, bytes_sent, total_bytes
                )

                if meta_or_none is not None:
                    # Final chunk acknowledged by Drive — fire completion callback.
                    if progress_callback is not None:
                        asyncio.create_task(progress_callback(total_bytes, total_bytes))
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
        finally:
            await close_file(fh)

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
    async with (
        _authorized_session() as (session, auth_headers),
        session.post(
            f"{_DRIVE_FILES_URL}/{file_id}/permissions",
            params={"supportsAllDrives": "true", "fields": "id"},
            headers=auth_headers,
            json={"type": "anyone", "role": "reader"},
        ) as resp,
    ):
        if resp.status not in (200, 201):
            body = await resp.text()
            raise aiohttp.ClientResponseError(
                resp.request_info,
                resp.history,
                status=resp.status,
                message=body[:300],
            )


async def list_drive_folder(
    folder_id: str,
    search: str | None = None,
    page_token: str | None = None,
    page_size: int = 20,
) -> tuple[list[DriveListItem], str | None]:
    """Lists files and folders that are direct children of a Google Drive folder.

    Calls the Drive v3 ``files.list`` endpoint and returns one page of results
    ordered by folder-first, then natural name order.  Results are filtered to
    direct children of ``folder_id`` that are not trashed.  Providing
    ``search`` narrows the results to items whose name contains the given
    substring (Drive ``name contains`` predicate, case-insensitive).

    Single quotes in ``search`` are escaped to ``\\'`` before embedding in the
    query string to prevent Drive query injection.

    Args:
        folder_id: Drive ID of the parent folder to list.
        search: Optional substring to filter items by name.  Pass ``None``
            (default) to list all direct children.
        page_token: Continuation token from a previous call.  Pass ``None``
            (default) to start from the first page.
        page_size: Maximum number of items to return per page (1-1000).
            Defaults to 20.

    Returns:
        A ``(items, next_page_token)`` tuple where ``items`` is a list of
        :class:`DriveListItem` dicts and ``next_page_token`` is the opaque
        token for the following page, or ``None`` when the last page has been
        reached.

    Raises:
        RuntimeError: When Google Drive is not configured or the API responds
            with a non-200 status code.
    """
    if search is not None:
        escaped = search.replace("'", "\\'")
        q = f"'{folder_id}' in parents and name contains '{escaped}' and trashed = false"
    else:
        q = f"'{folder_id}' in parents and trashed = false"

    params: dict[str, str] = {
        "q": q,
        "fields": "nextPageToken,files(id,name,mimeType,size,webViewLink)",
        "pageSize": str(page_size),
        "orderBy": "folder,name_natural",
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
        "corpora": "user",
    }
    if page_token is not None:
        params["pageToken"] = page_token

    async with (
        _authorized_session() as (session, auth_headers),
        session.get(
            _DRIVE_FILES_URL,
            params=params,
            headers=auth_headers,
        ) as resp,
    ):
        if resp.status != 200:
            body = await resp.text()
            raise RuntimeError(f"Drive list failed ({resp.status}): {body[:300]}")
        data: dict[str, object] = await resp.json()

    raw_files_obj: object = data.get("files", [])
    items: list[DriveListItem] = []
    if isinstance(raw_files_obj, list):
        for entry in raw_files_obj:
            if not isinstance(entry, dict):
                continue
            items.append(
                DriveListItem(
                    id=str(entry.get("id", "")),
                    name=str(entry.get("name", "")),
                    mimeType=str(entry.get("mimeType", "")),
                    size=str(entry.get("size", "")),
                    webViewLink=str(entry.get("webViewLink", "")),
                )
            )

    next_token_obj: object = data.get("nextPageToken")
    return items, (str(next_token_obj) if isinstance(next_token_obj, str) else None)


async def create_drive_folder(
    folder_name: str,
    parent_folder_id: str | None = None,
) -> str:
    """Creates a folder on Google Drive and returns its Drive ID.

    Uses the Drive v3 ``files.create`` endpoint with
    ``mimeType = "application/vnd.google-apps.folder"``.  The folder is
    placed inside ``parent_folder_id`` when provided, otherwise it is created
    inside the ``GDRIVE_FOLDER_ID`` configured in ``config.toml``, and falls
    back to the Drive root when neither is set.

    Args:
        folder_name: Display name for the new folder.
        parent_folder_id: Drive ID of the parent folder.  Defaults to
            ``GDRIVE_FOLDER_ID`` from config when ``None``.

    Returns:
        The Drive ID string of the newly created folder.

    Raises:
        RuntimeError: When Google Drive is not configured or the API responds
            with a non-200/201 status code.
    """
    from core.config import GDRIVE_FOLDER_ID as _GDRIVE_FOLDER_ID

    resolved_parent: str | None = parent_folder_id or _GDRIVE_FOLDER_ID
    metadata: dict[str, object] = {
        "name": folder_name,
        "mimeType": "application/vnd.google-apps.folder",
    }
    if resolved_parent:
        metadata["parents"] = [resolved_parent]

    async with (
        _authorized_session() as (session, auth_headers),
        session.post(
            _DRIVE_FILES_URL,
            params={
                "supportsAllDrives": "true",
                "fields": "id",
            },
            headers=auth_headers,
            json=metadata,
        ) as resp,
    ):
        if resp.status not in (200, 201):
            body = await resp.text()
            raise RuntimeError(
                f"Failed to create Drive folder '{folder_name}': {resp.status} {body[:300]}"
            )
        result: dict[str, str] = await resp.json()  # type: ignore[assignment]
        return result["id"]


async def delete_drive_file(file_id: str) -> tuple[str, str]:
    """Fetches metadata for and then permanently deletes a Google Drive file or folder.

    Two sequential Drive API calls are made: a ``GET`` to retrieve the item's
    ``name`` and ``size`` fields (so the caller can show the user what was
    deleted), followed by a ``DELETE`` to permanently remove the item.  Both
    calls share a single ``aiohttp`` session.

    Args:
        file_id: The Drive file or folder ID to delete.

    Returns:
        A ``(name, size_str)`` tuple where ``name`` is the display name of
        the deleted item and ``size_str`` is the size in bytes as a string,
        or an empty string when no binary size is available (e.g. folders).

    Raises:
        RuntimeError: When Google Drive is not configured.
        FileNotFoundError: When no item with ``file_id`` exists in Drive
            (HTTP 404 from either the GET or the DELETE).
        PermissionError: When the configured Google credentials lack
            permission to access or delete the item (HTTP 403).
        RuntimeError: On any other non-2xx response from the Drive API.
    """
    async with _authorized_session() as (session, headers):
        # ── Step 1: Fetch metadata before deletion ──────────────────────────
        async with session.get(
            f"{_DRIVE_FILES_URL}/{file_id}",
            params={"fields": "name,size", "supportsAllDrives": "true"},
            headers=headers,
        ) as meta_resp:
            if meta_resp.status == 404:
                raise FileNotFoundError(f"No file with ID '{file_id}' found in Drive.")
            if meta_resp.status == 403:
                raise PermissionError(f"Insufficient permissions to access file '{file_id}'.")
            if meta_resp.status != 200:
                body = await meta_resp.text()
                raise RuntimeError(
                    f"Drive metadata fetch failed ({meta_resp.status}): {body[:300]}"
                )
            meta: dict[str, str] = await meta_resp.json()  # type: ignore[assignment]

        name: str = meta.get("name", "")
        size_str: str = meta.get("size", "")

        # ── Step 2: Delete the file ─────────────────────────────────────────
        async with session.delete(
            f"{_DRIVE_FILES_URL}/{file_id}",
            params={"supportsAllDrives": "true"},
            headers=headers,
        ) as del_resp:
            if del_resp.status == 404:
                raise FileNotFoundError(f"No file with ID '{file_id}' found in Drive.")
            if del_resp.status == 403:
                raise PermissionError(f"Insufficient permissions to delete file '{file_id}'.")
            if del_resp.status != 204:
                body = await del_resp.text()
                raise RuntimeError(f"Drive delete failed ({del_resp.status}): {body[:300]}")

    return name, size_str

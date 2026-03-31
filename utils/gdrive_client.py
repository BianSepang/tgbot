"""Google Drive API client utilities.

All blocking ``google-api-python-client`` calls are wrapped in
``asyncio.to_thread`` so they never block the event loop.
"""

import asyncio
import mimetypes
import os
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypedDict

# Module-level cache for the Drive service object (lazy-initialised on first use).
# This is the only permitted global mutable state in this module.
_drive_service: object | None = None

_SCOPES: list[str] = ["https://www.googleapis.com/auth/drive.file"]

# 10 MB per resumable-upload chunk — ensures regular progress callbacks
# and avoids the 100 MB default that uploads the whole file in one shot
# (which silently swallows all progress ticks).
_CHUNK_SIZE: int = 10 * 1024 * 1024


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


def _get_service() -> object:
    """Returns a cached (or newly built) Drive API service resource.

    Lazily constructs the service on first call using the service account
    credentials configured in ``core.config``.

    Returns:
        A ``googleapiclient.discovery.Resource`` for the Drive v3 API.

    Raises:
        RuntimeError: If ``GDRIVE_SERVICE_ACCOUNT_FILE`` is not set in config.
        googleapiclient.errors.HttpError: If the API build step fails.
    """
    global _drive_service  # noqa: PLW0603
    if _drive_service is None:
        from google.oauth2 import service_account  # type: ignore[import-untyped]
        from googleapiclient.discovery import build  # type: ignore[import-untyped]

        from core.config import GDRIVE_SERVICE_ACCOUNT_FILE

        if GDRIVE_SERVICE_ACCOUNT_FILE is None:
            raise RuntimeError(
                "Google Drive is not configured. "
                "Set [gdrive] service_account_file in config.toml."
            )

        creds = service_account.Credentials.from_service_account_file(
            GDRIVE_SERVICE_ACCOUNT_FILE,
            scopes=_SCOPES,
        )
        _drive_service = build("drive", "v3", credentials=creds, cache_discovery=False)

    return _drive_service


async def upload_to_drive(
    file_path: str | Path,
    file_name: str,
    mime_type: str | None = None,
    folder_id: str | None = None,
    progress_callback: Callable[[int, int], Awaitable[None]] | None = None,
    cancel_event: threading.Event | None = None,
) -> DriveFileResult:
    """Uploads a local file to Google Drive using a resumable multipart upload.

    The upload runs in a background thread to avoid blocking the event loop.
    Progress callbacks are dispatched back onto the running event loop after
    each chunk so callers can update Telegram status messages.

    Args:
        file_path: Path to the local file to upload.
        file_name: Filename to use in Drive (may differ from the local name).
        mime_type: MIME type for the uploaded file. Auto-detected when ``None``.
        folder_id: Drive folder ID to place the file in. Falls back to
            ``GDRIVE_FOLDER_ID`` from config, then uploads to root when absent.
        progress_callback: Async callable receiving ``(bytes_uploaded, total_bytes)``
            after each resumable chunk. Called on the event loop thread.
        cancel_event: When set, the upload thread raises ``RuntimeError`` after
            completing its current chunk. Pass ``threading.Event()`` for
            cancellable uploads.

    Returns:
        A ``DriveFileResult`` dict containing ``id``, ``name``, ``webViewLink``,
        and ``size`` fields from the Drive API response.

    Raises:
        RuntimeError: When Google Drive is not configured.
        googleapiclient.errors.HttpError: On Drive API errors.
        OSError: When the source file cannot be read.
    """
    from googleapiclient.http import MediaFileUpload  # type: ignore[import-untyped]

    from core.config import GDRIVE_FOLDER_ID

    resolved_path = str(file_path)
    resolved_folder_id: str | None = folder_id or GDRIVE_FOLDER_ID

    # Detect MIME type before entering the thread.
    resolved_mime: str
    if mime_type:
        resolved_mime = mime_type
    else:
        guessed, _ = mimetypes.guess_type(resolved_path)
        resolved_mime = guessed or "application/octet-stream"

    total_bytes: int = os.path.getsize(resolved_path)
    loop = asyncio.get_running_loop()

    def _sync_upload() -> DriveFileResult:
        """Performs the blocking Drive API upload and returns file metadata."""
        service = _get_service()

        media = MediaFileUpload(
            resolved_path,
            mimetype=resolved_mime,
            chunksize=_CHUNK_SIZE,
            resumable=True,
        )

        file_metadata: dict[str, object] = {"name": file_name}
        if resolved_folder_id:
            file_metadata["parents"] = [resolved_folder_id]

        # files() and create() return untyped Resource objects.
        request = service.files().create(  # type: ignore[union-attr]
            body=file_metadata,
            media_body=media,
            fields="id,name,webViewLink,size",
            supportsAllDrives=True,
        )

        response: dict[str, str] | None = None
        while response is None:
            status, response = request.next_chunk(num_retries=5)
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("Upload cancelled by user.")
            if status is not None and progress_callback is not None:
                bytes_done = int(status.resumable_progress)
                future = asyncio.run_coroutine_threadsafe(
                    progress_callback(bytes_done, total_bytes),  # type: ignore[arg-type]
                    loop,
                )
                try:
                    future.result(timeout=15)
                except Exception:  # noqa: BLE001
                    # Never let a failed progress update abort the upload.
                    pass

        return {
            "id": response.get("id", ""),
            "name": response.get("name", file_name),
            "webViewLink": response.get("webViewLink", ""),
            "size": response.get("size", str(total_bytes)),
        }

    return await asyncio.to_thread(_sync_upload)


async def set_public_permission(file_id: str) -> None:
    """Grants anyone-with-the-link read access to a Drive file.

    Args:
        file_id: The Drive file identifier returned by ``upload_to_drive``.

    Returns:
        None

    Raises:
        RuntimeError: When Google Drive is not configured.
        googleapiclient.errors.HttpError: On Drive API errors.
    """

    def _sync() -> None:
        service = _get_service()
        service.permissions().create(  # type: ignore[union-attr]
            fileId=file_id,
            body={"type": "anyone", "role": "reader"},
            fields="id",
            supportsAllDrives=True,
        ).execute()

    await asyncio.to_thread(_sync)


async def get_shareable_link(file_id: str) -> str:
    """Fetches the public web-view link for a Drive file.

    Args:
        file_id: The Drive file identifier.

    Returns:
        The ``webViewLink`` URL string, or an empty string when unavailable.

    Raises:
        RuntimeError: When Google Drive is not configured.
        googleapiclient.errors.HttpError: On Drive API errors.
    """

    def _sync() -> str:
        service = _get_service()
        result: dict[str, str] = service.files().get(  # type: ignore[union-attr]
            fileId=file_id,
            fields="webViewLink",
            supportsAllDrives=True,
        ).execute()
        return result.get("webViewLink", "")

    return await asyncio.to_thread(_sync)

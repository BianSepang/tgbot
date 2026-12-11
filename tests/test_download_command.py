"""``/download`` input-detection regression tests.

``Document.file_name`` is ``str | None`` (made explicit by Kurigram >=2.2.25
stubs). A replied document without a filename must fall through to the
usage reply instead of crashing on ``.lower()`` during input detection.
"""

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.types import Message

from core.message import SafeMessage
from plugins import download as download_module
from plugins.download import download_command
from tests.conftest import FakeClient, make_chat, make_user
from utils.aria2_client import DownloadEntry, get_chat_state

pytestmark = pytest.mark.usefixtures("clean_registries")


@pytest.fixture(autouse=True)
def _aria2_available(monkeypatch: pytest.MonkeyPatch) -> None:
    # ``download_command`` gates on aria2 availability before input
    # detection; stub it so the detection paths are what run.
    monkeypatch.setattr(download_module, "is_available", lambda: True)


def _message(
    *,
    replied_file_name: str | None = None,
    has_replied_doc: bool = True,
    attached_file_name: str | None = None,
    has_attached_doc: bool = False,
) -> tuple[SafeMessage, list[str]]:
    replies: list[str] = []

    async def _reply_text(text: str, **_kwargs: object) -> Message:
        replies.append(text)
        return cast(Message, SimpleNamespace())

    replied_raw = None
    if has_replied_doc:
        replied_raw = cast(
            Message,
            SimpleNamespace(
                document=SimpleNamespace(file_name=replied_file_name),
            ),
        )
    attached_doc = (
        SimpleNamespace(file_name=attached_file_name) if has_attached_doc else None
    )
    raw = cast(
        Message,
        SimpleNamespace(
            reply_to_message=replied_raw,
            document=attached_doc,
            command=["download"],
            from_user=make_user(111),
            chat=make_chat(-100123),
            reply_text=_reply_text,
        ),
    )
    return SafeMessage(raw), replies


@pytest.mark.asyncio
class TestDownloadInputDetection:
    async def test_replied_doc_without_file_name_shows_usage(
        self, fake_client: FakeClient
    ) -> None:
        message, replies = _message(replied_file_name=None)
        await download_command(fake_client.as_client(), message)
        assert len(replies) == 1
        assert "/download" in replies[0] and ".torrent" in replies[0]

    async def test_replied_non_torrent_doc_shows_usage(self, fake_client: FakeClient) -> None:
        message, replies = _message(replied_file_name="notes.txt")
        await download_command(fake_client.as_client(), message)
        assert len(replies) == 1
        assert "/download" in replies[0] and ".torrent" in replies[0]

    async def test_attached_doc_without_file_name_rejected(
        self, fake_client: FakeClient
    ) -> None:
        message, replies = _message(
            has_replied_doc=False,
            has_attached_doc=True,
            attached_file_name=None,
        )
        await download_command(fake_client.as_client(), message)
        assert replies == [
            "❌ **Invalid attachment.** Only `.torrent` files are supported."
        ]


class _MonitorClient:
    """Fake client recording completion/abort ``send_message`` texts."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def send_message(self, _chat_id: int, text: str, **_kwargs: object) -> Message:
        self.texts.append(text)
        return cast(Message, SimpleNamespace(id=9001))

    def as_client(self) -> Client:
        return cast(Client, self)


@pytest.mark.asyncio
class TestMonitorHtmlAbort:
    """A completed download whose content is HTML must be deleted + reported."""

    async def _run_monitor(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        *,
        chat_id: int,
        content: bytes,
        filename: str = "file.zip",
    ) -> tuple[list[str], Path, Path, int]:
        target = tmp_path / filename
        target.write_bytes(content)
        sidecar = tmp_path / (filename + ".aria2")
        sidecar.write_bytes(b"state")
        gid = "gidHTML123"
        state = get_chat_state(chat_id)
        state.entries[gid] = DownloadEntry(
            gid=gid,
            url="https://example.com/file.zip",
            user_id=111,
            command_message_id=4242,
            status="downloading",
            filename=filename,
            progress_pct=0.0,
            speed=0.0,
            error_msg="",
            started_at=0.0,
            total_bytes=0.0,
            downloaded_bytes=0.0,
            bt_seeders=0,
            bt_leechers=0,
            panel_ready=False,
        )
        status: dict[str, object] = {
            "status": "complete",
            "totalLength": str(len(content)),
            "completedLength": str(len(content)),
            "downloadSpeed": "0",
            "files": [{"path": str(target)}],
        }

        async def _tell_status(_gid: str) -> dict[str, object]:
            return status

        async def _noop(*_args: object, **_kwargs: object) -> None:
            return None

        refresh_calls = 0

        async def _counting_refresh(*_args: object, **_kwargs: object) -> None:
            nonlocal refresh_calls
            refresh_calls += 1

        monkeypatch.setattr(download_module, "tell_status", _tell_status)
        monkeypatch.setattr(download_module, "refresh_status_message", _counting_refresh)
        monkeypatch.setattr(download_module, "cleanup_download_status_entry", _noop)

        client = _MonitorClient()
        await download_module._monitor_download(client.as_client(), chat_id, gid)
        return client.texts, target, sidecar, refresh_calls

    async def test_html_download_deleted_and_user_notified(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        texts, target, sidecar, refresh_calls = await self._run_monitor(
            monkeypatch,
            tmp_path,
            chat_id=555777001,
            content=b"<!DOCTYPE html><html><body>challenge</body></html>",
        )
        assert not target.exists()
        assert not sidecar.exists()
        assert len(texts) == 1
        assert "Download aborted" in texts[0]
        assert "HTML page" in texts[0]
        # No panel flash: the abort path must not refresh the status panel.
        assert refresh_calls == 0

    async def test_real_file_kept_with_completion_message(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        texts, target, _sidecar, _refresh_calls = await self._run_monitor(
            monkeypatch,
            tmp_path,
            chat_id=555777002,
            content=b"PK\x03\x04fake-zip-payload",
        )
        assert target.exists()
        assert len(texts) == 1
        assert "**Downloaded:**" in texts[0]

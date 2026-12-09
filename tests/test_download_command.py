"""``/download`` input-detection regression tests.

``Document.file_name`` is ``str | None`` (made explicit by Kurigram >=2.2.25
stubs). A replied document without a filename must fall through to the
usage reply instead of crashing on ``.lower()`` during input detection.
"""

from types import SimpleNamespace
from typing import cast

import pytest
from pyrogram.types import Message

from core.message import SafeMessage
from plugins import download as download_module
from plugins.download import download_command
from tests.conftest import FakeClient, make_chat, make_user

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

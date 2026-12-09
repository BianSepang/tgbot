"""SafeMessage/SafeCallbackQuery proxy tests (``core.message``).

Pins flag/arg token parsing (dash tokens stripped from ``args``, lower-cased
in ``flags``) and the FloodWait retry-once / RPCError-swallow contract
(AGENTS.md invariant 11). ``asyncio.sleep`` is stubbed so FloodWait values
never actually delay the suite.
"""

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import cast

import pytest
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import CallbackQuery, Message

from core.message import SafeCallbackQuery, SafeMessage
from tests.conftest import make_chat, make_message, make_user


def _fake_message(**overrides: object) -> Message:
    """Message fake with async methods replaced by test doubles."""
    base: dict[str, object] = {
        "id": 7,
        "chat": make_chat(-100555),
        "from_user": make_user(111),
        "text": "hello",
        "command": ["start"],
        "document": None,
        "video": None,
        "audio": None,
        "voice": None,
        "animation": None,
        "photo": None,
        "video_note": None,
        "reply_to_message": None,
        "reply_to_message_id": None,
    }
    base.update(overrides)
    return cast(Message, SimpleNamespace(**base))


def _fake_callback_query(**overrides: object) -> CallbackQuery:
    base: dict[str, object] = {
        "from_user": make_user(111),
        "data": b"payload",
        "matches": [],
        "message": make_message(message_id=9),
    }
    base.update(overrides)
    return cast(CallbackQuery, SimpleNamespace(**base))


@pytest.fixture(autouse=True)
def _instant_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)


class TestSafeMessageParsing:
    def test_flags_are_lowercased_dash_tokens(self) -> None:
        msg = SafeMessage(_fake_message(command=["upload", "-GD", "-tg", "file"]))
        assert msg.flags == frozenset({"gd", "tg"})

    def test_args_strip_all_flag_tokens(self) -> None:
        msg = SafeMessage(_fake_message(command=["upload", "-gd", "a.txt", "-tg", "b.txt"]))
        assert msg.args == ["a.txt", "b.txt"]

    def test_bare_dash_is_not_a_flag(self) -> None:
        msg = SafeMessage(_fake_message(command=["cmd", "-", "x"]))
        assert msg.flags == frozenset()
        assert msg.args == ["-", "x"]

    def test_command_tokens_preserved_verbatim(self) -> None:
        msg = SafeMessage(_fake_message(command=["zip", "a b", "-psecret"]))
        assert msg.command == ["zip", "a b", "-psecret"]

    def test_missing_command_defaults_to_empty(self) -> None:
        msg = SafeMessage(_fake_message(command=None))
        assert msg.command == []
        assert msg.args == []
        assert msg.flags == frozenset()

    def test_typed_properties_delegate(self) -> None:
        msg = SafeMessage(_fake_message(text="hi"))
        assert msg.id == 7
        assert msg.chat_id == -100555
        assert msg.chat.id == -100555
        assert msg.from_user is not None and msg.from_user.id == 111
        assert msg.text == "hi"

    def test_unknown_attributes_delegate(self) -> None:
        msg = SafeMessage(_fake_message(custom_marker="sentinel"))
        assert msg.custom_marker == "sentinel"  # pyright: ignore[reportAttributeAccessIssue]

    def test_reply_to_message_wrapped_or_none(self) -> None:
        inner = _fake_message(id=3)
        msg = SafeMessage(_fake_message(reply_to_message=inner))
        reply = msg.reply_to_message
        assert isinstance(reply, SafeMessage)
        assert reply.id == 3
        assert SafeMessage(_fake_message(reply_to_message=None)).reply_to_message is None


@pytest.mark.asyncio
class TestSafeMessageFloodWait:
    async def test_edit_text_success_calls_once(self) -> None:
        calls: list[str] = []

        async def _edit(text: str, **_kw: object) -> None:
            calls.append(text)

        msg = SafeMessage(_fake_message(edit_text=_edit))
        await msg.edit_text("done")
        assert calls == ["done"]

    async def test_edit_text_retries_once_after_floodwait(self) -> None:
        attempts = 0

        async def _flaky(text: str, **_kw: object) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise FloodWait(value=1)

        msg = SafeMessage(_fake_message(edit_text=_flaky))
        await msg.edit_text("done")
        assert attempts == 2

    async def test_edit_text_swallows_rpc_error(self) -> None:
        async def _broken(text: str, **_kw: object) -> None:
            raise RPCError()

        msg = SafeMessage(_fake_message(edit_text=_broken))
        await msg.edit_text("done")  # must not raise

    async def test_edit_text_swallows_rpc_error_on_retry(self) -> None:
        attempts = 0

        async def _flaky(text: str, **_kw: object) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise FloodWait(value=1)
            raise RPCError()

        msg = SafeMessage(_fake_message(edit_text=_flaky))
        await msg.edit_text("done")  # must not raise
        assert attempts == 2

    async def test_delete_retries_once_after_floodwait(self) -> None:
        attempts = 0

        async def _flaky_delete(**_kw: object) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise FloodWait(value=1)

        msg = SafeMessage(_fake_message(delete=_flaky_delete))
        await msg.delete()
        assert attempts == 2

    async def test_reply_text_returns_safe_wrapper(self) -> None:
        sent = make_message(message_id=42)

        async def _reply(text: str, **_kw: object) -> Message:
            _ = text
            return sent

        msg = SafeMessage(_fake_message(reply_text=_reply))
        result = await msg.reply_text("hi")
        assert isinstance(result, SafeMessage)
        assert result.id == 42

    async def test_download_returns_string_or_none(self) -> None:
        async def _download_str(**_kw: object) -> str:
            return "/tmp/file.bin"

        async def _download_none(**_kw: object) -> None:
            return None

        msg = SafeMessage(_fake_message(download=_download_str))
        assert await msg.download() == "/tmp/file.bin"
        msg_none = SafeMessage(_fake_message(download=_download_none))
        assert await msg_none.download() is None


@pytest.mark.asyncio
class TestSafeCallbackQuery:
    async def test_properties_delegate_and_message_wraps(self) -> None:
        query = SafeCallbackQuery(_fake_callback_query())
        assert query.data == b"payload"
        assert query.matches == []
        assert query.from_user is not None and query.from_user.id == 111
        assert isinstance(query.message, SafeMessage)
        assert query.message.id == 9

    @pytest.mark.parametrize(
        "method_name",
        ["edit_message_text", "answer"],
    )
    async def test_floodwait_retry_once(self, method_name: str) -> None:
        attempts = 0

        async def _flaky(*_args: object, **_kw: object) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise FloodWait(value=1)

        query_obj = _fake_callback_query(**{method_name: _flaky})
        query = SafeCallbackQuery(query_obj)
        method: Callable[..., Awaitable[None]] = getattr(query, method_name)
        await method("text")
        assert attempts == 2

    @pytest.mark.parametrize("method_name", ["edit_message_text", "answer"])
    async def test_rpc_error_swallowed(self, method_name: str) -> None:
        async def _broken(*_args: object, **_kw: object) -> None:
            raise RPCError()

        query = SafeCallbackQuery(_fake_callback_query(**{method_name: _broken}))
        method: Callable[..., Awaitable[None]] = getattr(query, method_name)
        await method("text")  # must not raise

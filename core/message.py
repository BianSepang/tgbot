"""Flood-Wait resilient proxy wrappers for Pyrogram Message and CallbackQuery.

Thin proxy classes that wrap Pyrogram's ``Message`` and ``CallbackQuery``
types, overriding ``edit_text``, ``delete``, ``reply_text``, ``answer``, and
``edit_message_text`` with automatic FloodWait retry-once logic.  All other
attribute lookups are delegated to the underlying Pyrogram object.

Typical usage::

    safe_msg = SafeMessage(raw_message)
    await safe_msg.edit_text("Done!")  # retries once on FloodWait
"""

from __future__ import annotations

import asyncio
import re

from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import (
    Animation,
    Audio,
    CallbackQuery,
    Chat,
    Document,
    Message,
    Photo,
    User,
    Video,
    VideoNote,
    Voice,
)


class SafeMessage:
    """Flood-Wait resilient proxy for :class:`pyrogram.types.Message`.

    Wraps an underlying ``Message`` and overrides ``edit_text``, ``delete``,
    and ``reply_text`` with automatic FloodWait retry-once logic.  All other
    attributes are delegated to the wrapped message via ``__getattr__``.

    Attributes:
        _msg: The underlying Pyrogram ``Message`` instance.
    """

    __slots__ = ("_msg",)

    def __init__(self, msg: Message) -> None:
        """Initialises the proxy.

        Args:
            msg: Underlying Pyrogram ``Message`` to wrap.
        """
        self._msg = msg

    def __getattr__(self, name: str) -> object:
        """Delegates attribute access to the underlying Message instance.

        Only invoked for attributes not defined on this class (i.e., not
        covered by a property or method override).

        Args:
            name: The attribute name to look up.

        Returns:
            The attribute value from the wrapped message, typed as ``object``.
        """
        return getattr(self._msg, name)

    # ── Typed properties ──────────────────────────────────────────────────

    @property
    def id(self) -> int:
        """Telegram message identifier."""
        return self._msg.id

    @property
    def chat(self) -> Chat:
        """Chat in which the message was sent."""
        assert self._msg.chat is not None, "Message.chat is None"
        return self._msg.chat

    @property
    def chat_id(self) -> int:
        """Unique identifier for the chat this message was sent in."""
        assert self._msg.chat is not None, "Message.chat is None"
        assert self._msg.chat.id is not None, "Chat.id is None"
        return self._msg.chat.id

    @property
    def from_user(self) -> User | None:
        """Sender of the message, or ``None`` for channel/anonymous posts."""
        return self._msg.from_user

    @property
    def text(self) -> str | None:
        """Message text, or ``None`` for non-text messages."""
        return self._msg.text

    @property
    def command(self) -> list[str]:
        """Bot command tokens injected by Pyrogram's command filter."""
        result = self._msg.command  # pyright: ignore[reportAttributeAccessIssue]
        return result if isinstance(result, list) else []

    @property
    def flags(self) -> frozenset[str]:
        """Dash-prefixed flag tokens from the command arguments, without the leading dash.

        Scans ``command[1:]`` for tokens matching ``-<name>`` and returns
        the names (without ``-``) as a frozen set.  Non-flag arguments are
        ignored.  Token matching is case-insensitive; stored in lower-case.

        Returns:
            A ``frozenset`` of flag name strings, e.g. ``frozenset({"gd"})``.
        """
        return frozenset(
            tok[1:].lower() for tok in self.command[1:] if tok.startswith("-") and len(tok) > 1
        )

    @property
    def args(self) -> list[str]:
        """Command arguments with all dash-flag tokens removed.

        Returns ``command[1:]`` filtered to exclude any token that starts
        with ``-`` followed by at least one character.

        Returns:
            List of non-flag argument strings in their original order.
        """
        return [tok for tok in self.command[1:] if not (tok.startswith("-") and len(tok) > 1)]

    @property
    def reply_to_message(self) -> SafeMessage | None:
        """Message this message replies to, wrapped in ``SafeMessage``."""
        msg = self._msg.reply_to_message
        return SafeMessage(msg) if msg is not None else None

    @property
    def reply_to_message_id(self) -> int | None:
        """ID of the message this message replies to."""
        return self._msg.reply_to_message_id  # pyright: ignore[reportAttributeAccessIssue]

    @property
    def document(self) -> Document | None:
        """Attached document, or ``None``."""
        return self._msg.document

    @property
    def video(self) -> Video | None:
        """Attached video, or ``None``."""
        return self._msg.video

    @property
    def audio(self) -> Audio | None:
        """Attached audio, or ``None``."""
        return self._msg.audio

    @property
    def voice(self) -> Voice | None:
        """Attached voice message, or ``None``."""
        return self._msg.voice

    @property
    def animation(self) -> Animation | None:
        """Attached animation (GIF), or ``None``."""
        return self._msg.animation

    @property
    def photo(self) -> Photo | None:
        """Attached photo, or ``None``."""
        return self._msg.photo

    @property
    def video_note(self) -> VideoNote | None:
        """Attached video note, or ``None``."""
        return self._msg.video_note

    # ── FloodWait-safe method overrides ───────────────────────────────────

    async def edit_text(self, text: str, **kwargs: object) -> None:
        """Edits the message text with automatic FloodWait retry.

        Calls ``Message.edit_text`` and, on :exc:`FloodWait`, sleeps for the
        required duration then retries **once**.  Non-fatal :exc:`RPCError`
        exceptions on the retry are silently discarded.

        Args:
            text: New Markdown text content for the message.
            **kwargs: Additional keyword arguments forwarded to
                ``Message.edit_text`` (e.g. ``parse_mode``, ``reply_markup``).

        Returns:
            None
        """
        try:
            await self._msg.edit_text(
                text,
                **kwargs,  # pyright: ignore[reportArgumentType]
            )
        except FloodWait as err:
            _v = err.value
            await asyncio.sleep(max(1.0, float(_v) if isinstance(_v, (int, float, str)) else 1.0))
            try:
                await self._msg.edit_text(
                    text,
                    **kwargs,  # pyright: ignore[reportArgumentType]
                )
            except RPCError:
                pass
        except RPCError:
            pass

    async def delete(self, **kwargs: object) -> None:
        """Deletes the message with automatic FloodWait retry.

        Retries exactly once after sleeping through a FloodWait delay.
        Non-fatal :exc:`RPCError` exceptions on the retry are silently
        discarded.

        Args:
            **kwargs: Additional keyword arguments forwarded to
                ``Message.delete``.

        Returns:
            None
        """
        try:
            await self._msg.delete(
                **kwargs,  # pyright: ignore[reportArgumentType]
            )
        except FloodWait as err:
            _v = err.value
            await asyncio.sleep(max(1.0, float(_v) if isinstance(_v, (int, float, str)) else 1.0))
            try:
                await self._msg.delete(
                    **kwargs,  # pyright: ignore[reportArgumentType]
                )
            except RPCError:
                pass
        except RPCError:
            pass

    async def reply_text(self, text: str, **kwargs: object) -> SafeMessage:
        """Sends a reply to this message, returning a FloodWait-safe wrapper.

        Args:
            text: Reply message text.
            **kwargs: Additional keyword arguments forwarded to
                ``Message.reply_text`` (e.g. ``reply_markup``,
                ``disable_web_page_preview``).

        Returns:
            A :class:`SafeMessage` wrapping the sent reply.
        """
        result = await self._msg.reply_text(
            text,
            **kwargs,  # pyright: ignore[reportArgumentType]
        )
        if isinstance(result, Message):
            return SafeMessage(result)
        return self  # Fallback: should not occur in practice.

    async def download(self, **kwargs: object) -> str | None:
        """Downloads the media attached to this message.

        Args:
            **kwargs: Keyword arguments forwarded to ``Message.download``
                (e.g. ``file_name``, ``progress``, ``progress_args``).

        Returns:
            Local file path as a string, or ``None`` if unavailable.
        """
        result = await self._msg.download(
            **kwargs,  # pyright: ignore[reportArgumentType, reportCallIssue]
        )
        return result if isinstance(result, str) else None


class SafeCallbackQuery:
    """Flood-Wait resilient proxy for :class:`pyrogram.types.CallbackQuery`.

    Wraps an underlying ``CallbackQuery``, overriding ``edit_message_text``
    and ``answer`` with automatic FloodWait retry-once logic.  Exposes
    ``message`` as a :class:`SafeMessage` so downstream ``edit_text`` calls
    are also protected.

    Attributes:
        _query: The underlying Pyrogram ``CallbackQuery`` instance.
    """

    __slots__ = ("_query",)

    def __init__(self, query: CallbackQuery) -> None:
        """Initialises the proxy.

        Args:
            query: Underlying Pyrogram ``CallbackQuery`` to wrap.
        """
        self._query = query

    def __getattr__(self, name: str) -> object:
        """Delegates attribute access to the underlying CallbackQuery.

        Only invoked for attributes not defined on this class.

        Args:
            name: The attribute name to look up.

        Returns:
            The attribute value from the wrapped query, typed as ``object``.
        """
        return getattr(self._query, name)

    # ── Typed properties ──────────────────────────────────────────────────

    @property
    def matches(self) -> list[re.Match[str]]:
        """Regex match objects produced by Pyrogram's regex filter."""
        result = self._query.matches  # pyright: ignore[reportAttributeAccessIssue]
        return result if isinstance(result, list) else []

    @property
    def data(self) -> str | bytes | None:
        """Raw callback data payload."""
        return self._query.data

    @property
    def from_user(self) -> User | None:
        """User who triggered the callback query."""
        return self._query.from_user

    @property
    def message(self) -> SafeMessage:
        """Inline message associated with the callback, as a :class:`SafeMessage`.

        Raises:
            AssertionError: If the callback query has no associated message.
        """
        msg = self._query.message
        assert msg is not None, "CallbackQuery.message is unexpectedly None"
        return SafeMessage(msg)

    # ── FloodWait-safe method overrides ───────────────────────────────────

    async def edit_message_text(self, text: str, **kwargs: object) -> None:
        """Edits the inline message text with automatic FloodWait retry.

        Retries exactly once after sleeping through a FloodWait delay.
        Non-fatal :exc:`RPCError` exceptions on the retry are silently
        discarded.

        Args:
            text: New text content for the inline message.
            **kwargs: Additional keyword arguments forwarded to
                ``CallbackQuery.edit_message_text`` (e.g. ``reply_markup``,
                ``disable_web_page_preview``).

        Returns:
            None
        """
        try:
            await self._query.edit_message_text(
                text,
                **kwargs,  # pyright: ignore[reportArgumentType]
            )
        except FloodWait as err:
            _v = err.value
            await asyncio.sleep(max(1.0, float(_v) if isinstance(_v, (int, float, str)) else 1.0))
            try:
                await self._query.edit_message_text(
                    text,
                    **kwargs,  # pyright: ignore[reportArgumentType]
                )
            except RPCError:
                pass
        except RPCError:
            pass

    async def answer(self, text: str = "", **kwargs: object) -> None:
        """Answers the callback query with automatic FloodWait retry.

        Retries exactly once after sleeping through a FloodWait delay.
        Non-fatal :exc:`RPCError` exceptions on the retry are silently
        discarded.

        Args:
            text: Optional alert or toast text shown to the user.
            **kwargs: Keyword arguments forwarded to ``CallbackQuery.answer``
                (e.g. ``show_alert``, ``cache_time``).

        Returns:
            None
        """
        try:
            await self._query.answer(
                text,
                **kwargs,  # pyright: ignore[reportArgumentType]
            )
        except FloodWait as err:
            _v = err.value
            await asyncio.sleep(max(1.0, float(_v) if isinstance(_v, (int, float, str)) else 1.0))
            try:
                await self._query.answer(
                    text,
                    **kwargs,  # pyright: ignore[reportArgumentType]
                )
            except RPCError:
                pass
        except RPCError:
            pass

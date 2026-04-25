"""Custom command handler registry that unifies help registration and handler binding.

This module replaces Pyrogram's smart-plugin auto-discovery.  Importing a plugin
module causes its ``@command`` and ``@on_callback_query`` decorators to fire,
queuing handlers in ``_pending_handlers``.  Once all plugin modules have been
imported, ``register_handlers(client)`` flushes the queue onto the live client.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pyrogram import filters
from pyrogram.client import Client
from pyrogram.filters import Filter
from pyrogram.handlers.callback_query_handler import CallbackQueryHandler
from pyrogram.handlers.message_handler import MessageHandler
from pyrogram.types import CallbackQuery, Message

from core.filters import base_access_filter, enabled_filter
from core.message import SafeCallbackQuery, SafeMessage
from utils.help_registry import register_command

logger = logging.getLogger(__name__)


@dataclass
class _PendingMessageHandler:
    """Stores a queued message handler pending client registration.

    Attributes:
        func: Async handler coroutine accepting a client and safe message.
        handler_filter: Composed Pyrogram filter for this handler.
    """

    func: Callable[[Client, SafeMessage], Awaitable[None]]
    handler_filter: Filter


@dataclass
class _PendingCallbackHandler:
    """Stores a queued callback query handler pending client registration.

    Attributes:
        func: Async handler coroutine accepting a client and safe callback query.
        handler_filter: Composed Pyrogram filter for this handler.
    """

    func: Callable[[Client, SafeCallbackQuery], Awaitable[None]]
    handler_filter: Filter


# Handlers queued during module-level plugin imports, before the Client is available.
_pending_handlers: list[_PendingMessageHandler | _PendingCallbackHandler] = []


def command(
    name: str,
    *,
    category: str,
    description: str,
    plugin: str,
    usage: str = "",
    aliases: list[str] | None = None,
    extra_filters: Filter | None = None,
) -> Callable[
    [Callable[[Client, SafeMessage], Awaitable[None]]],
    Callable[[Client, SafeMessage], Awaitable[None]],
]:
    """Decorator that registers a command in the help registry and queues its handler.

    Replaces the two-step pattern of calling ``register_command()`` followed by
    ``@Client.on_message(filters.command(...) & ...)`` with a single declaration.
    ``enabled_filter`` is always composed in automatically.  Use ``extra_filters``
    to further restrict access (e.g. pass ``admin_filter`` to limit to admins).

    The actual Pyrogram handler is not created until ``register_handlers()`` is
    called at startup; this allows plugin modules to be imported before the
    ``Client`` instance exists.

    Args:
        name: Command name without the slash prefix (e.g. ``"start"``).
        category: Help-menu category label (e.g. ``"General"``).
        description: Human-readable description shown in ``/help``.
        plugin: Plugin key used for enable/disable (e.g. ``"general"``).
        usage: Short usage hint string (e.g. ``"<url>"``). Empty string if none.
        aliases: Alternative command names that also trigger this handler.
        extra_filters: Additional Pyrogram filter AND-composed after the
            command and enabled filters (e.g. ``admin_filter``).

    Returns:
        The original handler function, unmodified.
    """

    def decorator(
        func: Callable[[Client, SafeMessage], Awaitable[None]],
    ) -> Callable[[Client, SafeMessage], Awaitable[None]]:
        register_command(
            category,
            name,
            description,
            plugin=plugin,
            usage=usage,
            aliases=aliases,
        )

        cmd_filter: Filter = (
            filters.command(name) if not aliases else filters.command([name, *aliases])  # pyright: ignore[reportArgumentType]
        )
        composed: Filter = cmd_filter & enabled_filter(name, plugin) & base_access_filter
        if extra_filters is not None:
            composed = composed & extra_filters

        _pending_handlers.append(
            _PendingMessageHandler(func=func, handler_filter=composed),
        )
        return func

    return decorator


def on_callback_query(
    pattern: str,
    *,
    extra_filters: Filter | None = None,
) -> Callable[
    [Callable[[Client, SafeCallbackQuery], Awaitable[None]]],
    Callable[[Client, SafeCallbackQuery], Awaitable[None]],
]:
    """Decorator that queues a callback query handler for later client registration.

    Args:
        pattern: Regular expression string matched against the callback data.
        extra_filters: Additional Pyrogram filter AND-composed with the regex filter.

    Returns:
        The original handler function, unmodified.
    """

    def decorator(
        func: Callable[[Client, SafeCallbackQuery], Awaitable[None]],
    ) -> Callable[[Client, SafeCallbackQuery], Awaitable[None]]:
        composed: Filter = filters.regex(pattern) & base_access_filter
        if extra_filters is not None:
            composed = composed & extra_filters

        _pending_handlers.append(
            _PendingCallbackHandler(func=func, handler_filter=composed),
        )
        return func

    return decorator


def _make_msg_handler(
    fn: Callable[[Client, SafeMessage], Awaitable[None]],
) -> Callable[[Client, Message], Awaitable[None]]:
    """Wraps a SafeMessage handler into a raw Pyrogram message handler.

    Args:
        fn: Handler that expects a :class:`SafeMessage`.

    Returns:
        A coroutine function compatible with :class:`pyrogram.handlers.MessageHandler`.
    """

    async def _wrapped(client: Client, message: Message) -> None:
        await fn(client, SafeMessage(message))

    return _wrapped


def _make_cq_handler(
    fn: Callable[[Client, SafeCallbackQuery], Awaitable[None]],
) -> Callable[[Client, CallbackQuery], Awaitable[None]]:
    """Wraps a SafeCallbackQuery handler into a raw Pyrogram callback handler.

    Args:
        fn: Handler that expects a :class:`SafeCallbackQuery`.

    Returns:
        A coroutine function compatible with
        :class:`pyrogram.handlers.CallbackQueryHandler`.
    """

    async def _wrapped(client: Client, query: CallbackQuery) -> None:
        await fn(client, SafeCallbackQuery(query))

    return _wrapped


def register_handlers(client: Client) -> None:
    """Binds all queued handlers to the given Pyrogram client instance.

    Must be called once at startup after all plugin modules have been imported
    and before ``client.run()`` or ``client.start()``.

    Args:
        client: Pyrogram ``Client`` instance to register handlers on.

    Returns:
        None
    """
    if not _pending_handlers:
        logger.warning("register_handlers called with an empty handler queue; nothing to register.")
        return
    for entry in _pending_handlers:
        match entry:
            case _PendingMessageHandler(func=func, handler_filter=handler_filter):
                client.add_handler(  # pyright: ignore[reportArgumentType]
                    MessageHandler(  # pyright: ignore[reportArgumentType]
                        _make_msg_handler(func), handler_filter
                    ),
                )
            case _PendingCallbackHandler(func=func, handler_filter=handler_filter):
                client.add_handler(  # pyright: ignore[reportArgumentType]
                    CallbackQueryHandler(  # pyright: ignore[reportArgumentType]
                        _make_cq_handler(func), handler_filter
                    ),
                )
    _pending_handlers.clear()

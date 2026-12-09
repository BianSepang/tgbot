"""Help-registry and deferred handler-queue tests.

Covers AGENTS.md invariants 1-2: ``@command`` registers help metadata and
queues (not binds) a handler; ``register_handlers`` flushes the queue onto
the client exactly once and wraps handlers in ``SafeMessage`` /
``SafeCallbackQuery``.
"""

import logging
from collections.abc import Awaitable, Callable

import pytest
from pyrogram.client import Client
from pyrogram.handlers.callback_query_handler import CallbackQueryHandler
from pyrogram.handlers.message_handler import MessageHandler
from pyrogram.types import CallbackQuery, Message

import core.handler as handler_module
from core.handler import (
    _PendingCallbackHandler,
    _PendingMessageHandler,
    command,
    on_callback_query,
    register_handlers,
)
from core.message import SafeCallbackQuery, SafeMessage
from tests.conftest import FakeClient, make_callback_query, make_message
from utils.help_registry import (
    COMMAND_PLUGIN_MAP,
    HELP_REGISTRY,
    PLUGIN_COMMANDS_MAP,
    register_command,
)

pytestmark = pytest.mark.usefixtures("clean_registries")

Handler = Callable[[Client, SafeMessage], Awaitable[None]]
CallbackHandler = Callable[[Client, SafeCallbackQuery], Awaitable[None]]


def _make_handler() -> tuple[Handler, list[SafeMessage]]:
    seen: list[SafeMessage] = []

    async def _handler(_client: Client, message: SafeMessage) -> None:
        seen.append(message)

    return _handler, seen


def _make_callback_handler() -> tuple[CallbackHandler, list[SafeCallbackQuery]]:
    seen: list[SafeCallbackQuery] = []

    async def _handler(_client: Client, query: SafeCallbackQuery) -> None:
        seen.append(query)

    return _handler, seen


class TestRegisterCommand:
    def test_populates_all_registries(self) -> None:
        register_command(
            "General", "ping", "Replies pong.", plugin="general", usage="", aliases=["p"]
        )
        entry = HELP_REGISTRY["General"][0]
        assert entry["command"] == "ping"
        assert entry["description"] == "Replies pong."
        assert entry["plugin"] == "general"
        assert entry["aliases"] == ["p"]
        assert COMMAND_PLUGIN_MAP["ping"] == "general"
        assert COMMAND_PLUGIN_MAP["p"] == "general"
        # Only the primary name lands in the plugin's own command list.
        assert PLUGIN_COMMANDS_MAP["general"] == ["ping"]

    def test_aliases_default_to_empty_list(self) -> None:
        register_command("Admin", "eval", "Debug.", plugin="debug")
        assert HELP_REGISTRY["Admin"][0]["aliases"] == []

    def test_categories_group_entries(self) -> None:
        register_command("General", "ping", "x", plugin="general")
        register_command("Admin", "eval", "x", plugin="debug")
        assert set(HELP_REGISTRY) == {"General", "Admin"}


class TestCommandDecorator:
    def test_returns_original_function_and_queues_handler(self) -> None:
        handler, _seen = _make_handler()

        decorated = command(
            "ping",
            category="General",
            description="Replies pong.",
            plugin="general",
            aliases=["p"],
        )(handler)

        assert decorated is handler
        assert len(handler_module._pending_handlers) == 1
        pending = handler_module._pending_handlers[0]
        assert isinstance(pending, _PendingMessageHandler)
        assert pending.func is handler
        assert COMMAND_PLUGIN_MAP["p"] == "general"

    def test_without_aliases_still_queues(self) -> None:
        handler, _seen = _make_handler()
        command("ping", category="General", description="x", plugin="general")(handler)
        assert len(handler_module._pending_handlers) == 1


class TestOnCallbackQueryDecorator:
    def test_queues_callback_handler_without_help_entry(self) -> None:
        handler, _seen = _make_callback_handler()

        decorated = on_callback_query(r"^help_back$")(handler)

        assert decorated is handler
        assert len(handler_module._pending_handlers) == 1
        pending = handler_module._pending_handlers[0]
        assert isinstance(pending, _PendingCallbackHandler)
        assert pending.func is handler
        assert HELP_REGISTRY == {}


class TestRegisterHandlers:
    def test_flushes_queue_onto_client_and_clears(self, fake_client: FakeClient) -> None:
        msg_handler, _ = _make_handler()
        cb_handler, _ = _make_callback_handler()
        command("ping", category="General", description="x", plugin="general")(msg_handler)
        on_callback_query(r"^help_back$")(cb_handler)

        register_handlers(fake_client.as_client())

        assert len(fake_client.handlers) == 2
        assert isinstance(fake_client.handlers[0], MessageHandler)
        assert isinstance(fake_client.handlers[1], CallbackQueryHandler)
        assert handler_module._pending_handlers == []

    def test_empty_queue_is_noop_with_warning(
        self, fake_client: FakeClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="core.handler"):
            register_handlers(fake_client.as_client())
        assert fake_client.handlers == []
        assert "empty handler queue" in caplog.text


@pytest.mark.asyncio
class TestHandlerWrapping:
    async def test_message_handler_wraps_in_safe_message(
        self, fake_client: FakeClient
    ) -> None:
        handler, seen = _make_handler()
        command("ping", category="General", description="x", plugin="general")(handler)
        register_handlers(fake_client.as_client())

        registered = fake_client.handlers[0]
        assert isinstance(registered, MessageHandler)
        callback = registered.callback
        await callback(fake_client.as_client(), make_message(message_id=5))

        assert len(seen) == 1
        assert isinstance(seen[0], SafeMessage)
        assert seen[0].id == 5

    async def test_callback_handler_wraps_in_safe_callback_query(
        self, fake_client: FakeClient
    ) -> None:
        handler, seen = _make_callback_handler()
        on_callback_query(r"^help_back$")(handler)
        register_handlers(fake_client.as_client())

        registered = fake_client.handlers[0]
        assert isinstance(registered, CallbackQueryHandler)
        callback = registered.callback
        raw_query: CallbackQuery = make_callback_query()
        await callback(fake_client.as_client(), raw_query)

        assert len(seen) == 1
        assert isinstance(seen[0], SafeCallbackQuery)


def test_message_type_sanity() -> None:
    # ``make_message`` returns a real pyrogram Message; handler wrappers and
    # filters rely on ``id``/``chat``/``from_user`` being populated.
    msg: Message = make_message(message_id=3, user_id=111)
    assert msg.id == 3
    assert msg.from_user is not None and msg.from_user.id == 111

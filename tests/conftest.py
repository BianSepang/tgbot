"""Shared pytest fixtures and factories.

Hermetic by design: no live Telegram connection, no network, no real
``bot_state.db``, and no reliance on the developer's real ``config.toml``
values (access-control lists are monkeypatched per test).
"""

import copy
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
import pytest_asyncio
from pyrogram.client import Client
from pyrogram.types import CallbackQuery, Chat, Message, User

import core.handler as handler_module
import utils.help_registry as registry_module
import utils.state_db as state_db_module

REPO_ROOT = Path(__file__).resolve().parent.parent
_CONFIG_PATH = REPO_ROOT / "config.toml"

# ``core.config`` calls ``sys.exit(1)`` at import when ``config.toml`` is
# missing/invalid, and almost every module imports it transitively. Create a
# minimal valid config only when none exists (fresh clone / CI), and remove
# it again at session end. An existing config is never overwritten.
_MINIMAL_CONFIG = """\
[bot]
api_id = 12345
api_hash = "test-api-hash"
bot_token = "12345:test-token"
admins = [111]
approved_ids = [222]
download_dir = "downloads"
"""

_created_config = False
if not _CONFIG_PATH.exists():
    _CONFIG_PATH.write_text(_MINIMAL_CONFIG, encoding="utf-8")
    _created_config = True


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Removes the bootstrap ``config.toml`` created by this conftest."""
    _ = (session, exitstatus)
    if _created_config:
        _CONFIG_PATH.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Object factories (real pyrogram types where construction is cheap)
# ---------------------------------------------------------------------------


def make_user(user_id: int = 111, first_name: str = "Test") -> User:
    """Builds a real ``User`` with the given ID."""
    return User(id=user_id, first_name=first_name)


def make_chat(chat_id: int = -100123, chat_type: str = "supergroup") -> Chat:
    """Builds a real ``Chat`` with the given ID."""
    return Chat(id=chat_id, type=chat_type)  # pyright: ignore[reportArgumentType]


def make_message(
    *,
    message_id: int = 1,
    user_id: int | None = 111,
    chat_id: int = -100123,
    text: str | None = None,
    command: list[str] | None = None,
) -> Message:
    """Builds a ``Message`` fake carrying only the attributes tests touch."""
    message = Message(
        id=message_id,
        chat=make_chat(chat_id),
        from_user=make_user(user_id) if user_id is not None else None,
        text=text,  # pyright: ignore[reportArgumentType]
    )
    # ``Message.command`` is normally injected by pyrogram's command filter.
    message.command = command  # pyright: ignore[reportAttributeAccessIssue]
    return message


def make_callback_query(
    *,
    user_id: int | None = 111,
    chat_id: int = -100123,
    data: str | bytes | None = None,
    message_id: int = 1,
) -> CallbackQuery:
    """Builds a ``CallbackQuery`` fake with a nested message/chat."""
    return cast(
        CallbackQuery,
        SimpleNamespace(
            from_user=make_user(user_id) if user_id is not None else None,
            data=data,
            matches=[],
            message=make_message(message_id=message_id, user_id=user_id, chat_id=chat_id),
        ),
    )


class FakeClient:
    """Minimal ``Client`` stand-in recording registered handlers."""

    def __init__(self) -> None:
        self.handlers: list[object] = []

    def add_handler(self, handler: object) -> None:
        """Records a handler instead of binding it to a real client."""
        self.handlers.append(handler)

    def as_client(self) -> Client:
        """Returns this fake typed as a pyrogram ``Client``."""
        return cast(Client, self)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_client() -> FakeClient:
    """Returns a fresh handler-recording fake client."""
    return FakeClient()


@pytest.fixture
def clean_registries() -> Iterator[None]:
    """Clears help/handler registries for a test, then restores prior state.

    Both registries are process-global and populated by import side effects,
    so tests that register commands must not leak state into other tests.
    """
    help_snapshot = copy.deepcopy(registry_module.HELP_REGISTRY)
    command_snapshot = dict(registry_module.COMMAND_PLUGIN_MAP)
    plugin_snapshot = copy.deepcopy(registry_module.PLUGIN_COMMANDS_MAP)
    pending_snapshot = list(handler_module._pending_handlers)

    registry_module.HELP_REGISTRY.clear()
    registry_module.COMMAND_PLUGIN_MAP.clear()
    registry_module.PLUGIN_COMMANDS_MAP.clear()
    handler_module._pending_handlers.clear()
    try:
        yield
    finally:
        registry_module.HELP_REGISTRY.clear()
        registry_module.HELP_REGISTRY.update(help_snapshot)
        registry_module.COMMAND_PLUGIN_MAP.clear()
        registry_module.COMMAND_PLUGIN_MAP.update(command_snapshot)
        registry_module.PLUGIN_COMMANDS_MAP.clear()
        registry_module.PLUGIN_COMMANDS_MAP.update(plugin_snapshot)
        handler_module._pending_handlers.clear()
        handler_module._pending_handlers.extend(pending_snapshot)


@pytest_asyncio.fixture
async def temp_state_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """Points ``utils.state_db`` at a throwaway SQLite file and inits it."""
    monkeypatch.setattr(state_db_module, "_DB_PATH", tmp_path / "bot_state.db")
    monkeypatch.setattr(state_db_module, "_conn", None)
    await state_db_module.init_db()
    try:
        yield
    finally:
        await state_db_module.close_db()

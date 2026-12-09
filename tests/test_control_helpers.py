"""Enable/disable control-helper tests (``utils.control_helpers``).

Pins target resolution (command vs plugin vs ambiguous vs missing) and the
apply-helper reply/state contract against the temp SQLite DB. Protected
targets must refuse without touching state (AGENTS.md invariant 4).
"""

from collections.abc import Awaitable, Callable

import pytest

import utils.state_db as state_db
from utils.control_helpers import (
    ambiguous_keyboard,
    apply_disable_command,
    apply_disable_plugin,
    apply_enable_command,
    apply_enable_plugin,
    get_toggle_applier,
    resolve_target,
    target_exists,
)
from utils.help_registry import COMMAND_PLUGIN_MAP, PLUGIN_COMMANDS_MAP

pytestmark = pytest.mark.usefixtures("temp_state_db", "clean_registries")


@pytest.fixture(autouse=True)
def _seeded_registries(clean_registries: None) -> None:
    _ = clean_registries  # must run after the registry-clearing fixture
    # ``general`` is in both maps (ambiguous), ``ping`` command-only,
    # ``ytdl`` plugin-only, plus a fully-protected ``admin`` plugin.
    COMMAND_PLUGIN_MAP.update({"general": "general", "ping": "general", "help": "help"})
    PLUGIN_COMMANDS_MAP.update(
        {
            "general": ["start", "ping"],
            "ytdl": ["ytdl"],
            "admin": ["shutdown", "restart"],
            "help": ["help"],
        }
    )


def _recorder() -> tuple[Callable[[str], Awaitable[None]], list[str]]:
    replies: list[str] = []

    async def _reply(text: str) -> None:
        replies.append(text)

    return _reply, replies


class TestResolveTarget:
    def test_command_only(self) -> None:
        assert resolve_target("ping") == "command"

    def test_plugin_only(self) -> None:
        assert resolve_target("ytdl") == "plugin"

    def test_ambiguous(self) -> None:
        assert resolve_target("general") == "ambiguous"

    def test_missing(self) -> None:
        assert resolve_target("nope") == "missing"


class TestTargetExists:
    def test_scopes(self) -> None:
        assert target_exists("ping", "cmd") is True
        assert target_exists("ping", "plug") is False
        assert target_exists("ytdl", "plug") is True
        assert target_exists("ytdl", "cmd") is False
        assert target_exists("nope", "cmd") is False


class TestGetToggleApplier:
    def test_mapping(self) -> None:
        assert get_toggle_applier("dis", "cmd") is apply_disable_command
        assert get_toggle_applier("dis", "plug") is apply_disable_plugin
        assert get_toggle_applier("en", "cmd") is apply_enable_command
        assert get_toggle_applier("en", "plug") is apply_enable_plugin


class TestAmbiguousKeyboard:
    @pytest.mark.parametrize("action", ["dis", "en"])
    def test_two_buttons_with_scoped_callback_data(self, action: str) -> None:
        markup = ambiguous_keyboard(action, "general")  # pyright: ignore[reportArgumentType]
        row = markup.inline_keyboard[0]
        assert len(row) == 2
        assert row[0].callback_data == f"ctrl_{action}_cmd_general"
        assert row[1].callback_data == f"ctrl_{action}_plug_general"
        assert all(len(str(b.callback_data)) <= 64 for b in row)


@pytest.mark.asyncio
class TestApplyDisableCommand:
    async def test_protected_refused_without_state_change(self) -> None:
        reply, replies = _recorder()
        await apply_disable_command("help", reply)
        assert replies == ["❌ `/help` is a protected command and cannot be disabled."]
        assert await state_db.get_all_disabled_commands() == []

    async def test_disable_then_already_disabled(self) -> None:
        reply, replies = _recorder()
        await apply_disable_command("ping", reply)
        assert replies == ["✅ Command `/ping` has been disabled."]
        assert await state_db.is_command_enabled("ping") is False

        reply2, replies2 = _recorder()
        await apply_disable_command("ping", reply2)
        assert replies2 == ["ℹ️ Command `/ping` is already disabled."]


@pytest.mark.asyncio
class TestApplyDisablePlugin:
    async def test_fully_protected_plugin_refused(self) -> None:
        reply, replies = _recorder()
        await apply_disable_plugin("admin", reply)
        assert replies == ["❌ Plugin `admin` is fully protected and cannot be disabled."]
        assert await state_db.is_plugin_enabled("admin") is True

    async def test_disable_then_already_disabled(self) -> None:
        reply, replies = _recorder()
        await apply_disable_plugin("ytdl", reply)
        assert replies == ["✅ Plugin `ytdl` has been disabled."]
        assert await state_db.is_plugin_enabled("ytdl") is False

        reply2, replies2 = _recorder()
        await apply_disable_plugin("ytdl", reply2)
        assert replies2 == ["ℹ️ Plugin `ytdl` is already disabled."]


@pytest.mark.asyncio
class TestApplyEnable:
    async def test_enable_command_roundtrip(self) -> None:
        reply, replies = _recorder()
        await state_db.disable_command("ping")
        await apply_enable_command("ping", reply)
        assert replies == ["✅ Command `/ping` has been enabled."]
        assert await state_db.is_command_enabled("ping") is True

        reply2, replies2 = _recorder()
        await apply_enable_command("ping", reply2)
        assert replies2 == ["ℹ️ Command `/ping` is already enabled."]

    async def test_enable_plugin_roundtrip(self) -> None:
        reply, replies = _recorder()
        await state_db.disable_plugin("ytdl")
        await apply_enable_plugin("ytdl", reply)
        assert replies == ["✅ Plugin `ytdl` has been enabled."]
        assert await state_db.is_plugin_enabled("ytdl") is True

        reply2, replies2 = _recorder()
        await apply_enable_plugin("ytdl", reply2)
        assert replies2 == ["ℹ️ Plugin `ytdl` is already enabled."]

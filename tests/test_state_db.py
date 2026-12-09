"""SQLite state persistence tests (``utils.state_db``) on a temp database.

Pins protected-command/plugin semantics (AGENTS.md invariants 3-4), the
fail-open read behaviour, and the one-shot restart-message roundtrip.
"""

from pathlib import Path

import pytest

import utils.state_db as state_db
from utils.help_registry import PLUGIN_COMMANDS_MAP

pytestmark = pytest.mark.usefixtures("temp_state_db")


@pytest.mark.asyncio
class TestCommandState:
    async def test_unknown_command_enabled_by_default(self) -> None:
        assert await state_db.is_command_enabled("ping") is True

    async def test_disable_then_enable_roundtrip(self) -> None:
        await state_db.disable_command("ping")
        assert await state_db.is_command_enabled("ping") is False
        await state_db.enable_command("ping")
        assert await state_db.is_command_enabled("ping") is True

    async def test_disable_is_idempotent(self) -> None:
        await state_db.disable_command("ping")
        await state_db.disable_command("ping")
        assert await state_db.get_all_disabled_commands() == ["ping"]

    async def test_protected_command_cannot_be_disabled(self) -> None:
        for protected in ("help", "start", "enable", "disable", "shutdown", "restart", "plugins"):
            await state_db.disable_command(protected)
            assert await state_db.is_command_enabled(protected) is True
        assert await state_db.get_all_disabled_commands() == []

    async def test_protected_command_enabled_even_if_row_present(self) -> None:
        # Bypass the guard with a direct insert: the read path must still
        # report protected commands as enabled.
        conn = await state_db._get_conn()
        await conn.execute(
            "INSERT OR IGNORE INTO disabled_commands (command) VALUES ('help')"
        )
        await conn.commit()
        assert await state_db.is_command_enabled("help") is True


@pytest.mark.asyncio
class TestPluginState:
    async def test_unknown_plugin_enabled_by_default(self) -> None:
        assert await state_db.is_plugin_enabled("general") is True

    async def test_disable_then_enable_roundtrip(self) -> None:
        await state_db.disable_plugin("ytdl")
        assert await state_db.is_plugin_enabled("ytdl") is False
        await state_db.enable_plugin("ytdl")
        assert await state_db.is_plugin_enabled("ytdl") is True

    async def test_fully_protected_plugin_cannot_be_disabled(
        self, clean_registries: None
    ) -> None:
        PLUGIN_COMMANDS_MAP["admin"] = ["shutdown", "restart"]
        await state_db.disable_plugin("admin")
        assert await state_db.is_plugin_enabled("admin") is True
        assert await state_db.get_all_disabled_plugins() == []

    async def test_mixed_plugin_can_be_disabled(self, clean_registries: None) -> None:
        # ``general`` owns protected ``start`` plus unprotected ``ping``:
        # the plugin itself is not protected and can be disabled wholesale.
        PLUGIN_COMMANDS_MAP["general"] = ["start", "ping"]
        await state_db.disable_plugin("general")
        assert await state_db.is_plugin_enabled("general") is False
        # ...while the protected command check still passes per-command.
        assert await state_db.is_command_enabled("start") is True


@pytest.mark.asyncio
class TestIsPluginProtected:
    async def test_empty_plugin_not_protected(self, clean_registries: None) -> None:
        assert state_db.is_plugin_protected("nope") is False

    async def test_all_protected_plugin_is_protected(self, clean_registries: None) -> None:
        PLUGIN_COMMANDS_MAP["admin"] = ["shutdown", "restart"]
        assert state_db.is_plugin_protected("admin") is True

    async def test_mixed_plugin_not_protected(self, clean_registries: None) -> None:
        PLUGIN_COMMANDS_MAP["general"] = ["start", "ping"]
        assert state_db.is_plugin_protected("general") is False


@pytest.mark.asyncio
class TestRestartMessage:
    async def test_pop_without_pending_state_returns_none(self) -> None:
        assert await state_db.pop_restart_message() is None

    async def test_save_then_pop_roundtrip(self) -> None:
        await state_db.save_restart_message(123, 456)
        assert await state_db.pop_restart_message() == (123, 456)

    async def test_pop_is_one_shot(self) -> None:
        await state_db.save_restart_message(123, 456)
        assert await state_db.pop_restart_message() == (123, 456)
        assert await state_db.pop_restart_message() is None

    async def test_second_save_overwrites_first(self) -> None:
        await state_db.save_restart_message(1, 2)
        await state_db.save_restart_message(3, 4)
        assert await state_db.pop_restart_message() == (3, 4)


@pytest.mark.asyncio
class TestFailOpenReads:
    async def test_db_failure_defaults_to_enabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await state_db.close_db()
        # Point the DB path at a directory: connecting must fail, and the
        # read helpers must fail open (enabled) instead of raising.
        monkeypatch.setattr(state_db, "_DB_PATH", tmp_path)
        monkeypatch.setattr(state_db, "_conn", None)
        assert await state_db.is_command_enabled("ping") is True
        assert await state_db.is_plugin_enabled("ytdl") is True

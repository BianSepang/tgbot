"""Entry-point lifecycle tests (``main.py``).

Covers the bot-identity startup log, the restart-cap ``execve`` handoff,
startup ordering (dirs -> DB -> daemon -> plugins -> handlers, per
AGENTS.md), and shutdown isolation where one failing step must not block
the others. Telegram/DB/daemon effects are monkeypatched fakes.
"""

import logging
import os
import sys
from types import SimpleNamespace
from typing import cast

import pytest
from pyrogram.client import Client

import main as main_module
from main import _log_bot_identity, _restart_process, _shutdown, _startup


class _FakeMe:
    def __init__(
        self, *, full_name: str | None, first_name: str | None, username: str | None, user_id: int
    ) -> None:
        self.full_name = full_name
        self.first_name = first_name
        self.username = username
        self.id = user_id


class _FakeApp:
    def __init__(
        self,
        *,
        me: _FakeMe | None = None,
        get_me_result: _FakeMe | None = None,
        get_me_exc: Exception | None = None,
    ) -> None:
        self.me = me
        self._get_me_result = get_me_result
        self._get_me_exc = get_me_exc

    async def get_me(self) -> _FakeMe:
        """Returns the scripted identity or raises the scripted error."""
        if self._get_me_exc is not None:
            raise self._get_me_exc
        assert self._get_me_result is not None
        return self._get_me_result


def _as_client(app: _FakeApp) -> Client:
    return cast(Client, app)


@pytest.mark.asyncio
class TestLogBotIdentity:
    async def test_logs_name_username_and_id_from_me(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        app = _FakeApp(
            me=_FakeMe(full_name="My Bot", first_name="My", username="mybot_bot", user_id=123)
        )
        with caplog.at_level(logging.INFO, logger="main"):
            await _log_bot_identity(_as_client(app))
        assert "Bot is running: name=My Bot username=@mybot_bot id=123." in caplog.text

    async def test_falls_back_to_get_me_and_unknown_username(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        app = _FakeApp(
            me=None,
            get_me_result=_FakeMe(
                full_name=None, first_name="Solo", username=None, user_id=42
            ),
        )
        with caplog.at_level(logging.INFO, logger="main"):
            await _log_bot_identity(_as_client(app))
        assert "Bot is running: name=Solo username=unknown id=42." in caplog.text

    async def test_fetch_failure_warns_and_still_logs_running(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        app = _FakeApp(me=None, get_me_exc=RuntimeError("RPC down"))
        with caplog.at_level(logging.INFO, logger="main"):
            await _log_bot_identity(_as_client(app))  # must not raise
        assert "Could not fetch bot identity: RPC down" in caplog.text
        assert "Bot is running." in caplog.text


class TestRestartProcess:
    def test_execve_handoff_increments_counter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple[object, ...]] = []

        def _fake_execve(path: object, argv: object, env: object) -> None:
            calls.append((path, argv, env))

        monkeypatch.setattr(main_module.os, "execve", _fake_execve)
        monkeypatch.delenv(main_module._RESTART_COUNT_ENV, raising=False)

        _restart_process()

        assert len(calls) == 1
        path, argv, env = calls[0]
        assert path == sys.executable
        assert argv == [sys.executable, "main.py"]
        assert env[main_module._RESTART_COUNT_ENV] == "1"  # pyright: ignore[reportIndexIssue]

    def test_exceeding_cap_exits_without_execve(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom_execve(*_args: object) -> None:
            raise AssertionError("execve must not be called past the cap")

        monkeypatch.setattr(main_module.os, "execve", _boom_execve)
        monkeypatch.setenv(
            main_module._RESTART_COUNT_ENV, str(main_module.MAX_RESTARTS)
        )

        with pytest.raises(SystemExit) as excinfo:
            _restart_process()
        assert excinfo.value.code == 1


@pytest.mark.asyncio
class TestStartupShutdown:
    async def test_startup_order_and_restart_counter_reset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []
        fake_client = cast(Client, SimpleNamespace())

        def _dirs() -> None:
            order.append("dirs")

        async def _init_db() -> None:
            order.append("db")

        async def _start_daemon() -> None:
            order.append("daemon")

        def _load_plugins() -> None:
            order.append("plugins")

        def _register_handlers(client: Client) -> None:
            order.append("handlers")
            assert client is fake_client

        monkeypatch.setattr(main_module, "ensure_runtime_dirs", _dirs)
        monkeypatch.setattr(main_module, "init_db", _init_db)
        monkeypatch.setattr(main_module, "start_daemon", _start_daemon)
        monkeypatch.setattr(main_module, "load_plugins", _load_plugins)
        monkeypatch.setattr(main_module, "register_handlers", _register_handlers)
        monkeypatch.setenv(main_module._RESTART_COUNT_ENV, "2")

        await _startup(fake_client)

        assert order == ["dirs", "db", "daemon", "plugins", "handlers"]
        assert main_module._RESTART_COUNT_ENV not in os.environ

    async def test_startup_dir_failure_becomes_runtime_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _dirs() -> None:
            raise OSError("permission denied")

        monkeypatch.setattr(main_module, "ensure_runtime_dirs", _dirs)
        with pytest.raises(RuntimeError, match="Failed to prepare download directory"):
            await _startup(cast(Client, SimpleNamespace()))

    async def test_startup_db_failure_becomes_runtime_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _init_db() -> None:
            raise RuntimeError("disk gone")

        monkeypatch.setattr(main_module, "ensure_runtime_dirs", lambda: None)
        monkeypatch.setattr(main_module, "init_db", _init_db)
        with pytest.raises(RuntimeError, match="Database initialisation failed"):
            await _startup(cast(Client, SimpleNamespace()))

    async def test_shutdown_isolates_step_failures(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        calls: list[str] = []

        async def _stop_daemon() -> None:
            calls.append("daemon")
            raise RuntimeError("daemon stuck")

        async def _close_db() -> None:
            calls.append("db")

        monkeypatch.setattr(main_module, "stop_daemon", _stop_daemon)
        monkeypatch.setattr(main_module, "close_db", _close_db)

        with caplog.at_level(logging.ERROR, logger="main"):
            await _shutdown()  # must not raise

        assert calls == ["daemon", "db"]
        assert "Error stopping aria2c daemon" in caplog.text

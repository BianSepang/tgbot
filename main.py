"""Main bot entrypoint and process lifecycle handling."""

import asyncio
import logging
import os
import signal
import sys
from enum import Enum, auto

from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import RPCError

import plugins.admin  # noqa: F401
import plugins.control  # noqa: F401
import plugins.download  # noqa: F401
import plugins.general  # noqa: F401
import plugins.help  # noqa: F401
import plugins.ytdl  # noqa: F401
from core.config import API_ID, API_HASH, BOT_TOKEN
from core.handler import register_handlers
from utils.aria2_client import start_daemon, stop_daemon
from utils.state_db import close_db, init_db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)

_RESTART_COUNT_ENV = "BOT_RESTART_COUNT"
MAX_RESTARTS = 3


class _ExitReason(Enum):
    """Signals the outcome of a single bot run to the process supervisor."""

    CLEAN = auto()
    RESTART = auto()
    ERROR = auto()


def _restart_process() -> None:
    """Replaces the current process with a fresh bot instance.

    Tracks successive restarts via the ``BOT_RESTART_COUNT`` environment
    variable and calls ``sys.exit(1)`` if the restart cap is exceeded.

    Returns:
        None
    """
    count = int(os.environ.get(_RESTART_COUNT_ENV, "0")) + 1
    if count > MAX_RESTARTS:
        logger.error(
            "Exceeded maximum restart attempts (%d). Exiting.", MAX_RESTARTS
        )
        sys.exit(1)
    logger.info("Restarting process (attempt %d/%d)...", count, MAX_RESTARTS)
    new_env = {**os.environ, _RESTART_COUNT_ENV: str(count)}
    os.execve(sys.executable, [sys.executable, "main.py"], new_env)


async def _startup(app: Client) -> None:
    """Initialises all services in dependency order.

    Order: database → aria2c daemon → command handlers.

    Args:
        app: Pyrogram ``Client`` instance to register handlers onto.

    Raises:
        RuntimeError: If the database cannot be initialised.

    Returns:
        None
    """
    try:
        await init_db()
    except Exception as exc:
        raise RuntimeError(f"Database initialisation failed: {exc}") from exc

    await start_daemon()  # Non-fatal; sets ARIA2_AVAILABLE = False on failure.
    register_handlers(app)


async def _shutdown() -> None:
    """Tears down services in reverse initialisation order.

    Each step is isolated; an error in one does not prevent the others
    from running.

    Returns:
        None
    """
    try:
        await stop_daemon()
    except Exception as exc:
        logger.error("Error stopping aria2c daemon: %s", exc)
    try:
        await close_db()
    except Exception as exc:
        logger.error("Error closing database connection: %s", exc)


async def main() -> _ExitReason:
    """Async entrypoint: initialises services, runs the bot, and tears down.

    Returns:
        _ExitReason: The outcome of this run (clean, restart, or error).
    """
    app = Client(
        "my_bot",
        api_id=API_ID,
        api_hash=API_HASH,
        bot_token=BOT_TOKEN,
        parse_mode=ParseMode.MARKDOWN,
        max_concurrent_transmissions=3,
    )

    try:
        await _startup(app)
    except RuntimeError as exc:
        logger.error("Startup failed: %s", exc)
        await _shutdown()
        return _ExitReason.ERROR

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _signal_handler() -> None:
        logger.info("Received shutdown signal. Shutting down gracefully...")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    exit_reason = _ExitReason.CLEAN
    try:
        async with app:
            logger.info("Bot is running.")
            await stop_event.wait()
        if getattr(app, "wants_restart", False):
            exit_reason = _ExitReason.RESTART
    except (OSError, ConnectionError, RuntimeError, RPCError) as exc:
        logger.error("Bot encountered an error: %s", exc)
        exit_reason = _ExitReason.ERROR
    finally:
        await _shutdown()

    return exit_reason


if __name__ == "__main__":
    logger.info("Bot is starting...")
    _reason = asyncio.run(main())
    match _reason:
        case _ExitReason.RESTART:
            _restart_process()
        case _ExitReason.ERROR:
            sys.exit(1)
        case _ExitReason.CLEAN:
            sys.exit(0)

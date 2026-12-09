"""Main bot entrypoint and process lifecycle handling."""

import asyncio
import logging
import os
import signal
import sys
from enum import Enum, auto

from pyrogram.client import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait, RPCError

from core.config import API_HASH, API_ID, BOT_TOKEN, DOWNLOAD_DIR, ensure_runtime_dirs
from core.handler import register_handlers
from plugins import load_plugins
from utils.aria2_client import start_daemon, stop_daemon
from utils.lifecycle import restart_event
from utils.state_db import close_db, init_db, pop_restart_message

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
        logger.error("Exceeded maximum restart attempts (%d). Exiting.", MAX_RESTARTS)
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
        await asyncio.to_thread(ensure_runtime_dirs)
    except OSError as exc:
        raise RuntimeError(f"Failed to prepare download directory '{DOWNLOAD_DIR}': {exc}") from exc

    try:
        await init_db()
    except Exception as exc:
        raise RuntimeError(f"Database initialisation failed: {exc}") from exc

    await start_daemon()  # Non-fatal; sets ARIA2_AVAILABLE = False on failure.
    load_plugins()
    register_handlers(app)
    # A successful startup means we are not in a crash loop; reset the counter.
    os.environ.pop(_RESTART_COUNT_ENV, None)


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


async def _log_bot_identity(app: Client) -> None:
    """Logs the running bot's name, username, and ID.

    Best-effort only: a failure to fetch the identity must not prevent
    startup, so any error falls back to a plain "Bot is running." line.

    Args:
        app: Connected Pyrogram ``Client`` instance.

    Returns:
        None
    """
    try:
        me = app.me or await app.get_me()
    except Exception as exc:
        logger.warning("Could not fetch bot identity: %s", exc)
        logger.info("Bot is running.")
        return
    name = me.full_name or me.first_name or "unknown"
    username = f"@{me.username}" if me.username else "unknown"
    logger.info("Bot is running: name=%s username=%s id=%s.", name, username, me.id)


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
            await _log_bot_identity(app)
            restart_info = await pop_restart_message()
            if restart_info is not None:
                chat_id, message_id = restart_info
                try:
                    await app.edit_message_text(chat_id, message_id, "Bot restarted successfully.")
                except FloodWait as _fw:
                    _v = _fw.value
                    await asyncio.sleep(
                        max(1.0, float(_v) if isinstance(_v, (int, float, str)) else 1.0)
                    )
                    try:
                        await app.edit_message_text(
                            chat_id, message_id, "Bot restarted successfully."
                        )
                    except RPCError:
                        pass
                except RPCError:
                    pass
                except Exception:
                    try:
                        await app.send_message(chat_id, "Bot restarted successfully.")
                    except Exception:
                        logger.exception(
                            "Could not send restart confirmation to chat %d",
                            chat_id,
                        )
            await stop_event.wait()
        if restart_event.is_set():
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

"""Main bot entrypoint and process lifecycle handling."""

import asyncio
import logging
import os
import signal
import sys
from types import FrameType

from pyrogram import Client
from pyrogram.enums import ParseMode

import plugins.admin  # noqa: F401
import plugins.control  # noqa: F401
import plugins.download  # noqa: F401
import plugins.general  # noqa: F401
import plugins.help  # noqa: F401
import plugins.ytdl  # noqa: F401
from core.config import API_ID, API_HASH, BOT_TOKEN
from core.handler import register_handlers
from utils.aria2_client import start_daemon, stop_daemon
from utils.state_db import init_db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)

# Initialize the Bot Client using Smart Plugins
app = Client(
    "my_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    parse_mode=ParseMode.MARKDOWN,
    max_concurrent_transmissions=3,
)


def graceful_exit(signum: int, frame: FrameType | None) -> None:
    """Schedules graceful bot shutdown when receiving a process signal.

    Args:
        signum: POSIX signal number.
        frame: Current stack frame captured by the signal handler.

    Returns:
        None
    """
    del frame
    logger.info("Received signal %d. Shutting down gracefully...", signum)
    stop_daemon()
    try:
        loop = asyncio.get_running_loop()
        # Use run_coroutine_threadsafe: signal handlers may execute in a
        # different context from the running event loop on some platforms.
        asyncio.run_coroutine_threadsafe(app.stop(), loop)
    except RuntimeError:
        pass


def _restart_process() -> None:
    """Restarts the current Python process.

    Returns:
        None
    """
    os.execl(sys.executable, sys.executable, "main.py")


if __name__ == "__main__":
    signal.signal(signal.SIGINT, graceful_exit)
    signal.signal(signal.SIGTERM, graceful_exit)

    logger.info("Bot is starting...")
    init_db()
    start_daemon()
    register_handlers(app)
    try:
        app.run()
    except (OSError, RuntimeError) as err:
        logger.error("Bot encountered an error: %s", err)
    finally:
        stop_daemon()

    if getattr(app, "wants_restart", False):
        logger.info("Restart flag detected. Restarting process...")
        _restart_process()

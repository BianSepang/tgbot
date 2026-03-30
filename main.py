"""Main bot entrypoint and process lifecycle handling."""

import asyncio
import logging
import os
import signal
import sys
import types
from enum import Enum, auto

from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import RPCError

from core.config import API_ID, API_HASH, BOT_TOKEN
from plugins import load_plugins
from core.handler import register_handlers
from utils.aria2_client import start_daemon, stop_daemon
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


def _patch_upload_chunk_size() -> None:
    """Monkey-patch Pyrogram's upload chunk size to avoid SaveBigFilePart flood-waits.

    By default Pyrogram sends 512 KB per upload.SaveBigFilePart call. Under a
    fast connection Telegram throttles these bursts with FLOOD_WAIT_1, which
    Pyrogram auto-sleeps through while emitting a noisy WARNING. Reducing the
    chunk to 128 KB spreads the same bytes across more, smaller RPC calls and
    stays within Telegram's comfortable per-call rate budget.

    Trade-off: ~4× more RPC calls per upload, but near-zero throttle warnings
    and a steadier, uninterrupted upload stream.

    To revert: comment out the ``_patch_upload_chunk_size()`` call below.

    Returns:
        None
    """
    import pyrogram.methods.advanced.save_file as _sf

    _ORIGINAL_CHUNK: int = 524288  # 512 * 1024 — Pyrogram default
    _SAFE_CHUNK: int = 131072  # 128 * 1024 — avoids per-call rate limit

    fn = _sf.SaveFile.save_file
    new_consts = tuple(
        _SAFE_CHUNK if c == _ORIGINAL_CHUNK else c for c in fn.__code__.co_consts
    )
    patched_code = fn.__code__.replace(co_consts=new_consts)
    patched_fn = types.FunctionType(
        patched_code,
        fn.__globals__,
        fn.__name__,
        fn.__defaults__,
        fn.__closure__,
    )
    patched_fn.__kwdefaults__ = fn.__kwdefaults__
    patched_fn.__annotations__ = fn.__annotations__
    _sf.SaveFile.save_file = patched_fn


async def main() -> _ExitReason:
    """Async entrypoint: initialises services, runs the bot, and tears down.

    Returns:
        _ExitReason: The outcome of this run (clean, restart, or error).
    """
    # Reduce upload chunk size from 512 KB → 128 KB so Telegram does not
    # throttle upload.SaveBigFilePart calls at high speed (FLOOD_WAIT_1).
    _patch_upload_chunk_size()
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
            restart_info = await pop_restart_message()
            if restart_info is not None:
                chat_id, message_id = restart_info
                try:
                    await app.edit_message_text(
                        chat_id, message_id, "Bot restarted successfully."
                    )
                except Exception:
                    try:
                        await app.send_message(
                            chat_id, "Bot restarted successfully."
                        )
                    except Exception:
                        logger.exception(
                            "Could not send restart confirmation to chat %d",
                            chat_id,
                        )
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

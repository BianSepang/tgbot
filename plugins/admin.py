"""Admin-only command handlers for lifecycle management."""

import logging
import os
import signal

from core.filters import admin_filter
from pyrogram import Client, filters
from pyrogram.types import Message
from utils.help_registry import register_command

logger = logging.getLogger(__name__)

register_command(
    "Admin",
    "shutdown",
    "[Admin] Stops the bot gracefully.",
    plugin="admin",
)


@Client.on_message(filters.command("shutdown") & admin_filter)  # pyright: ignore[reportArgumentType]
async def shutdown_command(client: Client, message: Message) -> None:
    """Stops the bot process gracefully.

    Args:
        client: Active bot client.
        message: Command message triggering shutdown.

    Returns:
        None
    """
    await message.reply_text("Shutting down gracefully...")
    logger.info("Shutdown command received. Stopping bot...")
    setattr(client, "wants_restart", False)
    os.kill(os.getpid(), signal.SIGTERM)


register_command(
    "Admin",
    "restart",
    "[Admin] Restarts the bot.",
    plugin="admin",
)


@Client.on_message(filters.command("restart") & admin_filter)  # pyright: ignore[reportArgumentType]
async def restart_command(client: Client, message: Message) -> None:
    """Restarts the bot process.

    Args:
        client: Active bot client.
        message: Command message triggering restart.

    Returns:
        None
    """
    await message.reply_text("Restarting bot...")
    logger.info("Restart command received. Restarting bot...")
    setattr(client, "wants_restart", True)
    os.kill(os.getpid(), signal.SIGTERM)

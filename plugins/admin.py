"""Admin-only command handlers for lifecycle management."""

import logging
import os
import signal

from pyrogram import Client

from core.filters import admin_filter
from core.handler import command
from core.message import SafeMessage
from utils.state_db import save_restart_message

logger = logging.getLogger(__name__)


@command(
    "shutdown",
    category="Admin",
    description="[Admin] Stops the bot gracefully.",
    plugin="admin",
    extra_filters=admin_filter,
)
async def shutdown_command(client: Client, message: SafeMessage) -> None:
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


@command(
    "restart",
    category="Admin",
    description="[Admin] Restarts the bot.",
    plugin="admin",
    extra_filters=admin_filter,
)
async def restart_command(client: Client, message: SafeMessage) -> None:
    """Restarts the bot process.

    Args:
        client: Active bot client.
        message: Command message triggering restart.

    Returns:
        None
    """
    reply = await message.reply_text("Restarting bot...")
    logger.info("Restart command received. Restarting bot...")
    await save_restart_message(message.chat.id, reply.id)
    setattr(client, "wants_restart", True)
    os.kill(os.getpid(), signal.SIGTERM)

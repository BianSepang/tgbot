import logging
import os
import signal
import sys
from pyrogram import Client, filters
from pyrogram.types import Message
from core.filters import admin_filter
from utils.help_registry import register_command

logger = logging.getLogger(__name__)

register_command("Admin", "shutdown", "[Admin] Stops the bot gracefully.")
@Client.on_message(filters.command("shutdown") & admin_filter)
async def shutdown_command(client: Client, message: Message) -> None:
    """Stops the bot gracefully."""
    await message.reply_text("Shutting down gracefully...")
    logger.info("Shutdown command received. Stopping bot...")
    client.wants_restart = False
    os.kill(os.getpid(), signal.SIGTERM)

register_command("Admin", "restart", "[Admin] Restarts the bot.")
@Client.on_message(filters.command("restart") & admin_filter)
async def restart_command(client: Client, message: Message) -> None:
    """Restarts the bot."""
    await message.reply_text("Restarting bot...")
    logger.info("Restart command received. Restarting bot...")
    client.wants_restart = True
    os.kill(os.getpid(), signal.SIGTERM)

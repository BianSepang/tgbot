"""General public bot commands."""

import time

from pyrogram import Client, filters
from pyrogram.types import Message

from core.filters import enabled_filter
from utils.help_registry import register_command


register_command("General", "start", "Greets the user.", plugin="general")


@Client.on_message(filters.command("start") & enabled_filter("start", "general"))  # pyright: ignore[reportArgumentType]
async def start_command(client: Client, message: Message) -> None:
    """Greets the user.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    del client
    first_name = message.from_user.first_name if message.from_user else "there"
    text = f"Hello {first_name}! I am a simple Pyrofork bot."
    await message.reply_text(text)


register_command(
    "General",
    "ping",
    "Replies with the current bot ping/latency.",
    plugin="general",
)


@Client.on_message(filters.command("ping") & enabled_filter("ping", "general"))  # pyright: ignore[reportArgumentType]
async def ping_command(client: Client, message: Message) -> None:
    """Replies with current bot latency in milliseconds.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    del client
    start_time = time.perf_counter()
    reply = await message.reply_text("Pinging...")
    end_time = time.perf_counter()

    latency = round((end_time - start_time) * 1000, 2)
    await reply.edit_text(f"🏓 Pong! Latency: {latency}ms")

"""General public bot commands."""

import time

from pyrogram.client import Client

from core.handler import command
from core.message import SafeMessage


@command("start", category="General", description="Greets the user.", plugin="general")
async def start_command(client: Client, message: SafeMessage) -> None:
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


@command(
    "ping",
    category="General",
    description="Replies with the current bot ping/latency.",
    plugin="general",
)
async def ping_command(client: Client, message: SafeMessage) -> None:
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
    await reply.edit_text(f"🏓 Pong! Latency: `{latency}ms`")

import time
from pyrogram import Client, filters
from pyrogram.types import Message

@Client.on_message(filters.command("start") & filters.private)
async def start_command(client: Client, message: Message) -> None:
    """Greets the user."""
    await message.reply_text(f"Hello {message.from_user.first_name}! I am a simple Pyrofork bot.")

@Client.on_message(filters.command("ping"))
async def ping_command(client: Client, message: Message) -> None:
    """Replies with the current bot ping/latency."""
    start_time = time.perf_counter()
    reply = await message.reply_text("Pinging...")
    end_time = time.perf_counter()
    
    latency = round((end_time - start_time) * 1000, 2)
    await reply.edit_text(f"🏓 Pong! Latency: {latency}ms")

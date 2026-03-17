import asyncio
import logging
import signal
import sys
from typing import Any

from pyrogram import Client
from core.config import API_ID, API_HASH, BOT_TOKEN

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
    plugins=dict(root="plugins"),
)

def graceful_exit(signum: int, frame: Any) -> None:
    """Handle graceful shutdown via SIGINT/SIGTERM (Ctrl+C)."""
    logger.info(f"Received signal {signum}. Shutting down gracefully...")
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(app.stop())
    except Exception:
        pass

if __name__ == "__main__":
    signal.signal(signal.SIGINT, graceful_exit)
    signal.signal(signal.SIGTERM, graceful_exit)
    
    logger.info("Bot is starting...")
    try:
        app.run()
    except Exception as e:
        logger.error(f"Bot encountered an error: {e}")
        
    if getattr(app, "wants_restart", False):
        logger.info("Restart flag detected. Restarting process...")
        import os
        os.execl(sys.executable, sys.executable, "main.py")

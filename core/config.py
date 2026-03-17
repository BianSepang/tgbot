import sys
import logging
import tomllib

logger = logging.getLogger(__name__)

# Load configuration
try:
    with open("config.toml", "rb") as f:
        config = tomllib.load(f)
except FileNotFoundError:
    logger.error("config.toml not found. Please create one based on the sample.")
    sys.exit(1)
except tomllib.TOMLDecodeError:
    logger.error("Invalid config.toml format.")
    sys.exit(1)

BOT_CONFIG = config.get("bot", {})
API_ID = BOT_CONFIG.get("api_id")
API_HASH = BOT_CONFIG.get("api_hash")
BOT_TOKEN = BOT_CONFIG.get("bot_token")
ADMIN_IDS = BOT_CONFIG.get("admins", [])

if not all([API_ID, API_HASH, BOT_TOKEN]):
    logger.error("API_ID, API_HASH, or BOT_TOKEN is missing in config.toml.")
    sys.exit(1)

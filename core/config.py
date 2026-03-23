"""Loads and validates runtime bot configuration from TOML."""

import logging
import sys
import tomllib
from typing import TypedDict, cast

logger = logging.getLogger(__name__)


class BotConfig(TypedDict, total=False):
    """Shape of the `[bot]` section in config.toml."""

    api_id: int
    api_hash: str
    bot_token: str
    admins: list[int]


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
BOT_CONFIG_TYPED = cast(BotConfig, BOT_CONFIG)

API_ID: int | None = BOT_CONFIG_TYPED.get("api_id")
API_HASH: str | None = BOT_CONFIG_TYPED.get("api_hash")
BOT_TOKEN: str | None = BOT_CONFIG_TYPED.get("bot_token")
ADMIN_IDS: list[int] = list(BOT_CONFIG_TYPED.get("admins", []))

if not all([API_ID, API_HASH, BOT_TOKEN]):
    logger.error("API_ID, API_HASH, or BOT_TOKEN is missing in config.toml.")
    sys.exit(1)

if not ADMIN_IDS:
    logger.warning(
        "No admin IDs configured in config.toml. "
        "Admin commands will be inaccessible."
    )

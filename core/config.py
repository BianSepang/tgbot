"""Loads and validates runtime bot configuration from TOML."""

import logging
import os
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
    upload_mode: str


class YtdlConfig(TypedDict, total=False):
    """Shape of the ``[ytdl]`` section in config.toml."""

    cookies_file: str


class GdriveConfig(TypedDict, total=False):
    """Shape of the ``[gdrive]`` section in config.toml."""

    credentials_file: str
    service_account_file: str
    folder_id: str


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
UPLOAD_MODE: str = BOT_CONFIG_TYPED.get("upload_mode", "document")

if not all([API_ID, API_HASH, BOT_TOKEN]):
    logger.error("API_ID, API_HASH, or BOT_TOKEN is missing in config.toml.")
    sys.exit(1)

if not ADMIN_IDS:
    logger.warning("No admin IDs configured in config.toml. Admin commands will be inaccessible.")

YTDL_CONFIG: YtdlConfig = cast(YtdlConfig, config.get("ytdl", {}))

_raw_cookies_path: str = YTDL_CONFIG.get("cookies_file", "cookies.txt")
_resolved_cookies_path: str = os.path.abspath(_raw_cookies_path)

if os.path.isfile(_resolved_cookies_path):
    YTDL_COOKIES_FILE: str | None = _resolved_cookies_path
else:
    if YTDL_CONFIG.get("cookies_file") is not None:
        logger.warning(
            "cookies_file '%s' configured in [ytdl] but not found on disk. "
            "yt-dlp will run without cookies.",
            _resolved_cookies_path,
        )
    YTDL_COOKIES_FILE = None

GDRIVE_CONFIG: GdriveConfig = cast(GdriveConfig, config.get("gdrive", {}))

_raw_gdrive_creds_path: str | None = GDRIVE_CONFIG.get("credentials_file") or GDRIVE_CONFIG.get(
    "service_account_file"
)
if _raw_gdrive_creds_path is not None:
    _resolved_gdrive_creds_path: str = os.path.abspath(_raw_gdrive_creds_path)
    if os.path.isfile(_resolved_gdrive_creds_path):
        GDRIVE_CREDENTIALS_FILE: str | None = _resolved_gdrive_creds_path
    else:
        logger.warning(
            "Google Drive credentials file '%s' configured in [gdrive] but not found on "
            "disk. Drive features will be unavailable.",
            _resolved_gdrive_creds_path,
        )
        GDRIVE_CREDENTIALS_FILE = None
else:
    GDRIVE_CREDENTIALS_FILE = None

# Backward-compatible alias for older imports. The configured file may now be
# either a service-account key or an OAuth2 authorized-user credentials file.
GDRIVE_SERVICE_ACCOUNT_FILE: str | None = GDRIVE_CREDENTIALS_FILE

GDRIVE_FOLDER_ID: str | None = GDRIVE_CONFIG.get("folder_id") or None

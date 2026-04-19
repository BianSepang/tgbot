"""Loads and validates runtime bot configuration from TOML."""

import logging
import sys
import tomllib
from pathlib import Path
from typing import TypedDict, cast

logger = logging.getLogger(__name__)

_DEFAULT_STATUS_MESSAGE_EDIT_INTERVAL_SECONDS: float = 10.0
_CONFIG_PATH = Path("config.toml")


def _load_config() -> dict[str, object]:
    """Loads and parses ``config.toml`` from disk.

    Returns:
        Parsed top-level TOML mapping.
    """
    try:
        with _CONFIG_PATH.open("rb") as config_file:
            return cast(dict[str, object], tomllib.load(config_file))
    except FileNotFoundError:
        logger.error("%s not found. Please create one based on the sample.", _CONFIG_PATH.name)
        sys.exit(1)
    except tomllib.TOMLDecodeError:
        logger.error("Invalid %s format.", _CONFIG_PATH.name)
        sys.exit(1)


def _get_positive_float(
    raw_value: object,
    *,
    default: float,
    setting_name: str,
) -> float:
    """Returns a positive float from config data or a safe default.

    Args:
        raw_value: Raw decoded TOML value for the setting.
        default: Fallback used when the config value is missing or invalid.
        setting_name: Human-readable config key name for warning messages.

    Returns:
        A positive floating-point value.
    """
    if raw_value is None:
        return default
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        logger.warning(
            "%s must be a positive number. Falling back to %.1f.",
            setting_name,
            default,
        )
        return default

    value = float(raw_value)
    if value <= 0:
        logger.warning(
            "%s must be greater than 0. Falling back to %.1f.",
            setting_name,
            default,
        )
        return default
    return value


def _resolve_config_path(raw_path: str) -> Path:
    """Resolves a config-defined filesystem path against the bot cwd."""

    expanded = Path(raw_path).expanduser()
    if expanded.is_absolute():
        return expanded.resolve()
    return (Path.cwd() / expanded).resolve()


def _resolve_optional_existing_file(
    raw_path: str | None,
    *,
    setting_name: str,
    missing_hint: str,
    warn_if_missing: bool = True,
) -> str | None:
    """Resolves an optional configured file path when it exists on disk.

    Args:
        raw_path: File path from configuration, or None when unset.
        setting_name: Full dotted config key used in warning messages.
        missing_hint: Extra guidance appended to missing-file warnings.
        warn_if_missing: Whether to log a warning when the file is absent.

    Returns:
        Absolute path string when the file exists, otherwise None.
    """
    if raw_path is None:
        return None

    resolved_path = _resolve_config_path(raw_path)
    if resolved_path.is_file():
        return str(resolved_path)

    if warn_if_missing:
        section, _, key = setting_name.partition(".")
        logger.warning(
            "%s '%s' configured in [%s] but not found on disk. %s",
            key or setting_name,
            resolved_path,
            section or "config",
            missing_hint,
        )
    return None


def ensure_runtime_dirs() -> None:
    """Creates runtime-managed directories required by the bot."""

    DOWNLOAD_DIR_PATH.mkdir(parents=True, exist_ok=True)


class BotConfig(TypedDict, total=False):
    """Shape of the `[bot]` section in config.toml."""

    api_id: int
    api_hash: str
    bot_token: str
    admins: list[int]
    approved_ids: list[int]
    upload_mode: str
    download_dir: str
    status_message_edit_interval: int | float
    DOWNLOAD_DIR: str


class YtdlConfig(TypedDict, total=False):
    """Shape of the ``[ytdl]`` section in config.toml."""

    cookies_file: str


class GdriveConfig(TypedDict, total=False):
    """Shape of the ``[gdrive]`` section in config.toml."""

    credentials_file: str
    service_account_file: str
    folder_id: str


config = _load_config()

BOT_CONFIG = config.get("bot", {})
BOT_CONFIG_TYPED = cast(BotConfig, BOT_CONFIG)

API_ID: int | None = BOT_CONFIG_TYPED.get("api_id")
API_HASH: str | None = BOT_CONFIG_TYPED.get("api_hash")
BOT_TOKEN: str | None = BOT_CONFIG_TYPED.get("bot_token")
ADMIN_IDS: list[int] = list(BOT_CONFIG_TYPED.get("admins", []))
APPROVED_IDS: list[int] = list(BOT_CONFIG_TYPED.get("approved_ids", []))
UPLOAD_MODE: str = BOT_CONFIG_TYPED.get("upload_mode", "document")
_raw_download_dir = BOT_CONFIG_TYPED.get("download_dir") or BOT_CONFIG_TYPED.get("DOWNLOAD_DIR")
DOWNLOAD_DIR_PATH: Path = _resolve_config_path(_raw_download_dir or "downloads")
DOWNLOAD_DIR: str = str(DOWNLOAD_DIR_PATH)
STATUS_MESSAGE_EDIT_INTERVAL_SECONDS: float = _get_positive_float(
    BOT_CONFIG_TYPED.get("status_message_edit_interval"),
    default=_DEFAULT_STATUS_MESSAGE_EDIT_INTERVAL_SECONDS,
    setting_name="bot.status_message_edit_interval",
)

if not all([API_ID, API_HASH, BOT_TOKEN]):
    logger.error("API_ID, API_HASH, or BOT_TOKEN is missing in config.toml.")
    sys.exit(1)

if not ADMIN_IDS:
    logger.warning("No admin IDs configured in config.toml. Admin commands will be inaccessible.")

YTDL_CONFIG: YtdlConfig = cast(YtdlConfig, config.get("ytdl", {}))

_raw_cookies_path: str = YTDL_CONFIG.get("cookies_file", "cookies.txt")
YTDL_COOKIES_FILE: str | None = _resolve_optional_existing_file(
    _raw_cookies_path,
    setting_name="ytdl.cookies_file",
    missing_hint="yt-dlp will run without cookies.",
    warn_if_missing=YTDL_CONFIG.get("cookies_file") is not None,
)

GDRIVE_CONFIG: GdriveConfig = cast(GdriveConfig, config.get("gdrive", {}))

_raw_gdrive_creds_path: str | None = GDRIVE_CONFIG.get("credentials_file")
_gdrive_setting_name = "gdrive.credentials_file"
if _raw_gdrive_creds_path is None:
    _raw_gdrive_creds_path = GDRIVE_CONFIG.get("service_account_file")
    _gdrive_setting_name = "gdrive.service_account_file"

GDRIVE_CREDENTIALS_FILE: str | None = _resolve_optional_existing_file(
    _raw_gdrive_creds_path,
    setting_name=_gdrive_setting_name,
    missing_hint="Drive features will be unavailable.",
)

# Backward-compatible alias for older imports. The configured file may now be
# either a service-account key or an OAuth2 authorized-user credentials file.
GDRIVE_SERVICE_ACCOUNT_FILE: str | None = GDRIVE_CREDENTIALS_FILE

GDRIVE_FOLDER_ID: str | None = GDRIVE_CONFIG.get("folder_id") or None

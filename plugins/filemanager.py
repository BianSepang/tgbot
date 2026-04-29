"""File manager commands for compressing and extracting archives."""

import logging
import shutil
import time
from pathlib import Path

from pyrogram.client import Client

from core.config import DOWNLOAD_DIR_PATH
from core.handler import command
from core.message import SafeMessage
from utils.archive_utils import unzip_archive, zip_path
from utils.path_utils import resolve_path_within

logger = logging.getLogger(__name__)

# Set to None when 7z is not installed; checked at command invocation time.
_SEVENZIP_BIN: str | None = shutil.which("7z")

# Minimum interval (in seconds) between live-progress status message edits.
# Increase this value to reduce Telegram API edit frequency.
PROGRESS_THROTTLE_SECONDS: float = 10.0

# Archive extensions accepted by /unzip. Multi-part suffixes (e.g. .tar.gz)
# are matched against the full filename rather than Path.suffix alone.
EXTRACT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".zip",
        ".tar",
        ".tar.gz",
        ".tgz",
        ".tar.bz2",
        ".rar",
        ".7z",
    }
)


def _has_allowed_extension(path: Path) -> bool:
    """Returns True when *path* ends with a supported extraction extension.

    Args:
        path: A :class:`pathlib.Path` whose filename is checked.

    Returns:
        ``True`` if the filename ends with one of :data:`EXTRACT_EXTENSIONS`.
    """
    name = path.name.lower()
    return any(name.endswith(ext) for ext in EXTRACT_EXTENSIONS)


@command(
    "zip",
    category="Files",
    description="Compresses a file or folder in the download directory into a .zip archive.",
    plugin="filemanager",
    usage="<path> [password=<secret>]",
    aliases=["compress"],
)
async def zip_command(client: Client, message: SafeMessage) -> None:
    """Compresses a file or folder inside the download directory into a zip archive.

    The path argument is resolved relative to the configured download directory.
    Path traversal outside that directory is rejected.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    del client

    if _SEVENZIP_BIN is None:
        await message.reply_text(
            "❌ `7z` is not installed or not on PATH. "
            "Install `p7zip-full` (Debian/Ubuntu) or `p7zip` (Arch/Alpine) and restart the bot."
        )
        return

    if len(message.command) < 2:
        await message.reply_text("Usage: `/zip <path> [password=<secret>]`")
        return

    tokens = message.command[1:]
    password: str | None = None
    if tokens[-1].startswith("password="):
        password = tokens[-1].split("=", 1)[1] or None
        tokens = tokens[:-1]
    if not tokens:
        await message.reply_text("Usage: `/zip <path> [password=<secret>]`")
        return

    raw_path = " ".join(tokens)
    source = resolve_path_within(DOWNLOAD_DIR_PATH, raw_path)
    if source is None:
        await message.reply_text("❌ Path escapes the allowed download directory.")
        return

    rel = source.relative_to(DOWNLOAD_DIR_PATH)
    status_msg = await message.reply_text(f"🗜️ Zipping `{rel}`… Please wait.")

    if source.is_dir():
        dest_zip = source.parent / f"{source.name}.zip"
    else:
        dest_zip = source.with_suffix(".zip")

    last_edit: float = 0.0

    async def _on_progress(pct: str) -> None:
        nonlocal last_edit
        now = time.monotonic()
        if now - last_edit >= PROGRESS_THROTTLE_SECONDS:
            last_edit = now
            await status_msg.edit_text(f"⏳ Progress: {pct}")

    try:
        await zip_path(source, dest_zip, password=password, on_progress=_on_progress)
    except FileNotFoundError:
        await status_msg.edit_text(f"❌ Path not found: `{rel}`")
        return
    except FileExistsError:
        await status_msg.edit_text(f"❌ Output archive already exists: `{dest_zip.name}`")
        return
    except Exception as exc:
        logger.exception("zip_command failed for path=%s", source)
        await status_msg.edit_text(f"❌ Zip failed: `{exc}`")
        return

    out_rel = dest_zip.relative_to(DOWNLOAD_DIR_PATH)
    await status_msg.edit_text(f"✅ Done! Archive saved to:\n`{out_rel}`")


@command(
    "unzip",
    category="Files",
    description="Extracts an archive in the download directory into a same-named folder.",
    plugin="filemanager",
    usage="<archive.zip> [password=<secret>]",
    aliases=["extract"],
)
async def unzip_command(client: Client, message: SafeMessage) -> None:
    """Extracts a zip archive inside the download directory into a subdirectory.

    The destination directory is automatically named after the archive stem and
    created next to the archive file.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    del client

    if _SEVENZIP_BIN is None:
        await message.reply_text(
            "❌ `7z` is not installed or not on PATH. "
            "Install `p7zip-full` (Debian/Ubuntu) or `p7zip` (Arch/Alpine) and restart the bot."
        )
        return

    if len(message.command) < 2:
        await message.reply_text("Usage: `/unzip <archive.zip> [password=<secret>]`")
        return

    tokens = message.command[1:]
    password: str | None = None
    if tokens[-1].startswith("password="):
        password = tokens[-1].split("=", 1)[1] or None
        tokens = tokens[:-1]
    if not tokens:
        await message.reply_text("Usage: `/unzip <archive.zip> [password=<secret>]`")
        return

    raw_path = " ".join(tokens)
    archive = resolve_path_within(DOWNLOAD_DIR_PATH, raw_path)
    if archive is None:
        await message.reply_text("❌ Path escapes the allowed download directory.")
        return

    if not _has_allowed_extension(archive):
        await message.reply_text(
            "❌ Unsupported archive format. "
            "Supported: .zip, .tar, .tar.gz, .tgz, .tar.bz2, .rar, .7z"
        )
        return

    status_msg = await message.reply_text(f"📦 Extracting `{archive.name}`… Please wait.")

    last_edit: float = 0.0

    async def _on_progress(pct: str) -> None:
        nonlocal last_edit
        now = time.monotonic()
        if now - last_edit >= PROGRESS_THROTTLE_SECONDS:
            last_edit = now
            await status_msg.edit_text(f"⏳ Progress: {pct}")

    try:
        out_path = await unzip_archive(
            archive, archive.parent, password=password, on_progress=_on_progress
        )
    except FileNotFoundError:
        await status_msg.edit_text(f"❌ Archive not found: `{archive.name}`")
        return
    except FileExistsError as exc:
        await status_msg.edit_text(f"❌ {exc}")
        return
    except Exception as exc:
        logger.exception("unzip_command failed for archive=%s", archive)
        await status_msg.edit_text(f"❌ Unzip failed: `{exc}`")
        return

    out_rel = out_path.relative_to(DOWNLOAD_DIR_PATH)
    await status_msg.edit_text(f"✅ Extracted to:\n`{out_rel}`")

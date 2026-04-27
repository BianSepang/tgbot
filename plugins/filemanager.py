"""File manager commands for compressing and extracting archives."""

import logging
from pathlib import Path

from patoolib.util import PatoolError
from pyrogram.client import Client

from core.config import DOWNLOAD_DIR_PATH
from core.handler import command
from core.message import SafeMessage
from utils.archive_utils import unzip_archive, zip_path
from utils.path_utils import resolve_path_within

logger = logging.getLogger(__name__)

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
    usage="<path>",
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

    if len(message.command) < 2:
        await message.reply_text("Usage: `/zip <path>`")
        return

    raw_path = " ".join(message.command[1:])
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

    try:
        await zip_path(source, dest_zip)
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
    usage="<archive.zip>",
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

    if len(message.command) < 2:
        await message.reply_text("Usage: `/unzip <archive.zip>`")
        return

    raw_path = " ".join(message.command[1:])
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

    try:
        out_path = await unzip_archive(archive, archive.parent)
    except FileNotFoundError:
        await status_msg.edit_text(f"❌ Archive not found: `{archive.name}`")
        return
    except FileExistsError as exc:
        await status_msg.edit_text(f"❌ {exc}")
        return
    except PatoolError as exc:
        await status_msg.edit_text(f"❌ Archive error: {exc}")
        return
    except Exception as exc:
        logger.exception("unzip_command failed for archive=%s", archive)
        await status_msg.edit_text(f"❌ Unzip failed: `{exc}`")
        return

    out_rel = out_path.relative_to(DOWNLOAD_DIR_PATH)
    await status_msg.edit_text(f"✅ Extracted to:\n`{out_rel}`")

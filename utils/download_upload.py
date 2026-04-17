"""Utilities for tracking progress and rendering unified status panels in chat."""

import logging
import math
import time
from pathlib import Path
from typing import Literal, TypedDict

from utils.fileio import remove_file


class StatusEntry(TypedDict):
    """Generic status tracking entry for the unified progress panel.

    Attributes:
        id: Short display identifier (GID prefix, upload ID, or session ID).
        filename: Display filename (truncated in the rendered panel if long).
        status: Current phase — ``"pending"`` | ``"downloading"`` |
            ``"uploading"`` | ``"processing"`` | ``"complete"`` |
            ``"error"`` | ``"cancelled"``.
        progress_pct: Completion percentage from 0.0 to 100.0.
        current_bytes: Bytes transferred so far.
        total_bytes: Total expected bytes (0 when unknown).
        speed: Transfer rate in bytes per second.
        eta: Estimated seconds remaining (0 when unknown).
        elapsed: Seconds elapsed since the operation started.
        error_msg: Human-readable error description (empty when no error).
        bt_seeders: Number of BitTorrent seeders (0 for non-BT entries).
        bt_leechers: Number of BitTorrent leechers (0 for non-BT entries).
    """

    id: str
    filename: str
    status: str
    progress_pct: float
    current_bytes: float
    total_bytes: float
    speed: float
    eta: float
    elapsed: float
    error_msg: str
    bt_seeders: int
    bt_leechers: int


def build_progress_bar(
    percentage: float,
    width: int = 10,
    *,
    filled_char: str = "●",
    empty_char: str = "○",
) -> str:
    """Builds a fixed-width ASCII progress bar.

    Args:
        percentage: Completion percentage from 0.0 to 100.0.
        width: Number of slots in the bar.
        filled_char: Character used for completed slots. Defaults to ``"●"``.
        empty_char: Character used for empty slots. Defaults to ``"○"``.

    Returns:
        A progress bar string like ``[●●●○○○○○○○]``.
    """
    clamped = max(0.0, min(100.0, percentage))
    filled = round((clamped / 100.0) * width)
    return f"[{filled_char * filled}{empty_char * (width - filled)}]"


def format_size(value: float) -> str:
    """Formats a byte count as a human-readable size string.

    Auto-scales to the most readable unit (B, KB, MB, GB).

    Args:
        value: Byte count.

    Returns:
        Formatted size string, e.g. ``"12.34 MB"`` or ``"1.23 GB"``.
    """
    if value < 1024:
        return f"{value:.0f} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.1f} KB"
    if value < 1024 * 1024 * 1024:
        return f"{value / (1024 * 1024):.2f} MB"
    return f"{value / (1024 * 1024 * 1024):.2f} GB"


def format_duration(
    seconds: int | float | None,
    *,
    style: Literal["compact", "verbose"] = "verbose",
) -> str:
    """Formats a duration as either a compact clock or a verbose word string.

    Args:
        seconds: Duration in seconds, or ``None`` for unknown durations.
        style: Output format. ``"compact"`` produces ``MM:SS`` or
            ``HH:MM:SS``. ``"verbose"`` produces human-readable words
            like ``"3 minutes 47 seconds"``.

    Returns:
        Formatted duration string.  Fallback is ``"--:--"`` for compact
        style and ``"Unknown"`` for verbose style when the input is invalid.
    """
    if not isinstance(seconds, (int, float)) or seconds < 0:
        return "\u2212\u2212:\u2212\u2212" if style == "compact" else "Unknown"

    if style == "compact":
        if seconds == 0 or not math.isfinite(seconds):
            return "\u2212\u2212:\u2212\u2212"
        total = int(seconds)
        hrs, remainder = divmod(total, 3600)
        mins, secs = divmod(remainder, 60)
        if hrs > 0:
            return f"{hrs}:{mins:02d}:{secs:02d}"
        return f"{mins:02d}:{secs:02d}"

    # verbose style
    total = int(seconds)
    if total == 0:
        return "0 seconds"
    hrs, remainder = divmod(total, 3600)
    mins, secs = divmod(remainder, 60)
    parts: list[str] = []
    if hrs > 0:
        parts.append(f"{hrs} hour" if hrs == 1 else f"{hrs} hours")
    if mins > 0:
        parts.append(f"{mins} minute" if mins == 1 else f"{mins} minutes")
    if secs > 0:
        parts.append(f"{secs} second" if secs == 1 else f"{secs} seconds")
    return " ".join(parts)


# Placeholder for unknown/unavailable time values.
# Uses Unicode minus signs (U+2212) instead of ASCII hyphens (U+002D) to
# avoid Pyrogram's Markdown treating "--text--" as underline formatting.
_TIME_UNKNOWN: str = "\u2212\u2212:\u2212\u2212"


def reset_transfer_status(entry: StatusEntry, *, status: str) -> None:
    """Resets a status entry for a new transfer phase.

    Args:
        entry: Mutable status entry to reset.
        status: New phase label such as ``"downloading"`` or ``"uploading"``.

    Returns:
        None
    """
    entry["status"] = status
    entry["progress_pct"] = 0.0
    entry["current_bytes"] = 0.0
    entry["total_bytes"] = 0.0
    entry["speed"] = 0.0
    entry["eta"] = 0.0
    entry["elapsed"] = 0.0
    entry["error_msg"] = ""
    entry["bt_seeders"] = 0
    entry["bt_leechers"] = 0


def update_transfer_status(
    entry: StatusEntry,
    *,
    current: int | float,
    total: int | float,
    started_at: float,
    last_bytes: float,
    last_tick: float,
    status: str,
) -> tuple[float, float]:
    """Updates progress, rate, and ETA for a transfer status entry.

    Args:
        entry: Mutable status entry to update.
        current: Bytes transferred so far.
        total: Total expected bytes.
        started_at: Unix timestamp when the transfer phase began.
        last_bytes: Previously recorded byte count.
        last_tick: Previously recorded timestamp.
        status: Transfer phase label to store in the entry.

    Returns:
        Tuple of ``(current_bytes, now)`` for the caller's next invocation.
    """
    now = time.time()
    tick_delta = now - last_tick
    elapsed = now - started_at
    speed = (
        (float(current) - last_bytes) / tick_delta
        if tick_delta > 0
        else (float(current) / elapsed if elapsed > 0 else 0.0)
    )
    entry["status"] = status
    entry["progress_pct"] = (float(current) * 100.0 / float(total)) if total > 0 else 0.0
    entry["current_bytes"] = float(current)
    entry["total_bytes"] = float(total)
    entry["speed"] = speed
    entry["eta"] = (
        ((float(total) - float(current)) / speed) if speed > 0 and total > current else 0.0
    )
    entry["elapsed"] = elapsed
    return float(current), now


def build_panel_text(entries: list[StatusEntry]) -> str:
    """Renders a consolidated multi-entry status panel as Telegram Markdown.

    Each entry block shows the filename as a blockquote name line, a short ID,
    a status icon with label, and — where applicable — a progress bar,
    transferred size, speed, BitTorrent peer counts, elapsed time, and ETA.

    Args:
        entries: List of status entries to render.  May be empty.

    Returns:
        Markdown text suitable for editing into a Telegram status message.
    """
    if not entries:
        return "Nothing to show."

    blocks: list[str] = []
    for entry in entries:
        status = entry["status"]
        display_name = entry["filename"] or "unknown"
        short_id = entry["id"]
        elapsed = entry["elapsed"]
        name_line = f"> **Name :** `{display_name}`"

        match status:
            case "pending":
                blocks.append(f"{name_line}\n**ID :** `{short_id}` | ⏳ Queued")

            case "downloading" | "uploading":
                icon = "⬇️" if status == "downloading" else "⬆️"
                label = "Downloading" if status == "downloading" else "Uploading"
                pct = entry["progress_pct"]
                bar = build_progress_bar(pct)
                total = entry["total_bytes"]
                current = entry["current_bytes"]
                speed = entry["speed"]
                eta = entry["eta"]
                bt_s = entry["bt_seeders"]
                bt_l = entry["bt_leechers"]

                total_str = format_size(total) if total > 0 else "Unknown"
                eta_text = format_duration(eta, style="compact") if eta > 0 else _TIME_UNKNOWN
                elapsed_text = (
                    format_duration(elapsed, style="compact") if elapsed > 0 else _TIME_UNKNOWN
                )

                lines: list[str] = [
                    name_line,
                    f"**ID :** `{short_id}` | {icon} {label}",
                    f"{bar} **{pct:.1f}%**",
                    f"**Size :** {format_size(current)} / {total_str}",
                ]
                if speed > 0:
                    lines.append(f"**Speed :** {format_size(speed)}/s")
                if bt_s > 0 or bt_l > 0:
                    lines.append(f"**S :** {bt_s} | **L :** {bt_l}")
                lines.append(f"**Elapsed :** {elapsed_text} | **ETA :** {eta_text}")
                blocks.append("\n".join(lines))

            case "processing":
                pct = entry["progress_pct"]
                bar = build_progress_bar(pct)
                elapsed_text = (
                    format_duration(elapsed, style="compact") if elapsed > 0 else _TIME_UNKNOWN
                )
                blocks.append(
                    f"{name_line}\n"
                    f"**ID :** `{short_id}` | ⚙️ Processing\n"
                    f"{bar} **{pct:.1f}%**\n"
                    f"**Elapsed :** {elapsed_text} | **ETA :** {_TIME_UNKNOWN}"
                )

            case "complete":
                total = entry["total_bytes"]
                size_text = f" | **Size :** {format_size(total)}" if total > 0 else ""
                blocks.append(f"{name_line}\n**ID :** `{short_id}` | ✅ Complete{size_text}")

            case "error":
                err = entry["error_msg"] or "unknown error"
                blocks.append(f"{name_line}\n**ID :** `{short_id}` | ❌ {err}")

            case "cancelled":
                blocks.append(f"{name_line}\n**ID :** `{short_id}` | 🚫 Cancelled")

            case _:
                blocks.append(f"{name_line}\n**ID :** `{short_id}` | {status}")

    return "\n\n".join(blocks)


async def cleanup_file(path: str | Path, file_logger: logging.Logger) -> None:
    """Removes a file and its aria2c sidecar from disk, logging the outcome.

    Silently succeeds when either file does not exist.  The companion
    ``<path>.aria2`` control file is removed after the primary file so that
    orphaned control files are never left behind on cancellation or error.

    Args:
        path: Filesystem path to remove.
        file_logger: Logger instance for status/warning messages.

    Returns:
        None
    """
    try:
        await remove_file(path)
        file_logger.info("Cleaned up file: %s", path)
    except FileNotFoundError:
        pass
    except OSError as err:
        file_logger.warning("Failed to cleanup %s: %s", path, err)

    aria2_control = Path(path).with_suffix(Path(path).suffix + ".aria2")
    try:
        await remove_file(aria2_control)
        file_logger.info("Cleaned up aria2 control file: %s", aria2_control)
    except FileNotFoundError:
        pass
    except OSError as err:
        file_logger.warning("Failed to cleanup %s: %s", aria2_control, err)

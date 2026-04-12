"""Utilities for tracking progress and rendering unified status panels in chat."""

import logging
import math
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
        return "--:--" if style == "compact" else "Unknown"

    if style == "compact":
        if seconds == 0 or not math.isfinite(seconds):
            return "--:--"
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


def build_panel_text(entries: list[StatusEntry], header: str) -> str:
    """Renders a consolidated multi-entry status panel as Telegram Markdown.

    Each entry block shows an index number, a truncated filename, a short ID,
    a status icon with label, and — where applicable — a progress bar,
    transferred size, speed, ETA, and elapsed time.

    Args:
        entries: List of status entries to render.  May be empty.
        header: Panel title displayed as the first line, e.g.
            ``"📋 **Downloads**"``.

    Returns:
        Markdown text suitable for editing into a Telegram status message.
    """
    if not entries:
        return f"{header} — nothing to show."

    blocks: list[str] = [header]
    for idx, entry in enumerate(entries, start=1):
        status = entry["status"]
        raw_name = entry["filename"] or "unknown"
        display_name = (raw_name[:40] + "…") if len(raw_name) > 40 else raw_name
        short_id = entry["id"]
        elapsed = entry["elapsed"]

        match status:
            case "pending":
                blocks.append(f"{idx}. `{display_name}`\n   **ID:** `{short_id}` | ⏳ Queued")

            case "downloading" | "uploading":
                icon = "⬇️" if status == "downloading" else "⬆️"
                label = "Downloading" if status == "downloading" else "Uploading"
                pct = entry["progress_pct"]
                bar = build_progress_bar(pct)
                total = entry["total_bytes"]
                current = entry["current_bytes"]
                speed = entry["speed"]
                eta = entry["eta"]

                if total > 0:
                    size_line = f"   **Size:** {format_size(current)} / {format_size(total)}"
                else:
                    size_line = f"   **Transferred:** {format_size(current)}"
                if speed > 0:
                    size_line += f" | **Speed:** {format_size(speed)}/s"

                eta_text = format_duration(eta, style="compact") if eta > 0 else "--:--"
                elapsed_text = format_duration(elapsed, style="compact") if elapsed > 0 else "--:--"
                bt_s = entry["bt_seeders"]
                bt_l = entry["bt_leechers"]
                peers_line = f"\n   **Peers:** S:{bt_s} L:{bt_l}" if bt_s > 0 or bt_l > 0 else ""
                blocks.append(
                    f"{idx}. `{display_name}`\n"
                    f"   **ID:** `{short_id}` | {icon} {label}\n"
                    f"   {bar} **{pct:.1f}%**\n"
                    f"{size_line}\n"
                    f"   **ETA:** {eta_text} | **Elapsed:** {elapsed_text}"
                    f"{peers_line}"
                )

            case "processing":
                elapsed_text = format_duration(elapsed, style="compact") if elapsed > 0 else "--:--"
                blocks.append(
                    f"{idx}. `{display_name}`\n"
                    f"   **ID:** `{short_id}` | ⚙️ Processing… | **Elapsed:** {elapsed_text}"
                )

            case "complete":
                total = entry["total_bytes"]
                elapsed_text = format_duration(elapsed, style="compact") if elapsed > 0 else "--:--"
                size_text = f" | **Size:** {format_size(total)}" if total > 0 else ""
                blocks.append(
                    f"{idx}. `{display_name}`\n"
                    f"   **ID:** `{short_id}` | ✅ Complete"
                    f"{size_text} | **Elapsed:** {elapsed_text}"
                )

            case "error":
                err = entry["error_msg"] or "unknown error"
                blocks.append(f"{idx}. `{display_name}`\n   **ID:** `{short_id}` | ❌ {err}")

            case "cancelled":
                blocks.append(f"{idx}. `{display_name}`\n   **ID:** `{short_id}` | 🚫 Cancelled")

            case _:
                blocks.append(f"{idx}. `{display_name}`\n   **ID:** `{short_id}` | {status}")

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

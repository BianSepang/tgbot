"""Path-resolution helpers shared across utility modules."""

import logging
import re
from collections.abc import Sequence
from pathlib import Path

from utils.fileio import file_exists


def resolve_path_within(root_dir: str | Path, path: str | Path) -> Path | None:
    """Resolves a path only when it remains inside a root directory.

    Args:
        root_dir: Allowed root directory.
        path: Candidate path to resolve.

    Returns:
        Resolved path when it stays inside ``root_dir``, otherwise ``None``.
    """
    resolved_root = Path(root_dir).resolve()
    resolved_path = Path(path).resolve()
    if resolved_path == resolved_root or resolved_path.is_relative_to(resolved_root):
        return resolved_path
    return None


def require_path_within(
    root_dir: str | Path,
    path: str | Path,
    *,
    label: str = "allowed directory",
) -> Path:
    """Resolves a path and rejects values that escape the root directory.

    Args:
        root_dir: Allowed root directory.
        path: Candidate path to resolve.
        label: Human-readable directory label used in error messages.

    Returns:
        Resolved path inside ``root_dir``.

    Raises:
        OSError: If the resolved path escapes ``root_dir``.
    """
    resolved_path = resolve_path_within(root_dir, path)
    if resolved_path is not None:
        return resolved_path
    raise OSError(f"Resolved file path escapes {label}: {Path(path).resolve()}")


def resolve_user_path_within(
    root_dir: str | Path,
    raw_path: str,
    *,
    current_dir: str | Path | None = None,
) -> Path | None:
    """Resolves a user-supplied path while confining it to a root directory.

    Relative paths are checked against both the current working directory and
    the root directory itself so callers can accept either form.

    Args:
        root_dir: Allowed root directory.
        raw_path: User-supplied path string.
        current_dir: Optional working directory override.

    Returns:
        Resolved path inside ``root_dir``, or ``None`` when the path escapes it.
    """
    resolved_root = Path(root_dir).resolve()
    requested = Path(raw_path).expanduser()
    resolved_current_dir = Path(current_dir).resolve() if current_dir is not None else Path.cwd()
    candidates = (
        [requested]
        if requested.is_absolute()
        else [resolved_current_dir / requested, resolved_root / requested]
    )

    for candidate in candidates:
        resolved = resolve_path_within(resolved_root, candidate)
        if resolved is not None:
            return resolved
    return None


async def find_file_by_extensions(base_path: str, extensions: Sequence[str]) -> str | None:
    """Searches for an existing file by trying multiple extensions.

    Args:
        base_path: File path without an extension.
        extensions: Ordered file extensions to try.

    Returns:
        The first matching path that exists on disk, or ``None``.
    """
    for ext in extensions:
        candidate = base_path + ext
        if await file_exists(candidate):
            return candidate
    return None


def natural_sort_key(path: Path) -> list[int | str]:
    """Produces a sort key that orders numeric path segments numerically.

    Args:
        path: File or directory path whose name is being sorted.

    Returns:
        List of text and integer chunks suitable for ``sorted(key=...)``.
    """
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", path.name.lower())]


def collect_folder_files(
    folder_path: Path,
    *,
    logger: logging.Logger | None = None,
) -> list[tuple[Path, str]]:
    """Walks a directory tree depth-first and returns non-symlink files.

    Args:
        folder_path: Absolute path of the root directory to walk.
        logger: Optional logger used for permission-denied warnings.

    Returns:
        Ordered ``(absolute_path, relative_posix_path)`` tuples.
    """
    results: list[tuple[Path, str]] = []

    def _walk(current: Path, rel_prefix: str) -> None:
        try:
            entries = sorted(current.iterdir(), key=natural_sort_key)
        except PermissionError:
            if logger is not None:
                logger.warning("Permission denied reading directory: %s", current)
            return
        for entry in entries:
            if entry.is_symlink():
                continue
            rel = f"{rel_prefix}{entry.name}" if rel_prefix else entry.name
            if entry.is_dir():
                _walk(entry, f"{rel}/")
            elif entry.is_file():
                results.append((entry, rel))

    _walk(folder_path, "")
    return results


def collect_all_subdirs(folder_path: Path) -> list[str]:
    """Collects all sub-directory relative paths within a directory tree.

    Args:
        folder_path: Root directory to walk.

    Returns:
        Relative Posix-style directory paths without trailing slashes.
    """
    results: list[str] = []

    def _walk(current: Path, rel_prefix: str) -> None:
        try:
            entries = sorted(current.iterdir(), key=natural_sort_key)
        except PermissionError:
            return
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                rel = f"{rel_prefix}{entry.name}"
                results.append(rel)
                _walk(entry, f"{rel}/")

    _walk(folder_path, "")
    return results

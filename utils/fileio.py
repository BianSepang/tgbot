"""Async-safe file I/O helpers backed by ``asyncio.to_thread``.

All public functions in this module wrap standard synchronous file operations
so that they can be awaited from async code without blocking the event loop.
They are the project-wide replacement for ``aiofiles``.

No third-party dependencies are required — only the Python standard library.
"""

import asyncio
import os
import shutil
from pathlib import Path
from typing import IO, BinaryIO


async def file_exists(path: str | Path) -> bool:
    """Returns ``True`` when *path* exists on the filesystem.

    Args:
        path: Filesystem path to test.

    Returns:
        ``True`` if the path exists (file, directory, or symlink), ``False``
        otherwise.
    """
    return await asyncio.to_thread(os.path.exists, path)


async def is_file(path: str | Path) -> bool:
    """Returns ``True`` when *path* is a regular file.

    Args:
        path: Filesystem path to test.

    Returns:
        ``True`` if the path exists and is a regular file, ``False`` otherwise.
    """
    return await asyncio.to_thread(os.path.isfile, path)


async def file_size(path: str | Path) -> int:
    """Returns the size of a file in bytes without blocking the event loop.

    Args:
        path: Filesystem path whose size should be returned.

    Returns:
        File size in bytes.

    Raises:
        FileNotFoundError: When the file does not exist.
        OSError: On other filesystem errors.
    """
    return await asyncio.to_thread(os.path.getsize, path)


async def remove_file(path: str | Path) -> None:
    """Removes a file from the filesystem.

    Args:
        path: Path to the file to remove.

    Returns:
        None

    Raises:
        FileNotFoundError: When the path does not exist.
        OSError: On other filesystem errors.
    """
    await asyncio.to_thread(os.remove, path)


async def read_text(path: str | Path, encoding: str = "utf-8") -> str:
    """Reads the entire contents of a text file and returns it as a string.

    Args:
        path: Path to the text file to read.
        encoding: Text encoding to use when decoding. Defaults to ``"utf-8"``.

    Returns:
        The full contents of the file as a ``str``.

    Raises:
        FileNotFoundError: When the file does not exist.
        OSError: On other read errors.
    """

    def _read() -> str:
        with open(path, encoding=encoding) as fh:
            return fh.read()

    return await asyncio.to_thread(_read)


async def write_text(path: str | Path, content: str, encoding: str = "utf-8") -> None:
    """Writes text content to a file without blocking the event loop.

    Args:
        path: Path to the text file to write.
        content: Full string content to write into the file.
        encoding: Text encoding to use when writing. Defaults to ``"utf-8"``.

    Returns:
        None

    Raises:
        OSError: On write errors.
    """

    def _write() -> None:
        with open(path, "w", encoding=encoding) as fh:
            fh.write(content)

    await asyncio.to_thread(_write)


async def read_bytes(path: str | Path) -> bytes:
    """Reads the entire contents of a binary file and returns it as ``bytes``.

    Args:
        path: Path to the binary file to read.

    Returns:
        The full contents of the file as ``bytes``.

    Raises:
        FileNotFoundError: When the file does not exist.
        OSError: On other read errors.
    """

    def _read() -> bytes:
        with open(path, "rb") as fh:
            return fh.read()

    return await asyncio.to_thread(_read)


async def write_bytes(path: str | Path, content: bytes) -> None:
    """Writes binary content to a file without blocking the event loop.

    Args:
        path: Path to the binary file to write.
        content: Full byte payload to write into the file.

    Returns:
        None

    Raises:
        OSError: On write errors.
    """

    def _write() -> None:
        with open(path, "wb") as fh:
            fh.write(content)

    await asyncio.to_thread(_write)


async def open_binary(path: str | Path) -> BinaryIO:
    """Opens a file in binary read mode and returns the synchronous file handle.

    The caller is responsible for closing the handle — use :func:`close_file`
    or a ``try/finally`` block.

    Args:
        path: Path to the binary file to open.

    Returns:
        An open synchronous ``BinaryIO`` file handle positioned at byte 0.

    Raises:
        FileNotFoundError: When the file does not exist.
        OSError: On other open errors.
    """
    return await asyncio.to_thread(open, path, "rb")


async def seek_and_read(fh: BinaryIO, offset: int, size: int) -> bytes:
    """Seeks to *offset* and reads up to *size* bytes from *fh* in one thread call.

    Combining seek and read into a single ``asyncio.to_thread`` call avoids the
    context-switch overhead that would occur if each operation were wrapped
    individually.

    Args:
        fh: An open synchronous binary file handle.
        offset: Zero-based byte offset to seek to before reading.
        size: Maximum number of bytes to read.

    Returns:
        The bytes read from the file, which may be fewer than *size* near EOF,
        or ``b""`` when already at EOF.

    Raises:
        OSError: On seek or read errors.
    """

    def _seek_read() -> bytes:
        fh.seek(offset)
        return fh.read(size) or b""

    return await asyncio.to_thread(_seek_read)


async def close_file(fh: IO[bytes] | IO[str]) -> None:
    """Closes an open file handle without blocking the event loop.

    Args:
        fh: An open synchronous file handle (text or binary).

    Returns:
        None
    """
    await asyncio.to_thread(fh.close)


async def is_dir(path: str | Path) -> bool:
    """Returns ``True`` when *path* is an existing directory.

    Args:
        path: Filesystem path to test.

    Returns:
        ``True`` if the path exists and is a directory, ``False`` otherwise.
    """
    return await asyncio.to_thread(os.path.isdir, path)


async def list_dir(path: str | Path) -> list[str]:
    """Returns the names of entries in a directory.

    Args:
        path: Filesystem path to the directory to list.

    Returns:
        A list of entry names (files and sub-directories) in the directory.

    Raises:
        FileNotFoundError: When the directory does not exist.
        OSError: On other filesystem errors.
    """
    return await asyncio.to_thread(os.listdir, path)


async def remove_dir(path: str | Path) -> None:
    """Recursively removes a directory tree without blocking the event loop.

    Args:
        path: Path to the directory to remove.

    Returns:
        None

    Raises:
        FileNotFoundError: When the directory does not exist.
        OSError: On other filesystem errors.
    """
    await asyncio.to_thread(shutil.rmtree, path)


async def unlink(path: str | Path) -> None:
    """Removes a file or symbolic link without blocking the event loop.

    Unlike :func:`remove_file`, this wraps ``os.unlink`` directly and is
    intended for cases where the caller already handles ``FileNotFoundError``
    or other exceptions.

    Args:
        path: Path to the file or symlink to remove.

    Returns:
        None

    Raises:
        FileNotFoundError: When the path does not exist.
        OSError: On other filesystem errors.
    """
    await asyncio.to_thread(os.unlink, path)

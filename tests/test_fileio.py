"""Async file I/O helper tests (``utils.fileio``) against ``tmp_path``."""

from pathlib import Path

import pytest

from utils.fileio import (
    close_file,
    file_exists,
    file_size,
    is_dir,
    is_file,
    list_dir,
    open_binary,
    read_bytes,
    read_text,
    remove_dir,
    remove_file,
    seek_and_read,
    unlink,
    write_bytes,
    write_text,
)


@pytest.mark.asyncio
class TestFileIO:
    async def test_write_and_read_text_roundtrip(self, tmp_path: Path) -> None:
        target = tmp_path / "note.txt"
        await write_text(target, "héllo")
        assert await read_text(target) == "héllo"

    async def test_write_and_read_bytes_roundtrip(self, tmp_path: Path) -> None:
        target = tmp_path / "blob.bin"
        await write_bytes(target, b"\x00\x01\x02")
        assert await read_bytes(target) == b"\x00\x01\x02"

    async def test_existence_and_type_predicates(self, tmp_path: Path) -> None:
        target = tmp_path / "f.txt"
        await write_text(target, "abcd")
        assert await file_exists(target) is True
        assert await file_exists(tmp_path / "missing") is False
        assert await is_file(target) is True
        assert await is_file(tmp_path) is False
        assert await is_dir(tmp_path) is True
        assert await is_dir(target) is False

    async def test_file_size(self, tmp_path: Path) -> None:
        target = tmp_path / "f.txt"
        await write_text(target, "abcd")
        assert await file_size(target) == 4

    async def test_read_missing_raises_file_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            await read_text(tmp_path / "missing.txt")

    async def test_remove_file(self, tmp_path: Path) -> None:
        target = tmp_path / "f.txt"
        await write_text(target, "x")
        await remove_file(target)
        assert await file_exists(target) is False

    async def test_unlink(self, tmp_path: Path) -> None:
        target = tmp_path / "f.txt"
        await write_text(target, "x")
        await unlink(target)
        assert await file_exists(target) is False

    async def test_list_dir_and_remove_dir(self, tmp_path: Path) -> None:
        nested = tmp_path / "tree"
        nested.mkdir()
        await write_text(nested / "a.txt", "a")
        assert sorted(await list_dir(nested)) == ["a.txt"]
        await remove_dir(nested)
        assert await file_exists(nested) is False

    async def test_open_binary_seek_and_read_then_close(self, tmp_path: Path) -> None:
        target = tmp_path / "blob.bin"
        await write_bytes(target, b"0123456789")
        handle = await open_binary(target)
        try:
            assert await seek_and_read(handle, 2, 3) == b"234"
            assert await seek_and_read(handle, 9, 10) == b"9"
            assert await seek_and_read(handle, 10, 10) == b""
        finally:
            await close_file(handle)

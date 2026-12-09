"""Archive helper tests (``utils.archive_utils``) with a fake ``7z`` process.

``asyncio.create_subprocess_exec`` is monkeypatched with a scripted fake, so
command construction (stored ``-mx=0``, password flag, overwrite unlink),
password-error detection, non-zero exits, progress parsing, and the unzip
single/multi-entry layout are all pinned without requiring a real ``7z``.
"""

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from utils.archive_utils import (
    ArchivePasswordRequired,
    ArchivePasswordWrong,
    ProgressInfo,
    unzip_archive,
    zip_path,
)


class FakeStdout:
    """Scripted stdout: queued header lines, then queued progress chunks."""

    def __init__(
        self,
        lines: list[bytes] | None = None,
        chunks: list[bytes] | None = None,
        *,
        timeout_after_lines: bool = False,
    ) -> None:
        self._lines = list(lines or [])
        self._chunks = list(chunks or [])
        self._timeout_after_lines = timeout_after_lines

    async def readline(self) -> bytes:
        """Returns the next header line, EOF, or a phase-2 timeout signal."""
        if self._lines:
            return self._lines.pop(0)
        if self._timeout_after_lines:
            raise TimeoutError
        return b""

    async def read(self, _size: int = -1) -> bytes:
        """Returns the next progress chunk, or EOF when exhausted."""
        if self._chunks:
            return self._chunks.pop(0)
        return b""


class FakeProc:
    """Minimal ``asyncio.subprocess.Process`` stand-in."""

    def __init__(
        self,
        stdout: FakeStdout,
        *,
        returncode: int = 0,
        stderr: bytes = b"",
        on_exec: Callable[[list[str]], None] | None = None,
    ) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self._stderr = stderr
        self._on_exec = on_exec
        self.killed = False
        self.cmd: list[str] = []

    def kill(self) -> None:
        """Records termination instead of signalling a real process."""
        self.killed = True

    async def wait(self) -> int:
        """Returns the scripted exit code."""
        return self.returncode

    async def communicate(self) -> tuple[bytes, bytes]:
        """Returns scripted stderr (stdout is consumed incrementally)."""
        return b"", self._stderr


def _install_fake_proc(
    monkeypatch: pytest.MonkeyPatch,
    proc: FakeProc,
    captured: list[list[str]],
) -> None:
    async def _fake_exec(*args: object, **_kwargs: object) -> FakeProc:
        cmd = [str(a) for a in args]
        captured.append(cmd)
        proc.cmd = cmd
        if proc._on_exec is not None:
            proc._on_exec(cmd)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)


@pytest.mark.asyncio
class TestZipPath:
    async def test_missing_source_raises_without_spawning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[list[str]] = []
        _install_fake_proc(monkeypatch, FakeProc(FakeStdout()), captured)
        with pytest.raises(FileNotFoundError):
            await zip_path(tmp_path / "missing.txt", tmp_path / "out.zip")
        assert captured == []

    async def test_command_uses_stored_mode_and_unlinks_existing_dest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "data.txt"
        source.write_text("payload", encoding="utf-8")
        dest = tmp_path / "data.zip"
        dest.write_bytes(b"stale archive")
        captured: list[list[str]] = []
        _install_fake_proc(monkeypatch, FakeProc(FakeStdout()), captured)

        await zip_path(source, dest)

        assert captured == [["7z", "a", "-mx=0", str(dest), str(source), "-bsp1", "-bse1", "-bb3"]]
        assert not dest.exists()  # pre-existing archive unlinked before spawning

    async def test_password_flag_added_only_when_supplied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "data.txt"
        source.write_text("payload", encoding="utf-8")
        captured: list[list[str]] = []
        _install_fake_proc(monkeypatch, FakeProc(FakeStdout()), captured)

        await zip_path(source, tmp_path / "data.zip", password="s3cret")

        assert "-ps3cret" in captured[0]


@pytest.mark.asyncio
class TestRun7zOutcomes:
    async def test_password_prompt_kills_and_raises_required(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "locked.zip"
        source.write_bytes(b"x")
        proc = FakeProc(FakeStdout(lines=[b"Enter password (if any) :\n"]))
        _install_fake_proc(monkeypatch, proc, [])

        with pytest.raises(ArchivePasswordRequired):
            await zip_path(source, tmp_path / "out.zip")
        assert proc.killed is True

    async def test_wrong_password_line_raises_wrong(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "locked.zip"
        source.write_bytes(b"x")
        proc = FakeProc(FakeStdout(lines=[b"Wrong password\n"]))
        _install_fake_proc(monkeypatch, proc, [])

        with pytest.raises(ArchivePasswordWrong):
            await zip_path(source, tmp_path / "out.zip", password="bad")
        assert proc.killed is True

    async def test_nonzero_exit_raises_with_stderr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "data.txt"
        source.write_text("x", encoding="utf-8")
        proc = FakeProc(FakeStdout(), returncode=2, stderr=b"boom\n")
        _install_fake_proc(monkeypatch, proc, [])

        with pytest.raises(RuntimeError, match=r"7z exited with code 2: boom"):
            await zip_path(source, tmp_path / "out.zip")

    async def test_progress_percentages_parsed_with_byte_counts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "data.txt"
        source.write_text("x", encoding="utf-8")
        stdout = FakeStdout(
            lines=[b"Physical Size = 1000\n"],
            chunks=[b"   10%", b" 50%", b"100%\n"],
            timeout_after_lines=True,
        )
        proc = FakeProc(stdout)
        _install_fake_proc(monkeypatch, proc, [])
        seen: list[ProgressInfo] = []

        async def _on_progress(info: ProgressInfo) -> None:
            seen.append(info)

        await zip_path(source, tmp_path / "out.zip", on_progress=_on_progress)

        assert [p.pct for p in seen] == [10, 50, 100]
        assert [p.bytes_done for p in seen] == [100, 500, 1000]
        assert all(p.total_bytes == 1000 for p in seen)
        assert all(p.speed >= 0 for p in seen)


def _extract_on_exec(filenames: list[str]) -> Callable[[list[str]], None]:
    def _create(cmd: list[str]) -> None:
        out_arg = next(a for a in cmd if a.startswith("-o"))
        out_dir = Path(out_arg[2:])
        for name in filenames:
            (out_dir / name).write_text(name, encoding="utf-8")

    return _create


@pytest.mark.asyncio
class TestUnzipArchive:
    async def test_missing_archive_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            await unzip_archive(tmp_path / "nope.zip", tmp_path)

    async def test_single_entry_moved_into_output_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        archive = tmp_path / "hello.zip"
        archive.write_bytes(b"x")
        proc = FakeProc(FakeStdout(), on_exec=_extract_on_exec(["hello.txt"]))
        captured: list[list[str]] = []
        _install_fake_proc(monkeypatch, proc, captured)

        result = await unzip_archive(archive, tmp_path)

        assert result == tmp_path / "hello.txt"
        assert result.read_text(encoding="utf-8") == "hello.txt"
        assert "-aot" in captured[0]
        assert not list(tmp_path.glob(".unzip_*"))

    async def test_multiple_entries_grouped_under_archive_stem(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        archive = tmp_path / "bundle.zip"
        archive.write_bytes(b"x")
        proc = FakeProc(FakeStdout(), on_exec=_extract_on_exec(["a.txt", "b.txt"]))
        _install_fake_proc(monkeypatch, proc, [])

        result = await unzip_archive(archive, tmp_path)

        assert result == tmp_path / "bundle"
        assert sorted(p.name for p in result.iterdir()) == ["a.txt", "b.txt"]
        assert not list(tmp_path.glob(".unzip_*"))

    async def test_failure_cleans_up_temp_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        archive = tmp_path / "bundle.zip"
        archive.write_bytes(b"x")
        proc = FakeProc(FakeStdout(), returncode=1, stderr=b"corrupt\n")
        _install_fake_proc(monkeypatch, proc, [])

        with pytest.raises(RuntimeError, match="code 1"):
            await unzip_archive(archive, tmp_path)
        assert not list(tmp_path.glob(".unzip_*"))

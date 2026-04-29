"""Async archive compression and extraction helpers backed by ``7z``.

Public interface
----------------
- :func:`zip_path` — compress a file or directory into a ``.zip`` archive.
- :func:`unzip_archive` — extract an archive into a destination directory.

Backend
-------
All operations delegate to the ``7z`` CLI via ``asyncio.create_subprocess_exec``,
which keeps the event loop fully non-blocking throughout.  Progress lines emitted
by ``7z`` on stdout (via ``-bsp1``) are parsed and forwarded to an optional
``on_progress`` callback on every percentage change, carrying exact byte counts
and instantaneous speed information.
"""

import asyncio
import re
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import NamedTuple


class ProgressInfo(NamedTuple):
    """Snapshot of archive operation progress at a single point in time.

    Attributes:
        pct: Completion percentage (0-100).
        bytes_done: Bytes processed so far; 0 if not yet reported by 7z.
        total_bytes: Total bytes to process; 0 if not yet known.
        speed: Instantaneous bytes per second between the last two ticks; 0.0
            if there is insufficient data to compute a meaningful value.
    """

    pct: int
    bytes_done: int
    total_bytes: int
    speed: float


# Matches 7z's "-bsp1" progress lines, e.g. "  42% 12345678 - file.txt"
_PROGRESS_RE: re.Pattern[str] = re.compile(r"^\s*(\d+)%(?:\s+(\d+))?")

# Matches total-size header lines emitted before processing begins.
_SIZE_RE: re.Pattern[str] = re.compile(
    r"(?:Physical Size|Uncompressed Size)\s*=\s*(\d+)", re.IGNORECASE
)


async def _run_7z(
    cmd: list[str],
    on_progress: Callable[[ProgressInfo], Awaitable[None]] | None,
) -> None:
    """Runs a ``7z`` command, streaming stdout in chunks and parsing progress.

    ``-bsp1`` and ``-bse1`` flags must be included in *cmd* so that both
    progress and error output are routed to stdout.  Progress is read in raw
    chunks (not line-by-line) because 7z terminates progress lines with ``\\r``
    rather than ``\\n`` when stdout is piped; ``readline()`` would block until
    EOF.

    Args:
        cmd: Full argument list starting with ``"7z"``.
        on_progress: Optional async callback invoked with a
            :class:`ProgressInfo` whenever 7z reports a new percentage.

    Returns:
        None

    Raises:
        RuntimeError: If ``7z`` exits with a non-zero return code.
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stdout is not None  # guaranteed by stdout=PIPE

    total_bytes: int = 0
    last_pct: int = -1
    last_bytes: int = 0
    last_tick: float = time.monotonic()
    # Partial-line buffer: 7z emits progress via \r (not \n), so readline()
    # would block until EOF.  We read raw chunks and split on both delimiters.
    buf: bytes = b""

    async def _handle_line(raw: bytes) -> None:
        nonlocal total_bytes, last_pct, last_bytes, last_tick

        line = raw.decode(errors="replace").strip()
        if not line:
            return

        # Detect total-size header lines (appear before processing starts).
        size_match = _SIZE_RE.search(line)
        if size_match:
            candidate = int(size_match.group(1))
            if candidate > total_bytes:
                total_bytes = candidate
            return

        if on_progress is None or b"%" not in raw:
            return

        prog_match = _PROGRESS_RE.match(line)
        if not prog_match:
            return

        pct = int(prog_match.group(1))
        if pct == last_pct:
            return
        last_pct = pct

        if prog_match.group(2) is not None:
            bytes_done = int(prog_match.group(2))
        elif total_bytes:
            bytes_done = int(pct / 100 * total_bytes)
        else:
            bytes_done = 0

        now = time.monotonic()
        dt = now - last_tick
        speed = (bytes_done - last_bytes) / dt if dt > 0 and bytes_done >= last_bytes else 0.0
        last_bytes = bytes_done
        last_tick = now

        await on_progress(ProgressInfo(pct, bytes_done, total_bytes, speed))

    while True:
        try:
            chunk = await asyncio.wait_for(proc.stdout.read(4096), timeout=5.0)
        except TimeoutError:
            # No output for 5 s — loop again unless the process already exited.
            if proc.returncode is not None:
                break
            continue
        if not chunk:  # b"" = EOF
            break

        buf += chunk
        # Split on \r or \n so that carriage-return progress lines are handled.
        parts = re.split(rb"[\r\n]", buf)
        buf = parts[-1]  # keep any incomplete trailing fragment
        for raw_line in parts[:-1]:
            await _handle_line(raw_line)

    # Flush any remaining fragment that lacked a terminator.
    if buf:
        await _handle_line(buf)

    _, stderr_bytes = await proc.communicate()
    if proc.returncode != 0:
        try:
            err = stderr_bytes.decode().strip()
        except UnicodeDecodeError:
            err = repr(stderr_bytes)
        raise RuntimeError(f"7z exited with code {proc.returncode}: {err}")


async def zip_path(
    source: Path,
    dest_zip: Path,
    password: str | None = None,
    on_progress: Callable[[ProgressInfo], Awaitable[None]] | None = None,
) -> None:
    """Compresses a file or directory into a ``.zip`` archive via ``7z``.

    Args:
        source: File or directory to compress.
        dest_zip: Destination path for the new ``.zip`` file.
        password: Optional encryption password.  Omitted from the command
            when ``None``.
        on_progress: Optional async callback invoked with a
            :class:`ProgressInfo` on each progress update.

    Returns:
        None

    Raises:
        FileNotFoundError: If ``source`` does not exist.
        FileExistsError: If ``dest_zip`` already exists.
        RuntimeError: If ``7z`` exits with a non-zero return code.
    """
    if not source.exists():
        raise FileNotFoundError(f"Source path does not exist: {source}")
    if dest_zip.exists():
        raise FileExistsError(f"Destination archive already exists: {dest_zip}")

    cmd: list[str] = ["7z", "a", "-mx=0"]
    if password:
        cmd.append(f"-p{password}")
    cmd += [str(dest_zip), str(source), "-bsp1", "-bse1", "-bb3"]

    await _run_7z(cmd, on_progress)


async def unzip_archive(
    archive: Path,
    output_dir: Path,
    password: str | None = None,
    on_progress: Callable[[ProgressInfo], Awaitable[None]] | None = None,
) -> Path:
    """Extracts an archive into ``output_dir`` with smart single-entry detection.

    The archive is first extracted into a uniquely named temporary directory
    inside ``output_dir``.  The top-level entries are then inspected:

    - **1 entry** — the single file or folder is moved directly into
      ``output_dir`` (e.g. ``output_dir/file.txt`` or ``output_dir/mydir/``).
    - **Multiple entries** — the temporary directory is renamed to
      ``output_dir/<archive stem>`` so all entries are grouped together.

    The temporary directory is always cleaned up on error.

    Args:
        archive: Path to the archive file to extract.
        output_dir: Directory inside which the result will be placed.  Usually
            ``archive.parent``.  Must already exist.
        password: Optional password for encrypted archives.  Omitted from the
            command when ``None``.
        on_progress: Optional async callback invoked with a
            :class:`ProgressInfo` on each progress update.

    Returns:
        Path to the extracted file or directory.

    Raises:
        FileNotFoundError: If ``archive`` does not exist.
        FileExistsError: If the final destination path already exists.
        RuntimeError: If ``7z`` exits with a non-zero return code.
    """
    if not archive.exists():
        raise FileNotFoundError(f"Archive does not exist: {archive}")

    tmp_dir = Path(
        await asyncio.to_thread(
            tempfile.mkdtemp,
            dir=str(output_dir),
            prefix=f".unzip_{archive.stem}_",
        )
    )
    try:
        cmd: list[str] = ["7z", "x"]
        if password:
            cmd.append(f"-p{password}")
        cmd += [
            str(archive),
            f"-o{tmp_dir}",
            "-aot",
            "-xr!@PaxHeader",
            "-bsp1",
            "-bse1",
            "-bb3",
        ]

        await _run_7z(cmd, on_progress)

        def _list_entries() -> list[Path]:
            return list(tmp_dir.iterdir())

        entries: list[Path] = await asyncio.to_thread(_list_entries)

        if len(entries) == 1:
            final = output_dir / entries[0].name
            if final.exists():
                raise FileExistsError(f"Output already exists: {final.name}")
            await asyncio.to_thread(shutil.move, str(entries[0]), str(final))
            await asyncio.to_thread(tmp_dir.rmdir)
        else:
            final = output_dir / archive.stem
            if final.exists():
                raise FileExistsError(f"Output folder already exists: {final.name}")
            await asyncio.to_thread(tmp_dir.rename, final)

        return final
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

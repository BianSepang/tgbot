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


class ArchivePasswordError(RuntimeError):
    """Base class for archive password failures."""


class ArchivePasswordRequired(ArchivePasswordError):
    """Raised when 7z prompts for a password that was not supplied."""


class ArchivePasswordWrong(ArchivePasswordError):
    """Raised when 7z rejects the supplied password."""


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


# Matches total-size header lines emitted before processing begins.
# Group 1: Physical/Uncompressed Size = N  (extraction headers)
# Group 2: N bytes (  (zip "Add new data" lines, no Physical Size header)
_SIZE_RE: re.Pattern[str] = re.compile(
    r"(?:Physical Size|Uncompressed Size)\s*=\s*(\d+)"
    r"|,\s*(\d+)\s+bytes\s+\(",
    re.IGNORECASE,
)


async def _run_7z(
    cmd: list[str],
    on_progress: Callable[[ProgressInfo], Awaitable[None]] | None,
) -> None:
    """Runs a ``7z`` command using a two-phase stdout reading strategy.

    ``-bsp1`` and ``-bse1`` flags must be included in *cmd* to route both
    progress and error output to stdout.

    **Phase 1 — header extraction:** ``readline()`` with a 2-second timeout
    collects the ``\\n``-terminated info lines (e.g. ``Physical Size = N``)
    that precede the progress phase.  Once 7z enters the progress phase it
    writes *all* percentage tokens on a single ``\\n``-terminated line,
    using ``\\x08`` (BS) sequences for in-place terminal updates.
    ``readline()`` would then block for the entire operation; the timeout
    detects this and hands off to Phase 2.

    **Phase 2 — progress extraction:** reads 256-byte chunks and scans for
    ``%`` as the token delimiter.  Each token immediately before ``%``
    contains the percentage as its trailing digit sequence.

    Args:
        cmd: Full argument list starting with ``"7z"``.
        on_progress: Optional async callback invoked with a
            :class:`ProgressInfo` whenever 7z reports a new percentage.

    Returns:
        None

    Raises:
        ArchivePasswordRequired: If 7z prompts for a password that was not
            supplied.
        ArchivePasswordWrong: If 7z rejects the supplied password.
        RuntimeError: If ``7z`` exits with a non-zero return code.
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
    )
    assert proc.stdout is not None  # guaranteed by stdout=PIPE

    total_bytes: int = 0
    last_pct: int = -1
    last_bytes: int = 0
    last_tick: float = time.monotonic()

    # ------------------------------------------------------------------
    # Phase 1: readline() with a short timeout to collect size headers.
    # ------------------------------------------------------------------
    phase1_eof: bool = False
    while True:
        try:
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=2.0)
        except TimeoutError:
            # Progress stream started (single long line).  Hand off to Phase 2.
            break
        if not raw:
            phase1_eof = True
            break
        line = raw.decode(errors="replace").strip()
        # Detect password prompts/errors before any processing begins.
        line_lower = line.lower()
        if "enter password" in line_lower:
            proc.kill()
            await proc.wait()
            raise ArchivePasswordRequired(
                "Archive is password-protected but no password was supplied."
            )
        if "wrong password" in line_lower:
            proc.kill()
            await proc.wait()
            raise ArchivePasswordWrong("Incorrect password.")
        size_match = _SIZE_RE.search(line)
        if size_match:
            raw_val = size_match.group(1) or size_match.group(2)
            if raw_val is not None:
                candidate = int(raw_val)
                if candidate > total_bytes:
                    total_bytes = candidate

    # ------------------------------------------------------------------
    # Phase 2: scan chunks for '%' as the percentage-token delimiter.
    # ------------------------------------------------------------------
    if on_progress is not None and not phase1_eof:
        buf: bytes = b""
        while True:
            try:
                chunk = await asyncio.wait_for(proc.stdout.read(256), timeout=60.0)
            except TimeoutError:
                break
            if not chunk:
                break
            buf += chunk
            while b"%" in buf:
                pct_idx = buf.index(b"%")
                token = buf[:pct_idx]
                buf = buf[pct_idx + 1 :]
                # Strip trailing whitespace and BS/control chars; the trailing
                # digit sequence is the percentage value.
                stripped = token.rstrip(b" \t\r\n\x08\x0b\x0c")
                m = re.search(rb"(\d+)$", stripped)
                if m:
                    pct = int(m.group(1))
                    if 0 <= pct <= 100 and pct != last_pct:
                        last_pct = pct
                        bytes_done = int(pct / 100 * total_bytes) if total_bytes else 0
                        now = time.monotonic()
                        dt = now - last_tick
                        speed = (
                            (bytes_done - last_bytes) / dt
                            if dt > 0 and bytes_done >= last_bytes
                            else 0.0
                        )
                        last_bytes = bytes_done
                        last_tick = now
                        await on_progress(ProgressInfo(pct, bytes_done, total_bytes, speed))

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
        RuntimeError: If ``7z`` exits with a non-zero return code.
    """
    if not source.exists():
        raise FileNotFoundError(f"Source path does not exist: {source}")
    if dest_zip.exists():
        await asyncio.to_thread(dest_zip.unlink)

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
                await asyncio.to_thread(shutil.rmtree, str(final), True)
            await asyncio.to_thread(shutil.move, str(entries[0]), str(final))
            await asyncio.to_thread(tmp_dir.rmdir)
        else:
            final = output_dir / archive.stem
            if final.exists():
                await asyncio.to_thread(shutil.rmtree, str(final), True)
            await asyncio.to_thread(tmp_dir.rename, final)

        return final
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

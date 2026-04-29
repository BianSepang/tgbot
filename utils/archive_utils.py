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
``on_progress`` callback on every percentage change.
"""

import asyncio
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path


async def _run_7z(
    cmd: list[str],
    on_progress: Callable[[str], Awaitable[None]] | None,
) -> None:
    """Runs a ``7z`` command, streaming stdout line-by-line for progress.

    ``-bsp1`` and ``-bse1`` flags must be included in *cmd* so that both
    progress and error output are routed to stdout, preventing stderr-buffer
    deadlocks when stdout is consumed line-by-line.

    Args:
        cmd: Full argument list starting with ``"7z"``.
        on_progress: Optional async callback invoked with a percentage string
            (e.g. ``"42%"``) whenever 7z reports a new percentage on stdout.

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

    last_pct = ""
    while True:
        try:
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=5.0)
        except TimeoutError:
            # No output for 5 s; loop again unless the process already exited.
            if proc.returncode is not None:
                break
            continue
        if not raw:  # b"" = EOF
            break
        if on_progress is not None and b"%" in raw:
            line = raw.decode(errors="replace").strip()
            # 7z progress lines: "  42% - filename.txt" or "100%"
            pct_str = line.split("%")[0].rsplit(" ", 1)[-1].strip()
            if pct_str.isdigit() and pct_str != last_pct:
                last_pct = pct_str
                await on_progress(f"{pct_str}%")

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
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    """Compresses a file or directory into a ``.zip`` archive via ``7z``.

    Args:
        source: File or directory to compress.
        dest_zip: Destination path for the new ``.zip`` file.
        password: Optional encryption password.  Omitted from the command
            when ``None``.
        on_progress: Optional async callback invoked with a percentage string
            on each progress update (e.g. ``"42%"``).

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
    on_progress: Callable[[str], Awaitable[None]] | None = None,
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
        on_progress: Optional async callback invoked with a percentage string
            on each progress update (e.g. ``"42%"``).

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

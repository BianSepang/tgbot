"""Async archive compression and extraction helpers backed by ``patool``.

Public interface
----------------
- :func:`zip_path` — compress a file or directory into a ``.zip`` archive.
- :func:`unzip_archive` — extract an archive into a destination directory.

Backend
-------
All operations delegate to ``patoolib``, which supports a wide range of archive
formats (zip, tar, tar.gz, rar, 7z, and many more) by dispatching to the
appropriate system tool.  Every ``patoolib`` call is synchronous and is therefore
wrapped in ``asyncio.to_thread`` to avoid blocking the event loop.

Planned extension points
------------------------
A future ``ArchiveFormat`` enum and a generic dispatcher may be added here to
allow callers to request a specific format without hard-coding file extensions:

.. code-block:: python

    class ArchiveFormat(enum.Enum):
        ZIP = "zip"
        TAR_GZ = "tar.gz"
        TAR_BZ2 = "tar.bz2"
        SEVEN_ZIP = "7z"

    async def compress(source: Path, dest: Path, fmt: ArchiveFormat) -> None: ...
    async def extract(archive: Path, dest_dir: Path) -> None: ...
"""

import asyncio
import os
import shutil
import tempfile
from pathlib import Path

import patoolib
from patoolib.util import PatoolError as PatoolError

# Serialises zip_path calls because _build_zip temporarily changes the process
# working directory via os.chdir, which is not safe to do concurrently.
_zip_lock: asyncio.Lock = asyncio.Lock()


async def zip_path(source: Path, dest_zip: Path) -> None:
    """Compresses a file or directory into a ``.zip`` archive via patool.

    The archive is created with ``patoolib.create_archive``.  To avoid
    embedding absolute filesystem paths inside the archive, the call is made
    with the working directory temporarily set to ``source.parent`` so that
    only ``source.name`` is recorded.  A module-level lock serialises
    concurrent calls because ``os.chdir`` is process-wide.

    Args:
        source: File or directory to compress.
        dest_zip: Destination path for the new ``.zip`` file.

    Returns:
        None

    Raises:
        FileNotFoundError: If ``source`` does not exist.
        FileExistsError: If ``dest_zip`` already exists.
        patoolib.PatoolError: On any patool-level error during creation.
    """
    if not source.exists():
        raise FileNotFoundError(f"Source path does not exist: {source}")
    if dest_zip.exists():
        raise FileExistsError(f"Destination archive already exists: {dest_zip}")

    def _build_zip() -> None:
        old_cwd = os.getcwd()
        try:
            os.chdir(str(source.parent))
            patoolib.create_archive(
                str(dest_zip),
                (source.name,),
                verbosity=0,
                interactive=False,
            )
        finally:
            os.chdir(old_cwd)

    async with _zip_lock:
        await asyncio.to_thread(_build_zip)


async def unzip_archive(archive: Path, output_dir: Path) -> Path:
    """Extracts an archive into ``output_dir`` with smart single-entry detection.

    The archive is first extracted into a uniquely named temporary directory
    inside ``output_dir``.  The top-level entries are then inspected:

    - **1 entry** — the single file or folder is moved directly into
      ``output_dir`` (e.g. ``output_dir/file.txt`` or ``output_dir/mydir/``).
    - **Multiple entries** — the temporary directory is renamed to
      ``output_dir/<archive stem>`` so all entries are grouped together.

    The temporary directory is always cleaned up, even on error.

    Args:
        archive: Path to the archive file to extract.
        output_dir: Directory inside which the result will be placed.  Usually
            ``archive.parent``.  Must already exist.

    Returns:
        Path to the extracted file or directory.

    Raises:
        FileNotFoundError: If ``archive`` does not exist.
        FileExistsError: If the final destination path already exists.
        patoolib.PatoolError: On any patool-level error during extraction.
    """
    if not archive.exists():
        raise FileNotFoundError(f"Archive does not exist: {archive}")

    def _extract() -> Path:
        tmp_dir = Path(tempfile.mkdtemp(dir=str(output_dir), prefix=f".unzip_{archive.stem}_"))
        try:
            patoolib.extract_archive(
                str(archive),
                outdir=str(tmp_dir),
                verbosity=0,
                interactive=False,
            )
            entries = list(tmp_dir.iterdir())

            if len(entries) == 1:
                final = output_dir / entries[0].name
                if final.exists():
                    raise FileExistsError(f"Output already exists: {final.name}")
                shutil.move(str(entries[0]), str(final))
                tmp_dir.rmdir()
            else:
                final = output_dir / archive.stem
                if final.exists():
                    raise FileExistsError(f"Output folder already exists: {final.name}")
                tmp_dir.rename(final)

            return final
        except BaseException:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    return await asyncio.to_thread(_extract)

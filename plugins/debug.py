"""Admin debug commands: /eval (alias /ev) and /shell (alias /sh)."""

import asyncio
import io
import os
import re
import sys
import time
import traceback
from typing import Any

from meval import meval
from pyrogram import Client

from core.filters import admin_filter
from core.handler import command
from core.message import SafeMessage


def _fmt_elapsed(seconds: float) -> str:
    """Format a duration in seconds to a human-readable string.

    Args:
        seconds: Elapsed time in fractional seconds.

    Returns:
        A string like ``"4.20ms"`` for durations under one second,
        or ``"1.23s"`` otherwise.
    """
    if seconds < 1.0:
        return f"{seconds * 1000:.2f}ms"
    return f"{seconds:.2f}s"


@command(
    "eval",
    category="Admin",
    description="[Admin] Evaluate a Python code snippet.",
    plugin="debug",
    usage="<code snippet>",
    aliases=["ev"],
    extra_filters=admin_filter,
)
async def eval_handler(client: Client, message: SafeMessage) -> None:
    """Evaluates a Python code snippet and sends back the result.

    Captures ``print()`` output and the return value of the snippet.
    On error, strips internal traceback frames and shows only user-code
    frames. Outputs longer than 4 096 characters are uploaded as a file.

    Args:
        client: Active bot client, injected into the eval context.
        message: Command message containing the code snippet to evaluate.

    Returns:
        None
    """
    raw = message.text or ""
    parts = raw.split(None, 1)
    if len(parts) < 2:
        await message.reply_text("**Usage:** `/eval <code snippet>`")
        return

    code = parts[1]
    out_buf = io.StringIO()

    async def send(*args: object, **kwargs: object) -> SafeMessage:
        text = str(args[0]) if args else ""
        return await message.reply_text(text, **kwargs)  # type: ignore[arg-type]

    def _print(*args: object, **kwargs: object) -> None:
        if "file" not in kwargs:
            kwargs["file"] = out_buf  # type: ignore[assignment]
        print(*args, **kwargs)  # type: ignore[arg-type]

    eval_vars: dict[str, Any] = {
        "client": client,
        "message": message,
        "msg": message,
        "asyncio": asyncio,
        "os": os,
        "re": re,
        "sys": sys,
        "send": send,
        "print": _print,
        "stdout": out_buf,
    }

    async def _eval() -> tuple[str, object | None]:
        try:
            return "", await meval(code, globals(), **eval_vars)
        except Exception as exc:  # noqa: BLE001
            tb = traceback.extract_tb(exc.__traceback__)
            first_idx = next(
                (
                    i
                    for i, f in enumerate(tb)
                    if f.filename == "<string>"
                    or f.filename.endswith("ast.py")
                ),
                -1,
            )
            stripped = tb[first_idx:] if first_idx != -1 else tb
            formatted = "".join(traceback.format_list(stripped))
            formatted += f"{type(exc).__name__}: {exc}"
            return "⚠️ Error executing snippet\n\n", formatted

    before = time.perf_counter()
    prefix, result = await _eval()
    elapsed = time.perf_counter() - before

    if not out_buf.getvalue() or result is not None:
        print(result, file=out_buf)

    out = out_buf.getvalue().rstrip("\n")
    el_str = _fmt_elapsed(elapsed)

    respond_text = (
        f"{prefix}**Input:**\n```python\n{code}\n```\n\n"
        f"**Output:**\n```\n{out}\n```\n"
        f"Time: {el_str}"
    )

    if len(respond_text) > 4096:
        out_bytes = io.BytesIO(out.encode())
        out_bytes.name = "eval.txt"
        await message._msg.reply_document(  # pyright: ignore[reportPrivateUsage]
            document=out_bytes,
            caption=code,
            disable_notification=True,
        )
        return

    await message.reply_text(respond_text)


@command(
    "shell",
    category="Admin",
    description="[Admin] Run a shell command.",
    plugin="debug",
    usage="<shell command>",
    aliases=["sh"],
    extra_filters=admin_filter,
)
async def shell_handler(client: Client, message: SafeMessage) -> None:
    """Runs a shell command asynchronously and returns the combined output.

    Uses ``asyncio.create_subprocess_shell`` with a 120-second timeout.
    Outputs longer than 4 096 characters are uploaded as a file.

    Args:
        client: Active bot client (unused; received only to match handler signature).
        message: Command message containing the shell snippet to execute.

    Returns:
        None
    """
    del client
    raw = message.text or ""
    parts = raw.split(None, 1)
    if len(parts) < 2:
        await message.reply_text("**Usage:** `/shell <command>`")
        return

    snip = parts[1]
    status_msg = await message.reply_text("Running snippet...")

    proc: asyncio.subprocess.Process | None = None
    stdout_bytes: bytes = b""
    before = time.perf_counter()

    try:
        proc = await asyncio.create_subprocess_shell(
            snip,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout_bytes, _ = await asyncio.wait_for(
            proc.communicate(),
            timeout=120.0,
        )
    except asyncio.TimeoutError:
        if proc is not None:
            proc.kill()
            await proc.communicate()
        elapsed = time.perf_counter() - before
        await status_msg.edit_text(
            f"**Input:**\n```bash\n{snip}\n```\n\n"
            f"**Output:**\n🕑 Command timed out after 2 minutes.\n"
            f"Time: {_fmt_elapsed(elapsed)}"
        )
        return
    except (FileNotFoundError, OSError) as exc:
        elapsed = time.perf_counter() - before
        await status_msg.edit_text(
            f"**Input:**\n```bash\n{snip}\n```\n\n"
            f"**Output:**\n⚠️ Error: `{exc}`\n"
            f"Time: {_fmt_elapsed(elapsed)}"
        )
        return

    elapsed = time.perf_counter() - before
    assert proc is not None
    assert proc.returncode is not None
    ret_code: int = proc.returncode
    stdout_str = stdout_bytes.decode(errors="replace").rstrip("\n")
    out = stdout_str or "[no output]"
    err_str = f"\n⚠️ Return code: {ret_code}" if ret_code != 0 else ""
    el_str = _fmt_elapsed(elapsed)

    respond_text = (
        f"**Input:**\n```bash\n{snip}\n```\n\n"
        f"**Output:**\n```\n{out}\n```{err_str}\n"
        f"Time: {el_str}"
    )

    if len(respond_text) > 4096:
        out_file = io.BytesIO(out.encode())
        out_file.name = "shell.txt"
        await message._msg.reply_document(  # pyright: ignore[reportPrivateUsage]
            document=out_file,
            caption=snip,
            disable_notification=True,
        )
        return

    await status_msg.edit_text(respond_text)

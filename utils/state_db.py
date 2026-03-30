"""SQLite-backed persistence layer for command/plugin enabled state.

Uses ``aiosqlite`` for fully non-blocking database access so the asyncio
event loop is never stalled by I/O.
"""

import logging
from pathlib import Path

import aiosqlite

from utils.help_registry import PLUGIN_COMMANDS_MAP

logger = logging.getLogger(__name__)

_DB_PATH = Path(__file__).parent.parent / "bot_state.db"

_conn: aiosqlite.Connection | None = None

PROTECTED_COMMANDS: frozenset[str] = frozenset(
    {
        "enable",
        "disable",
        "help",
        "start",
        "shutdown",
        "restart",
        "plugins",
    }
)


async def _get_conn() -> aiosqlite.Connection:
    """Returns the module-level aiosqlite connection, opening it lazily.

    Returns:
        The shared ``aiosqlite.Connection`` instance.
    """
    global _conn  # noqa: PLW0603
    if _conn is None:
        _conn = await aiosqlite.connect(_DB_PATH)
    return _conn


async def close_db() -> None:
    """Closes the shared aiosqlite connection and resets module state.

    Safe to call even if the connection was never opened.

    Returns:
        None
    """
    global _conn  # noqa: PLW0603
    if _conn is not None:
        await _conn.close()
        _conn = None


async def init_db() -> None:
    """Initialises the SQLite database and creates required tables if absent.

    Must be called once at bot startup, before any plugin handlers run.

    Returns:
        None
    """
    conn = await _get_conn()
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS disabled_commands (
            command TEXT PRIMARY KEY
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS disabled_plugins (
            plugin TEXT PRIMARY KEY
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS restart_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL
        )
        """
    )
    await conn.commit()


def _is_plugin_all_protected(plugin: str) -> bool:
    """Returns True if every primary command in the plugin is protected.

    A plugin whose entire command list consists of protected commands can
    never be meaningfully disabled, so disable operations are no-ops.

    Args:
        plugin: Plugin key to evaluate.

    Returns:
        True when all commands are in PROTECTED_COMMANDS, False otherwise.
    """
    cmds = PLUGIN_COMMANDS_MAP.get(plugin, [])
    return bool(cmds) and all(cmd in PROTECTED_COMMANDS for cmd in cmds)


# ---------------------------------------------------------------------------
# Command state
# ---------------------------------------------------------------------------


async def is_command_enabled(command: str) -> bool:
    """Checks whether a command is currently enabled.

    Protected commands always return True regardless of database state.

    Args:
        command: Command name without the slash prefix.

    Returns:
        True if the command is enabled, False if it has been disabled.
    """
    if command in PROTECTED_COMMANDS:
        return True
    try:
        conn = await _get_conn()
        async with conn.execute(
            "SELECT 1 FROM disabled_commands WHERE command = ?",
            (command,),
        ) as cursor:
            row = await cursor.fetchone()
        return row is None
    except Exception:
        logger.exception(
            "DB read failed for is_command_enabled(%r); defaulting to True",
            command,
        )
        return True


async def disable_command(command: str) -> None:
    """Disables a command globally.

    Silently no-ops if the command is in PROTECTED_COMMANDS.

    Args:
        command: Command name without the slash prefix.

    Returns:
        None
    """
    if command in PROTECTED_COMMANDS:
        return
    conn = await _get_conn()
    await conn.execute(
        "INSERT OR IGNORE INTO disabled_commands (command) VALUES (?)",
        (command,),
    )
    await conn.commit()


async def enable_command(command: str) -> None:
    """Re-enables a previously disabled command.

    Args:
        command: Command name without the slash prefix.

    Returns:
        None
    """
    conn = await _get_conn()
    await conn.execute(
        "DELETE FROM disabled_commands WHERE command = ?",
        (command,),
    )
    await conn.commit()


# ---------------------------------------------------------------------------
# Plugin state
# ---------------------------------------------------------------------------


async def is_plugin_enabled(plugin: str) -> bool:
    """Checks whether a plugin is currently enabled.

    Plugins whose entire command set is protected always return True.

    Args:
        plugin: Plugin key (e.g., "general", "ytdl").

    Returns:
        True if the plugin is enabled, False if it has been disabled.
    """
    if _is_plugin_all_protected(plugin):
        return True
    try:
        conn = await _get_conn()
        async with conn.execute(
            "SELECT 1 FROM disabled_plugins WHERE plugin = ?",
            (plugin,),
        ) as cursor:
            row = await cursor.fetchone()
        return row is None
    except Exception:
        logger.exception(
            "DB read failed for is_plugin_enabled(%r); defaulting to True",
            plugin,
        )
        return True


async def disable_plugin(plugin: str) -> None:
    """Disables an entire plugin globally.

    Silently no-ops if every command in the plugin is protected.

    Args:
        plugin: Plugin key (e.g., "general", "ytdl").

    Returns:
        None
    """
    if _is_plugin_all_protected(plugin):
        return
    conn = await _get_conn()
    await conn.execute(
        "INSERT OR IGNORE INTO disabled_plugins (plugin) VALUES (?)",
        (plugin,),
    )
    await conn.commit()


async def enable_plugin(plugin: str) -> None:
    """Re-enables a previously disabled plugin.

    Args:
        plugin: Plugin key (e.g., "general", "ytdl").

    Returns:
        None
    """
    conn = await _get_conn()
    await conn.execute(
        "DELETE FROM disabled_plugins WHERE plugin = ?",
        (plugin,),
    )
    await conn.commit()


# ---------------------------------------------------------------------------
# Bulk queries
# ---------------------------------------------------------------------------


async def get_all_disabled_commands() -> list[str]:
    """Returns all currently disabled command names.

    Returns:
        List of disabled command name strings.
    """
    conn = await _get_conn()
    async with conn.execute(
        "SELECT command FROM disabled_commands",
    ) as cursor:
        rows = await cursor.fetchall()
    return [row[0] for row in rows]


async def get_all_disabled_plugins() -> list[str]:
    """Returns all currently disabled plugin keys.

    Returns:
        List of disabled plugin key strings.
    """
    conn = await _get_conn()
    async with conn.execute(
        "SELECT plugin FROM disabled_plugins",
    ) as cursor:
        rows = await cursor.fetchall()
    return [row[0] for row in rows]


# ---------------------------------------------------------------------------
# Restart state
# ---------------------------------------------------------------------------


async def save_restart_message(chat_id: int, message_id: int) -> None:
    """Persists the chat and message IDs of the "Restarting…" reply.

    Uses INSERT OR REPLACE so any previous pending state is overwritten.
    The single allowed row is enforced by the ``id = 1`` CHECK constraint.

    Args:
        chat_id: Telegram chat ID where the restart command was issued.
        message_id: ID of the bot's "Restarting bot..." reply message.

    Returns:
        None
    """
    conn = await _get_conn()
    await conn.execute(
        """
        INSERT OR REPLACE INTO restart_state (id, chat_id, message_id)
        VALUES (1, ?, ?)
        """,
        (chat_id, message_id),
    )
    await conn.commit()


async def pop_restart_message() -> tuple[int, int] | None:
    """Reads and removes the pending restart state from the database.

    Returns:
        A ``(chat_id, message_id)`` tuple if a pending state exists,
        or ``None`` if no restart is pending.
    """
    conn = await _get_conn()
    async with conn.execute(
        "SELECT chat_id, message_id FROM restart_state WHERE id = 1"
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return None
    await conn.execute("DELETE FROM restart_state WHERE id = 1")
    await conn.commit()
    return (int(row[0]), int(row[1]))

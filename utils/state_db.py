"""SQLite-backed persistence layer for command/plugin enabled state."""

import sqlite3
from pathlib import Path

from utils.help_registry import PLUGIN_COMMANDS_MAP

_DB_PATH = Path(__file__).parent.parent / "bot_state.db"
_conn: sqlite3.Connection | None = None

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


def _get_conn() -> sqlite3.Connection:
    """Returns the shared SQLite connection, opening it lazily on first call.

    Returns:
        The open SQLite connection.
    """
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
    return _conn


def init_db() -> None:
    """Initialises the SQLite database and creates required tables if absent.

    Must be called once at bot startup, before any plugin handlers run.

    Returns:
        None
    """
    conn = _get_conn()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS disabled_commands (
            command TEXT PRIMARY KEY
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS disabled_plugins (
            plugin TEXT PRIMARY KEY
        )
        """
    )
    conn.commit()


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


def is_command_enabled(command: str) -> bool:
    """Checks whether a command is currently enabled.

    Protected commands always return True regardless of database state.

    Args:
        command: Command name without the slash prefix.

    Returns:
        True if the command is enabled, False if it has been disabled.
    """
    if command in PROTECTED_COMMANDS:
        return True
    conn = _get_conn()
    row = conn.execute(
        "SELECT 1 FROM disabled_commands WHERE command = ?",
        (command,),
    ).fetchone()
    return row is None


def disable_command(command: str) -> None:
    """Disables a command globally.

    Silently no-ops if the command is in PROTECTED_COMMANDS.

    Args:
        command: Command name without the slash prefix.

    Returns:
        None
    """
    if command in PROTECTED_COMMANDS:
        return
    conn = _get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO disabled_commands (command) VALUES (?)",
        (command,),
    )
    conn.commit()


def enable_command(command: str) -> None:
    """Re-enables a previously disabled command.

    Args:
        command: Command name without the slash prefix.

    Returns:
        None
    """
    conn = _get_conn()
    conn.execute(
        "DELETE FROM disabled_commands WHERE command = ?",
        (command,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Plugin state
# ---------------------------------------------------------------------------


def is_plugin_enabled(plugin: str) -> bool:
    """Checks whether a plugin is currently enabled.

    Plugins whose entire command set is protected always return True.

    Args:
        plugin: Plugin key (e.g., "general", "ytdl").

    Returns:
        True if the plugin is enabled, False if it has been disabled.
    """
    if _is_plugin_all_protected(plugin):
        return True
    conn = _get_conn()
    row = conn.execute(
        "SELECT 1 FROM disabled_plugins WHERE plugin = ?",
        (plugin,),
    ).fetchone()
    return row is None


def disable_plugin(plugin: str) -> None:
    """Disables an entire plugin globally.

    Silently no-ops if every command in the plugin is protected.

    Args:
        plugin: Plugin key (e.g., "general", "ytdl").

    Returns:
        None
    """
    if _is_plugin_all_protected(plugin):
        return
    conn = _get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO disabled_plugins (plugin) VALUES (?)",
        (plugin,),
    )
    conn.commit()


def enable_plugin(plugin: str) -> None:
    """Re-enables a previously disabled plugin.

    Args:
        plugin: Plugin key (e.g., "general", "ytdl").

    Returns:
        None
    """
    conn = _get_conn()
    conn.execute(
        "DELETE FROM disabled_plugins WHERE plugin = ?",
        (plugin,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Bulk queries
# ---------------------------------------------------------------------------


def get_all_disabled_commands() -> list[str]:
    """Returns all currently disabled command names.

    Returns:
        List of disabled command name strings.
    """
    conn = _get_conn()
    rows = conn.execute("SELECT command FROM disabled_commands").fetchall()
    return [row[0] for row in rows]


def get_all_disabled_plugins() -> list[str]:
    """Returns all currently disabled plugin keys.

    Returns:
        List of disabled plugin key strings.
    """
    conn = _get_conn()
    rows = conn.execute("SELECT plugin FROM disabled_plugins").fetchall()
    return [row[0] for row in rows]

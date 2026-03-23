"""Command help registry utilities."""

from typing import TypedDict


class CommandInfo(TypedDict):
    """Represents one command entry in the help menu."""

    command: str
    description: str
    plugin: str
    usage: str
    aliases: list[str]
    category: str


# Intentional process-level registry populated during plugin imports.
HELP_REGISTRY: dict[str, list[CommandInfo]] = {}

# Maps every command name (including aliases) to its plugin key.
COMMAND_PLUGIN_MAP: dict[str, str] = {}

# Maps every plugin key to the list of primary command names it owns.
PLUGIN_COMMANDS_MAP: dict[str, list[str]] = {}


def register_command(
    category: str,
    command: str,
    description: str,
    *,
    plugin: str,
    usage: str = "",
    aliases: list[str] | None = None,
) -> None:
    """Registers a command in the central help registry.

    Args:
        category: Category name for display grouping (e.g., "General" or "Admin").
        command: Command name without the slash prefix.
        description: Human-readable description shown in help output.
        plugin: Plugin/module key used for enable/disable (e.g., "general", "ytdl").
        usage: Usage hint string (e.g., "<url> [quality]"). Empty string if none.
        aliases: Alternative command names that also trigger this command.

    Returns:
        None
    """
    resolved_aliases = aliases or []

    if category not in HELP_REGISTRY:
        HELP_REGISTRY[category] = []

    HELP_REGISTRY[category].append(
        {
            "command": command,
            "description": description,
            "plugin": plugin,
            "usage": usage,
            "aliases": resolved_aliases,
            "category": category,
        },
    )

    # Populate lookup maps.
    COMMAND_PLUGIN_MAP[command] = plugin
    for alias in resolved_aliases:
        COMMAND_PLUGIN_MAP[alias] = plugin

    if plugin not in PLUGIN_COMMANDS_MAP:
        PLUGIN_COMMANDS_MAP[plugin] = []
    PLUGIN_COMMANDS_MAP[plugin].append(command)

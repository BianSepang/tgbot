"""Command help registry utilities."""

from typing import TypedDict


class CommandInfo(TypedDict):
    """Represents one command entry in the help menu."""

    command: str
    description: str


# Intentional process-level registry populated during plugin imports.
HELP_REGISTRY: dict[str, list[CommandInfo]] = {}


def register_command(category: str, command: str, description: str) -> None:
    """Registers a command in the central help registry.

    Args:
        category: Category name (for example, "General" or "Admin").
        command: Command name without the slash prefix.
        description: Human-readable description shown in help output.

    Returns:
        None
    """
    if category not in HELP_REGISTRY:
        HELP_REGISTRY[category] = []

    HELP_REGISTRY[category].append(
        {
            "command": command,
            "description": description,
        },
    )

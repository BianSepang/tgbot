from typing import Dict, List, TypedDict

class CommandInfo(TypedDict):
    command: str
    description: str

# Central registry: maps a category name to a list of commands and their descriptions
HELP_REGISTRY: Dict[str, List[CommandInfo]] = {}

def register_command(category: str, command: str, description: str) -> None:
    """
    Registers a command to the central help registry.
    
    :param category: The category to group this command under (e.g., 'General', 'Admin').
    :param command: The command name without the prefix (e.g., 'start').
    :param description: A short description of what the command does.
    """
    if category not in HELP_REGISTRY:
        HELP_REGISTRY[category] = []
        
    HELP_REGISTRY[category].append({
        "command": command,
        "description": description
    })

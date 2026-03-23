"""Custom reusable message filters for bot handlers."""

from core.config import ADMIN_IDS
from pyrogram import filters
from pyrogram.filters import Filter
from pyrogram.types import Message


# Custom admin filter
async def admin_filter_func(_, __, message: Message) -> bool:
    """Checks whether the incoming message is from an admin user.

    Args:
        _: Internal client instance provided by Pyrogram.
        __: Internal update object provided by Pyrogram.
        message: Incoming message to validate.

    Returns:
        True when sender is an admin, otherwise False.
    """
    return message.from_user is not None and message.from_user.id in ADMIN_IDS


admin_filter = filters.create(admin_filter_func)


def enabled_filter(command: str, plugin: str) -> Filter:
    """Creates a filter that passes only when a command and its plugin are enabled.

    Imports from ``utils.state_db`` are deferred inside the inner function to
    avoid circular import issues at module load time.

    Args:
        command: Primary command name without the slash prefix.
        plugin: Plugin key the command belongs to.

    Returns:
        A composable Pyrogram Filter that suppresses disabled commands/plugins.
    """

    async def _enabled_check(_: object, __: object, ___: object) -> bool:
        from utils.state_db import is_command_enabled, is_plugin_enabled

        return is_command_enabled(command) and is_plugin_enabled(plugin)

    return filters.create(_enabled_check)  # type: ignore[return-value]

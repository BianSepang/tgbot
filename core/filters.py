"""Custom reusable message filters for bot handlers."""

import asyncio

from pyrogram import filters
from pyrogram.filters import Filter
from pyrogram.types import CallbackQuery, Message

from core.config import ADMIN_IDS


# Custom admin filter
async def admin_filter_func(_, __, update: Message | CallbackQuery) -> bool:
    """Checks whether the incoming update is from an admin user.

    Accepts both ``Message`` and ``CallbackQuery`` objects so that the same
    filter can guard both command handlers and callback query handlers.

    Args:
        _: Internal client instance provided by Pyrogram.
        __: Internal update object provided by Pyrogram.
        update: Incoming message or callback query to validate.

    Returns:
        True when sender is an admin, otherwise False.
    """
    return update.from_user is not None and update.from_user.id in ADMIN_IDS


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

        # Offload blocking SQLite reads to a thread-pool worker so the
        # asyncio event loop is never stalled by I/O on every message.
        return await asyncio.to_thread(
            lambda: is_command_enabled(command) and is_plugin_enabled(plugin)
        )

    return filters.create(_enabled_check)  # type: ignore[return-value]

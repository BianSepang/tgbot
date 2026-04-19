"""Custom reusable message filters for bot handlers."""

from pyrogram import filters
from pyrogram.filters import Filter
from pyrogram.types import CallbackQuery, Message

from core.config import ADMIN_IDS, APPROVED_IDS


async def _base_access_filter_func(_, __, update: Message | CallbackQuery) -> bool:
    """Enforces the default-private access policy.

    Allows an update when at least one of the following is true:

    - The sender's user ID is in ``ADMIN_IDS``.
    - The sender's user ID is in ``APPROVED_IDS``.
    - The chat ID of the message or callback query is in ``APPROVED_IDS``.

    Unauthorized updates are silently ignored (returns ``False``).

    Args:
        _: Internal client instance provided by Pyrogram.
        __: Internal update object provided by Pyrogram.
        update: Incoming message or callback query to validate.

    Returns:
        True when the sender or chat is permitted, otherwise False.
    """
    user_id: int | None = update.from_user.id if update.from_user else None
    if user_id is not None and (user_id in ADMIN_IDS or user_id in APPROVED_IDS):
        return True

    chat_id: int | None
    if isinstance(update, Message):
        chat_id = update.chat.id if update.chat else None
    else:
        chat_id = update.message.chat.id if update.message and update.message.chat else None

    return chat_id is not None and chat_id in APPROVED_IDS


base_access_filter = filters.create(_base_access_filter_func)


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

        return await is_command_enabled(command) and await is_plugin_enabled(plugin)

    return filters.create(_enabled_check)  # type: ignore[return-value]

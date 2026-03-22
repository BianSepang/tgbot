"""Custom reusable message filters for bot handlers."""

from core.config import ADMIN_IDS
from pyrogram import filters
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

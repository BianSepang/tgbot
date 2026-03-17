from pyrogram import filters
from pyrogram.types import Message
from core.config import ADMIN_IDS

# Custom admin filter
async def admin_filter_func(_, __, message: Message) -> bool:
    return message.from_user is not None and message.from_user.id in ADMIN_IDS

admin_filter = filters.create(admin_filter_func)

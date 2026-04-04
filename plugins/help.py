"""Interactive help menu handlers."""

from pyrogram import Client
from pyrogram.errors import RPCError
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardButtonBuy,
    InlineKeyboardMarkup,
)

from core.handler import command, on_callback_query
from core.message import SafeCallbackQuery, SafeMessage
from utils.help_registry import HELP_REGISTRY
from utils.state_db import is_command_enabled, is_plugin_enabled


def get_categories_keyboard() -> InlineKeyboardMarkup:
    """Builds inline keyboard rows for all registered help categories.

    Categories are grouped three per row for a compact layout. The close
    button always occupies its own dedicated final row.

    Returns:
        Inline keyboard with up to three category buttons per row.
    """
    _row_size = 3
    categories = list(HELP_REGISTRY.keys())
    buttons: list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]] = [
        [
            InlineKeyboardButton(cat, callback_data=f"help_cat_{cat}")
            for cat in categories[i : i + _row_size]
        ]
        for i in range(0, len(categories), _row_size)
    ]
    buttons.append([InlineKeyboardButton("❌ Close", callback_data="help_close")])
    return InlineKeyboardMarkup(buttons)


@command("help", category="General", description="Shows this help menu.", plugin="help")
async def help_command(client: Client, message: SafeMessage) -> None:
    """Sends help menu with available command categories.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    del client
    if not HELP_REGISTRY:
        await message.reply_text("No commands registered.")
        return

    text = "**🤖 Bot Help Menu**\n\nPlease select a category below to see available commands:"
    await message.reply_text(text, reply_markup=get_categories_keyboard())


@on_callback_query(r"^help_cat_([\w ]+)$")
async def help_category_callback(client: Client, callback_query: SafeCallbackQuery) -> None:
    """Handles category button presses in the help menu.

    Args:
        client: Active bot client.
        callback_query: Callback query carrying the chosen category.

    Returns:
        None
    """
    del client
    category = callback_query.matches[0].group(1)

    if category not in HELP_REGISTRY:
        await callback_query.answer("Category not found.", show_alert=True)
        return

    commands = HELP_REGISTRY[category]
    text = f"**📂 Category: {category}**\n\n"
    for cmd_info in commands:
        cmd_disabled = not await is_command_enabled(
            cmd_info["command"]
        ) or not await is_plugin_enabled(cmd_info["plugin"])
        disabled_tag = " [disabled]" if cmd_disabled else ""
        text += f"• `/{cmd_info['command']}` - {cmd_info['description']}{disabled_tag}\n"

    back_button = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⬅️ Back", callback_data="help_back"),
                InlineKeyboardButton("❌ Close", callback_data="help_close"),
            ]
        ],
    )

    await callback_query.edit_message_text(text, reply_markup=back_button)


@on_callback_query("^help_back$")
async def help_back_callback(client: Client, callback_query: SafeCallbackQuery) -> None:
    """Returns the user to the top-level help categories menu.

    Args:
        client: Active bot client.
        callback_query: Callback query from back button.

    Returns:
        None
    """
    del client
    text = "**🤖 Bot Help Menu**\n\nPlease select a category below to see available commands:"
    await callback_query.edit_message_text(text, reply_markup=get_categories_keyboard())


@on_callback_query("^help_close$")
async def help_close_callback(client: Client, callback_query: SafeCallbackQuery) -> None:
    """Silently deletes the help message and the original command on close.

    Args:
        client: Active bot client.
        callback_query: Callback query from the Close button.

    Returns:
        None
    """
    del client
    await callback_query.answer()
    try:
        await callback_query.message.delete()
    except RPCError:
        pass
    reply = callback_query.message.reply_to_message
    if reply is not None:
        try:
            await reply.delete()
        except RPCError:
            pass

"""Interactive help menu handlers."""

from pyrogram import Client, filters
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardButtonBuy,
    InlineKeyboardMarkup,
    Message,
)

from core.filters import enabled_filter
from utils.help_registry import HELP_REGISTRY, register_command
from utils.state_db import is_command_enabled, is_plugin_enabled


def get_categories_keyboard() -> InlineKeyboardMarkup:
    """Builds inline keyboard rows for all registered help categories.

    Returns:
        Inline keyboard with one category per row.
    """
    buttons: list[list[InlineKeyboardButton | InlineKeyboardButtonBuy]] = []
    for category in HELP_REGISTRY:
        buttons.append(
            [InlineKeyboardButton(category, callback_data=f"help_cat_{category}")],
        )
    return InlineKeyboardMarkup(buttons)


register_command("General", "help", "Shows this help menu.", plugin="help")


@Client.on_message(filters.command("help") & enabled_filter("help", "help"))  # pyright: ignore[reportArgumentType]
async def help_command(client: Client, message: Message) -> None:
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

    text = (
        "**🤖 Bot Help Menu**\n\n"
        "Please select a category below to see available commands:"
    )
    await message.reply_text(text, reply_markup=get_categories_keyboard())


@Client.on_callback_query(filters.regex(r"^help_cat_([\w ]+)$"))  # pyright: ignore[reportArgumentType]
async def help_category_callback(client: Client, callback_query: CallbackQuery) -> None:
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
        cmd_disabled = not is_command_enabled(cmd_info["command"]) or not is_plugin_enabled(
            cmd_info["plugin"]
        )
        disabled_tag = " [disabled]" if cmd_disabled else ""
        text += f"• `/{cmd_info['command']}` - {cmd_info['description']}{disabled_tag}\n"

    back_button = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Back", callback_data="help_back")]],
    )

    await callback_query.edit_message_text(text, reply_markup=back_button)


@Client.on_callback_query(filters.regex("^help_back$"))  # pyright: ignore[reportArgumentType]
async def help_back_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Returns the user to the top-level help categories menu.

    Args:
        client: Active bot client.
        callback_query: Callback query from back button.

    Returns:
        None
    """
    del client
    text = (
        "**🤖 Bot Help Menu**\n\n"
        "Please select a category below to see available commands:"
    )
    await callback_query.edit_message_text(text, reply_markup=get_categories_keyboard())

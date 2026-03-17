from pyrogram import Client, filters
from pyrogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from utils.help_registry import HELP_REGISTRY, register_command

def get_categories_keyboard() -> InlineKeyboardMarkup:
    """Generates the inline keyboard for help categories."""
    buttons = []
    # Create a button for each category
    for category in HELP_REGISTRY.keys():
        buttons.append([InlineKeyboardButton(category, callback_data=f"help_cat_{category}")])
    return InlineKeyboardMarkup(buttons)

register_command("General", "help", "Shows this help menu.")
@Client.on_message(filters.command("help"))
async def help_command(client: Client, message: Message) -> None:
    """Sends the help menu with categories."""
    if not HELP_REGISTRY:
        await message.reply_text("No commands registered.")
        return

    text = "**🤖 Bot Help Menu**\n\nPlease select a category below to see available commands:"
    await message.reply_text(
        text,
        reply_markup=get_categories_keyboard()
    )

@Client.on_callback_query(filters.regex(r"^help_cat_(.*)$"))
async def help_category_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Handles the selection of a specific help category."""
    category = callback_query.matches[0].group(1)
    
    if category not in HELP_REGISTRY:
        await callback_query.answer("Category not found.", show_alert=True)
        return

    commands = HELP_REGISTRY[category]
    text = f"**📂 Category: {category}**\n\n"
    for cmd_info in commands:
        text += f"• `/{cmd_info['command']}` - {cmd_info['description']}\n"
        
    back_button = InlineKeyboardMarkup([
        [InlineKeyboardButton("⬅️ Back", callback_data="help_back")]
    ])
    
    await callback_query.edit_message_text(
        text,
        reply_markup=back_button
    )

@Client.on_callback_query(filters.regex("^help_back$"))
async def help_back_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Handles the back button to return to categories list."""
    text = "**🤖 Bot Help Menu**\n\nPlease select a category below to see available commands:"
    await callback_query.edit_message_text(
        text,
        reply_markup=get_categories_keyboard()
    )

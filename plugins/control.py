"""Admin-only commands for enabling and disabling commands and plugins."""

from pyrogram.client import Client

from core.filters import admin_filter
from core.handler import command, on_callback_query
from core.message import SafeCallbackQuery, SafeMessage
from utils.control_helpers import (
    ReplyFunc,
    ToggleAction,
    ToggleScope,
    ambiguous_keyboard,
    get_toggle_applier,
    resolve_target,
    target_exists,
)
from utils.help_registry import PLUGIN_COMMANDS_MAP
from utils.state_db import (
    PROTECTED_COMMANDS,
    get_all_disabled_commands,
    get_all_disabled_plugins,
)

# Callback data format: ctrl_{action}_{scope}_{target}
#   action : "dis" | "en"
#   scope  : "cmd" | "plug"
#   target : lowercase plugin/command name
_DISAMBIGUATE_PATTERN = r"^ctrl_(dis|en)_(cmd|plug)_([a-z][a-z0-9_]*)$"


def _message_reply(message: SafeMessage) -> ReplyFunc:
    """Builds a reply adapter matching the control helper callback signature.

    Args:
        message: Incoming command message.

    Returns:
        Async callable that replies with a single text payload.
    """

    async def _reply(text: str) -> None:
        await message.reply_text(text)

    return _reply


async def _handle_toggle_request(
    message: SafeMessage,
    *,
    action: ToggleAction,
    command_name: str,
    action_word: str,
) -> None:
    """Handles shared resolution and dispatch for /enable and /disable.

    Args:
        message: Incoming command message.
        action: Callback action code for downstream dispatch.
        command_name: Command name used in the usage hint.
        action_word: Human-readable verb shown in the ambiguity prompt.

    Returns:
        None
    """
    args = message.command
    if len(args) < 2:
        await message.reply_text(f"**Usage:** `/{command_name} <command|plugin>`")
        return

    target = args[1].lower()
    resolution = resolve_target(target)
    if resolution == "ambiguous":
        await message.reply_text(
            (
                f"⚠️ `{target}` matches both a command and a plugin.\n"
                f"Which do you want to {action_word}?"
            ),
            reply_markup=ambiguous_keyboard(action, target),
        )
        return
    if resolution == "missing":
        await message.reply_text(f"❌ Unknown command or plugin: `{target}`")
        return

    scope: ToggleScope = "cmd" if resolution == "command" else "plug"
    await get_toggle_applier(action, scope)(target, _message_reply(message))


@command(
    "disable",
    category="Admin",
    description="[Admin] Disables a command or plugin globally.",
    plugin="control",
    usage="<command|plugin>",
    extra_filters=admin_filter,
)
async def disable_handler(client: Client, message: SafeMessage) -> None:
    """Disables a command or plugin globally.

    When the given name matches both a command and a plugin, an inline keyboard
    is shown to let the admin choose which to disable.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    del client
    await _handle_toggle_request(
        message,
        action="dis",
        command_name="disable",
        action_word="disable",
    )


@command(
    "enable",
    category="Admin",
    description="[Admin] Re-enables a disabled command or plugin.",
    plugin="control",
    usage="<command|plugin>",
    extra_filters=admin_filter,
)
async def enable_handler(client: Client, message: SafeMessage) -> None:
    """Re-enables a previously disabled command or plugin.

    When the given name matches both a command and a plugin, an inline keyboard
    is shown to let the admin choose which to enable.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    del client
    await _handle_toggle_request(
        message,
        action="en",
        command_name="enable",
        action_word="enable",
    )


@on_callback_query(_DISAMBIGUATE_PATTERN, extra_filters=admin_filter)
async def ctrl_disambiguate_callback(client: Client, query: SafeCallbackQuery) -> None:
    """Handles disambiguation button presses for /disable and /enable.

    Reads the action (dis|en) and scope (cmd|plug) from the callback data,
    then delegates to the appropriate apply helper.

    Args:
        client: Active bot client.
        query: Callback query from the disambiguation keyboard.

    Returns:
        None
    """
    del client
    action: ToggleAction = "dis" if query.matches[0].group(1) == "dis" else "en"
    scope: ToggleScope = "cmd" if query.matches[0].group(2) == "cmd" else "plug"
    target = query.matches[0].group(3)

    # Mirror the existence checks from disable_handler / enable_handler so
    # a crafted callback payload cannot insert ghost rows into the DB.
    if not target_exists(target, scope):
        await query.answer()
        label = "command" if scope == "cmd" else "plugin"
        target_text = f"`/{target}`" if scope == "cmd" else f"`{target}`"
        await query.edit_message_text(f"❌ Unknown {label}: {target_text}")
        return

    async def _reply(text: str) -> None:
        await query.edit_message_text(text)

    await get_toggle_applier(action, scope)(target, _reply)

    await query.answer()


@command(
    "plugins",
    category="Admin",
    description="[Admin] Lists all plugins and their enabled/disabled status.",
    plugin="control",
    extra_filters=admin_filter,
)
async def plugins_status_command(client: Client, message: SafeMessage) -> None:
    """Lists all registered plugins with per-command enabled/disabled status.

    Args:
        client: Active bot client.
        message: Incoming command message.

    Returns:
        None
    """
    del client

    if not PLUGIN_COMMANDS_MAP:
        await message.reply_text("No plugins registered.")
        return

    disabled_plugins_set = set(await get_all_disabled_plugins())
    disabled_commands_set = set(await get_all_disabled_commands())

    lines: list[str] = ["📦 **Plugin Status**\n"]

    for plugin_name in sorted(PLUGIN_COMMANDS_MAP):
        plugin_disabled = plugin_name in disabled_plugins_set
        icon = "❌" if plugin_disabled else "✅"
        suffix = " (disabled)" if plugin_disabled else ""
        lines.append(f"{icon} **{plugin_name}**{suffix}")

        for cmd in PLUGIN_COMMANDS_MAP[plugin_name]:
            is_protected = cmd in PROTECTED_COMMANDS
            if is_protected:
                cmd_status = "enabled [protected]"
            elif plugin_disabled or cmd in disabled_commands_set:
                cmd_status = "disabled"
            else:
                cmd_status = "enabled"
            lines.append(f"  • `/{cmd}` — {cmd_status}")

        lines.append("")

    await message.reply_text("\n".join(lines).strip())

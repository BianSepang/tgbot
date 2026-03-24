"""Admin-only commands for enabling and disabling commands and plugins."""

import logging
from collections.abc import Awaitable, Callable

from pyrogram import Client
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from core.filters import admin_filter
from core.handler import command, on_callback_query
from utils.help_registry import COMMAND_PLUGIN_MAP, PLUGIN_COMMANDS_MAP
from utils.state_db import (
    PROTECTED_COMMANDS,
    disable_command,
    disable_plugin,
    enable_command,
    enable_plugin,
    get_all_disabled_commands,
    get_all_disabled_plugins,
    is_command_enabled,
    is_plugin_enabled,
)

logger = logging.getLogger(__name__)

# Callback data format: ctrl_{action}_{scope}_{target}
#   action : "dis" | "en"
#   scope  : "cmd" | "plug"
#   target : lowercase plugin/command name
_DISAMBIGUATE_PATTERN = r"^ctrl_(dis|en)_(cmd|plug)_([a-z][a-z0-9_]*)$"

_ReplyFunc = Callable[[str], Awaitable[None]]


def _ambiguous_keyboard(action: str, target: str) -> InlineKeyboardMarkup:
    """Builds a two-button inline keyboard for disambiguating command vs plugin.

    Args:
        action: ``"dis"`` for disable or ``"en"`` for enable.
        target: The name shared by both a command and a plugin.

    Returns:
        Inline keyboard with a 'command' button and a 'plugin' button.
    """
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"/{target} (command)",
                    callback_data=f"ctrl_{action}_cmd_{target}",
                ),
                InlineKeyboardButton(
                    f"{target} (plugin)",
                    callback_data=f"ctrl_{action}_plug_{target}",
                ),
            ],
        ],
    )


async def _apply_disable_command(target: str, reply: _ReplyFunc) -> None:
    """Applies the disable-command operation and reports the result.

    Args:
        target: Command name without the slash prefix.
        reply: Async callable that sends a Markdown response string.

    Returns:
        None
    """
    if target in PROTECTED_COMMANDS:
        await reply(f"❌ `/{target}` is a protected command and cannot be disabled.")
        return
    if not is_command_enabled(target):
        await reply(f"ℹ️ Command `/{target}` is already disabled.")
        return
    disable_command(target)
    await reply(f"✅ Command `/{target}` has been disabled.")


async def _apply_disable_plugin(target: str, reply: _ReplyFunc) -> None:
    """Applies the disable-plugin operation and reports the result.

    Args:
        target: Plugin key (e.g. ``"ytdl"``).
        reply: Async callable that sends a Markdown response string.

    Returns:
        None
    """
    plugin_cmds = PLUGIN_COMMANDS_MAP.get(target, [])
    is_protected_plugin = bool(plugin_cmds) and all(
        cmd in PROTECTED_COMMANDS for cmd in plugin_cmds
    )
    if is_protected_plugin:
        await reply(f"❌ Plugin `{target}` is fully protected and cannot be disabled.")
        return
    if not is_plugin_enabled(target):
        await reply(f"ℹ️ Plugin `{target}` is already disabled.")
        return
    disable_plugin(target)
    await reply(f"✅ Plugin `{target}` has been disabled.")


async def _apply_enable_command(target: str, reply: _ReplyFunc) -> None:
    """Applies the enable-command operation and reports the result.

    Args:
        target: Command name without the slash prefix.
        reply: Async callable that sends a Markdown response string.

    Returns:
        None
    """
    if is_command_enabled(target):
        await reply(f"ℹ️ Command `/{target}` is already enabled.")
        return
    enable_command(target)
    await reply(f"✅ Command `/{target}` has been enabled.")


async def _apply_enable_plugin(target: str, reply: _ReplyFunc) -> None:
    """Applies the enable-plugin operation and reports the result.

    Args:
        target: Plugin key (e.g. ``"ytdl"``).
        reply: Async callable that sends a Markdown response string.

    Returns:
        None
    """
    if is_plugin_enabled(target):
        await reply(f"ℹ️ Plugin `{target}` is already enabled.")
        return
    enable_plugin(target)
    await reply(f"✅ Plugin `{target}` has been enabled.")


@command(
    "disable",
    category="Admin",
    description="[Admin] Disables a command or plugin globally.",
    plugin="control",
    usage="<command|plugin>",
    extra_filters=admin_filter,
)
async def disable_handler(client: Client, message: Message) -> None:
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
    args = message.command
    if len(args) < 2:
        await message.reply_text("**Usage:** `/disable <command|plugin>`")
        return

    target = args[1].lower()
    in_cmd = target in COMMAND_PLUGIN_MAP
    in_plug = target in PLUGIN_COMMANDS_MAP

    if in_cmd and in_plug:
        await message.reply_text(
            f"⚠️ `{target}` matches both a command and a plugin.\n"
            "Which do you want to disable?",
            reply_markup=_ambiguous_keyboard("dis", target),
        )
        return

    if in_cmd:
        async def _reply_cmd(text: str) -> None:
            await message.reply_text(text)

        await _apply_disable_command(target, _reply_cmd)
        return

    if in_plug:
        async def _reply_plug(text: str) -> None:
            await message.reply_text(text)

        await _apply_disable_plugin(target, _reply_plug)
        return

    await message.reply_text(f"❌ Unknown command or plugin: `{target}`")


@command(
    "enable",
    category="Admin",
    description="[Admin] Re-enables a disabled command or plugin.",
    plugin="control",
    usage="<command|plugin>",
    extra_filters=admin_filter,
)
async def enable_handler(client: Client, message: Message) -> None:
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
    args = message.command
    if len(args) < 2:
        await message.reply_text("**Usage:** `/enable <command|plugin>`")
        return

    target = args[1].lower()
    in_cmd = target in COMMAND_PLUGIN_MAP
    in_plug = target in PLUGIN_COMMANDS_MAP

    if in_cmd and in_plug:
        await message.reply_text(
            f"⚠️ `{target}` matches both a command and a plugin.\n"
            "Which do you want to enable?",
            reply_markup=_ambiguous_keyboard("en", target),
        )
        return

    if in_cmd:
        async def _reply_cmd(text: str) -> None:
            await message.reply_text(text)

        await _apply_enable_command(target, _reply_cmd)
        return

    if in_plug:
        async def _reply_plug(text: str) -> None:
            await message.reply_text(text)

        await _apply_enable_plugin(target, _reply_plug)
        return

    await message.reply_text(f"❌ Unknown command or plugin: `{target}`")


@on_callback_query(_DISAMBIGUATE_PATTERN, extra_filters=admin_filter)
async def ctrl_disambiguate_callback(client: Client, query: CallbackQuery) -> None:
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
    action = query.matches[0].group(1)
    scope = query.matches[0].group(2)
    target = query.matches[0].group(3)

    # Mirror the existence checks from disable_handler / enable_handler so
    # a crafted callback payload cannot insert ghost rows into the DB.
    if scope == "cmd" and target not in COMMAND_PLUGIN_MAP:
        await query.answer()
        await query.edit_message_text(f"❌ Unknown command: `/{target}`")
        return
    if scope == "plug" and target not in PLUGIN_COMMANDS_MAP:
        await query.answer()
        await query.edit_message_text(f"❌ Unknown plugin: `{target}`")
        return

    async def _reply(text: str) -> None:
        await query.edit_message_text(text)

    match (action, scope):
        case ("dis", "cmd"):
            await _apply_disable_command(target, _reply)
        case ("dis", "plug"):
            await _apply_disable_plugin(target, _reply)
        case ("en", "cmd"):
            await _apply_enable_command(target, _reply)
        case ("en", "plug"):
            await _apply_enable_plugin(target, _reply)
        case _:
            logger.warning(
                "ctrl_disambiguate_callback: unhandled action=%r scope=%r",
                action,
                scope,
            )

    await query.answer()


@command(
    "plugins",
    category="Admin",
    description="[Admin] Lists all plugins and their enabled/disabled status.",
    plugin="control",
    extra_filters=admin_filter,
)
async def plugins_status_command(client: Client, message: Message) -> None:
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

    disabled_plugins_set = set(get_all_disabled_plugins())
    disabled_commands_set = set(get_all_disabled_commands())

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

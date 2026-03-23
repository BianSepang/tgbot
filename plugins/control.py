"""Admin-only commands for enabling and disabling commands and plugins."""

import logging

from pyrogram import Client, filters
from pyrogram.types import Message

from core.filters import admin_filter, enabled_filter
from utils.help_registry import COMMAND_PLUGIN_MAP, PLUGIN_COMMANDS_MAP, register_command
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

register_command(
    "Admin",
    "disable",
    "[Admin] Disables a command or plugin globally.",
    plugin="control",
    usage="<command|plugin>",
)

register_command(
    "Admin",
    "enable",
    "[Admin] Re-enables a disabled command or plugin.",
    plugin="control",
    usage="<command|plugin>",
)

register_command(
    "Admin",
    "plugins",
    "[Admin] Lists all plugins and their enabled/disabled status.",
    plugin="control",
)


@Client.on_message(  # pyright: ignore[reportArgumentType]
    filters.command("disable") & admin_filter & enabled_filter("disable", "control")
)
async def disable_handler(client: Client, message: Message) -> None:
    """Disables a command or plugin globally.

    Prints an error if the target is protected, unknown, or already disabled.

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

    if target in COMMAND_PLUGIN_MAP:
        # Resolve as a command.
        if target in PROTECTED_COMMANDS:
            await message.reply_text(
                f"❌ `/{target}` is a protected command and cannot be disabled."
            )
            return
        if not is_command_enabled(target):
            await message.reply_text(f"ℹ️ Command `/{target}` is already disabled.")
            return
        disable_command(target)
        await message.reply_text(f"✅ Command `/{target}` has been disabled.")
        return

    if target in PLUGIN_COMMANDS_MAP:
        # Resolve as a plugin.
        plugin_cmds = PLUGIN_COMMANDS_MAP[target]
        is_protected_plugin = bool(plugin_cmds) and all(
            cmd in PROTECTED_COMMANDS for cmd in plugin_cmds
        )
        if is_protected_plugin:
            await message.reply_text(
                f"❌ Plugin `{target}` is fully protected and cannot be disabled."
            )
            return
        if not is_plugin_enabled(target):
            await message.reply_text(f"ℹ️ Plugin `{target}` is already disabled.")
            return
        disable_plugin(target)
        await message.reply_text(f"✅ Plugin `{target}` has been disabled.")
        return

    await message.reply_text(f"❌ Unknown command or plugin: `{target}`")


@Client.on_message(  # pyright: ignore[reportArgumentType]
    filters.command("enable") & admin_filter & enabled_filter("enable", "control")
)
async def enable_handler(client: Client, message: Message) -> None:
    """Re-enables a previously disabled command or plugin.

    Reports if the target is already enabled or unknown.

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

    if target in COMMAND_PLUGIN_MAP:
        if is_command_enabled(target):
            await message.reply_text(f"ℹ️ Command `/{target}` is already enabled.")
            return
        enable_command(target)
        await message.reply_text(f"✅ Command `/{target}` has been enabled.")
        return

    if target in PLUGIN_COMMANDS_MAP:
        if is_plugin_enabled(target):
            await message.reply_text(f"ℹ️ Plugin `{target}` is already enabled.")
            return
        enable_plugin(target)
        await message.reply_text(f"✅ Plugin `{target}` has been enabled.")
        return

    await message.reply_text(f"❌ Unknown command or plugin: `{target}`")


@Client.on_message(  # pyright: ignore[reportArgumentType]
    filters.command("plugins") & admin_filter & enabled_filter("plugins", "control")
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

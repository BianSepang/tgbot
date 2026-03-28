"""Business-logic helpers for the admin enable/disable command handlers."""

from collections.abc import Awaitable, Callable

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from utils.help_registry import PLUGIN_COMMANDS_MAP
from utils.state_db import (
    PROTECTED_COMMANDS,
    disable_command,
    disable_plugin,
    enable_command,
    enable_plugin,
    is_command_enabled,
    is_plugin_enabled,
)

ReplyFunc = Callable[[str], Awaitable[None]]


def ambiguous_keyboard(action: str, target: str) -> InlineKeyboardMarkup:
    """Builds a two-button inline keyboard for disambiguating command vs plugin.

    Used when the supplied name matches both a registered command and a plugin
    key, so the admin can clarify their intent.

    Args:
        action: ``"dis"`` for a disable operation or ``"en"`` for enable.
        target: The name shared by both a command and a plugin.

    Returns:
        Inline keyboard with a ``command`` button and a ``plugin`` button.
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


async def apply_disable_command(target: str, reply: ReplyFunc) -> None:
    """Validates and applies a disable-command operation, then reports the result.

    Args:
        target: Command name without the slash prefix.
        reply: Async callable that sends a Markdown response string to the user.

    Returns:
        None
    """
    if target in PROTECTED_COMMANDS:
        await reply(f"❌ `/{target}` is a protected command and cannot be disabled.")
        return
    if not await is_command_enabled(target):
        await reply(f"ℹ️ Command `/{target}` is already disabled.")
        return
    await disable_command(target)
    await reply(f"✅ Command `/{target}` has been disabled.")


async def apply_disable_plugin(target: str, reply: ReplyFunc) -> None:
    """Validates and applies a disable-plugin operation, then reports the result.

    Args:
        target: Plugin key (e.g. ``"ytdl"``).
        reply: Async callable that sends a Markdown response string to the user.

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
    if not await is_plugin_enabled(target):
        await reply(f"ℹ️ Plugin `{target}` is already disabled.")
        return
    await disable_plugin(target)
    await reply(f"✅ Plugin `{target}` has been disabled.")


async def apply_enable_command(target: str, reply: ReplyFunc) -> None:
    """Validates and applies an enable-command operation, then reports the result.

    Args:
        target: Command name without the slash prefix.
        reply: Async callable that sends a Markdown response string to the user.

    Returns:
        None
    """
    if await is_command_enabled(target):
        await reply(f"ℹ️ Command `/{target}` is already enabled.")
        return
    await enable_command(target)
    await reply(f"✅ Command `/{target}` has been enabled.")


async def apply_enable_plugin(target: str, reply: ReplyFunc) -> None:
    """Validates and applies an enable-plugin operation, then reports the result.

    Args:
        target: Plugin key (e.g. ``"ytdl"``).
        reply: Async callable that sends a Markdown response string to the user.

    Returns:
        None
    """
    if await is_plugin_enabled(target):
        await reply(f"ℹ️ Plugin `{target}` is already enabled.")
        return
    await enable_plugin(target)
    await reply(f"✅ Plugin `{target}` has been enabled.")

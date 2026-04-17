"""Business-logic helpers for the admin enable/disable command handlers."""

from collections.abc import Awaitable, Callable
from typing import Literal

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from utils.help_registry import COMMAND_PLUGIN_MAP, PLUGIN_COMMANDS_MAP
from utils.state_db import (
    PROTECTED_COMMANDS,
    disable_command,
    disable_plugin,
    enable_command,
    enable_plugin,
    is_command_enabled,
    is_plugin_enabled,
    is_plugin_protected,
)

type ReplyFunc = Callable[[str], Awaitable[None]]
type ToggleAction = Literal["dis", "en"]
type ToggleScope = Literal["cmd", "plug"]
type ToggleApplier = Callable[[str, ReplyFunc], Awaitable[None]]
type TargetResolution = Literal["command", "plugin", "ambiguous", "missing"]


def resolve_target(target: str) -> TargetResolution:
    """Classifies a control target name against registered commands and plugins.

    Args:
        target: Lowercase command or plugin candidate.

    Returns:
        One of ``"command"``, ``"plugin"``, ``"ambiguous"``, or ``"missing"``.
    """
    in_command = target in COMMAND_PLUGIN_MAP
    in_plugin = target in PLUGIN_COMMANDS_MAP
    if in_command and in_plugin:
        return "ambiguous"
    if in_command:
        return "command"
    if in_plugin:
        return "plugin"
    return "missing"


def target_exists(target: str, scope: ToggleScope) -> bool:
    """Returns whether a target exists within the specified command/plugin scope.

    Args:
        target: Lowercase command or plugin name.
        scope: Scope identifier from callback payloads.

    Returns:
        True if the target exists in the selected scope, else False.
    """
    if scope == "cmd":
        return target in COMMAND_PLUGIN_MAP
    return target in PLUGIN_COMMANDS_MAP


def get_toggle_applier(action: ToggleAction, scope: ToggleScope) -> ToggleApplier:
    """Returns the state-change helper for a given callback action/scope pair.

    Args:
        action: ``"dis"`` to disable or ``"en"`` to enable.
        scope: ``"cmd"`` for commands or ``"plug"`` for plugins.

    Returns:
        The matching async apply helper.
    """
    match (action, scope):
        case ("dis", "cmd"):
            return apply_disable_command
        case ("dis", "plug"):
            return apply_disable_plugin
        case ("en", "cmd"):
            return apply_enable_command
        case ("en", "plug"):
            return apply_enable_plugin


def ambiguous_keyboard(action: ToggleAction, target: str) -> InlineKeyboardMarkup:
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
    if is_plugin_protected(target):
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

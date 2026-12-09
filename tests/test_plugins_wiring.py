"""Plugin discovery wiring test (AGENTS.md invariants 1, 3-4).

Loading every plugin must populate the help registry and handler queue with
the expected primary commands, aliases, and protected-plugin shape. This is
the regression net for "forgot ``plugin=``", renamed commands, and plugins
silently failing to import.
"""

import sys
from collections.abc import Iterator

import pytest

import core.handler as handler_module
from core.handler import register_handlers
from plugins import load_plugins
from tests.conftest import FakeClient
from utils.help_registry import COMMAND_PLUGIN_MAP, PLUGIN_COMMANDS_MAP
from utils.state_db import PROTECTED_COMMANDS, is_plugin_protected

pytestmark = pytest.mark.usefixtures("clean_registries")


@pytest.fixture(autouse=True)
def _fresh_plugin_modules(clean_registries: None) -> Iterator[None]:
    """Evicts cached plugin submodules so ``load_plugins()`` re-executes them.

    ``importlib.import_module`` on an already-imported module is a no-op and
    would not re-fire the ``@command`` decorators that populate the
    registries this module asserts on.
    """
    _ = clean_registries
    for name in [key for key in sys.modules if key.startswith("plugins.")]:
        del sys.modules[name]
    yield

EXPECTED_PRIMARY_COUNTS = {
    "admin": ["shutdown", "restart"],
    "control": ["disable", "enable", "plugins"],
    "debug": ["eval", "shell"],
    "download": ["download", "cancel"],
    "filemanager": ["zip", "unzip"],
    "general": ["start", "ping"],
    "help": ["help"],
    "upload": ["upload", "gdlist", "gddel"],
    "ytdl": ["ytdl"],
}
EXPECTED_PENDING_HANDLERS = 28


class TestPluginWiring:
    def test_load_plugins_populates_registries(self) -> None:
        load_plugins()

        for plugin, commands in EXPECTED_PRIMARY_COUNTS.items():
            assert PLUGIN_COMMANDS_MAP.get(plugin) == commands, plugin

        # Aliases resolve to the same plugin as their primary command.
        assert COMMAND_PLUGIN_MAP["ev"] == "debug"
        assert COMMAND_PLUGIN_MAP["sh"] == "debug"
        assert COMMAND_PLUGIN_MAP["dl"] == "download"
        assert COMMAND_PLUGIN_MAP["up"] == "upload"
        assert COMMAND_PLUGIN_MAP["gdl"] == "upload"
        assert COMMAND_PLUGIN_MAP["gdd"] == "upload"
        assert COMMAND_PLUGIN_MAP["compress"] == "filemanager"
        assert COMMAND_PLUGIN_MAP["extract"] == "filemanager"

    def test_every_registered_command_leaf_maps_to_known_plugin(self) -> None:
        load_plugins()
        for command_name, plugin in COMMAND_PLUGIN_MAP.items():
            assert plugin in PLUGIN_COMMANDS_MAP, (command_name, plugin)

        primary = {cmd for cmds in PLUGIN_COMMANDS_MAP.values() for cmd in cmds}
        aliases = set(COMMAND_PLUGIN_MAP) - primary
        assert aliases == {"ev", "sh", "dl", "up", "gdl", "gdd", "compress", "extract"}

    def test_protected_commands_registered_under_expected_plugins(self) -> None:
        load_plugins()
        for protected in PROTECTED_COMMANDS:
            assert protected in COMMAND_PLUGIN_MAP, protected
        assert COMMAND_PLUGIN_MAP["shutdown"] == "admin"
        assert COMMAND_PLUGIN_MAP["restart"] == "admin"
        assert COMMAND_PLUGIN_MAP["enable"] == "control"
        assert COMMAND_PLUGIN_MAP["disable"] == "control"
        assert COMMAND_PLUGIN_MAP["plugins"] == "control"
        assert COMMAND_PLUGIN_MAP["help"] == "help"
        assert COMMAND_PLUGIN_MAP["start"] == "general"

    def test_fully_protected_plugins_flagged(self) -> None:
        load_plugins()
        assert is_plugin_protected("admin") is True
        assert is_plugin_protected("control") is True
        assert is_plugin_protected("help") is True
        # ``general`` mixes protected ``start`` with unprotected ``ping``.
        assert is_plugin_protected("general") is False
        assert is_plugin_protected("ytdl") is False

    def test_pending_queue_flushed_by_register_handlers(
        self, fake_client: FakeClient
    ) -> None:
        load_plugins()
        assert len(handler_module._pending_handlers) == EXPECTED_PENDING_HANDLERS

        register_handlers(fake_client.as_client())

        assert len(fake_client.handlers) == EXPECTED_PENDING_HANDLERS
        assert handler_module._pending_handlers == []

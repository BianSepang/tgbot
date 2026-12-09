"""Access-model filter tests (AGENTS.md invariant 3).

Pins the default-private policy: admins always pass, approved users pass,
approved chats pass for anyone in them, everyone else is denied; approved
non-admins never pass ``admin_filter``.
"""

import pytest

import core.filters as filters_module
import utils.state_db as state_db_module
from core.filters import admin_filter, base_access_filter, enabled_filter
from tests.conftest import FakeClient, make_callback_query, make_message

# Filters ignore the client argument; a recording fake satisfies the type.
_CLIENT = FakeClient().as_client()

ADMIN_ID = 111
APPROVED_USER_ID = 222
APPROVED_CHAT_ID = -100999
STRANGER_ID = 999


@pytest.fixture(autouse=True)
def _ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(filters_module, "ADMIN_IDS", [ADMIN_ID])
    monkeypatch.setattr(filters_module, "APPROVED_IDS", [APPROVED_USER_ID, APPROVED_CHAT_ID])


@pytest.mark.asyncio
class TestBaseAccessFilter:
    async def test_admin_user_passes(self) -> None:
        msg = make_message(user_id=ADMIN_ID)
        assert await base_access_filter(_CLIENT, msg) is True

    async def test_approved_user_passes(self) -> None:
        msg = make_message(user_id=APPROVED_USER_ID)
        assert await base_access_filter(_CLIENT, msg) is True

    async def test_stranger_in_approved_chat_passes(self) -> None:
        msg = make_message(user_id=STRANGER_ID, chat_id=APPROVED_CHAT_ID)
        assert await base_access_filter(_CLIENT, msg) is True

    async def test_stranger_denied(self) -> None:
        msg = make_message(user_id=STRANGER_ID)
        assert await base_access_filter(_CLIENT, msg) is False

    async def test_anonymous_post_in_unapproved_chat_denied(self) -> None:
        msg = make_message(user_id=None)
        assert await base_access_filter(_CLIENT, msg) is False

    async def test_anonymous_post_in_approved_chat_passes(self) -> None:
        msg = make_message(user_id=None, chat_id=APPROVED_CHAT_ID)
        assert await base_access_filter(_CLIENT, msg) is True

    async def test_callback_query_uses_nested_message_chat(self) -> None:
        query = make_callback_query(user_id=STRANGER_ID, chat_id=APPROVED_CHAT_ID)
        assert await base_access_filter(_CLIENT, query) is True

    async def test_callback_query_stranger_denied(self) -> None:
        query = make_callback_query(user_id=STRANGER_ID)
        assert await base_access_filter(_CLIENT, query) is False

    async def test_empty_approved_ids_means_admins_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(filters_module, "APPROVED_IDS", [])
        assert await base_access_filter(_CLIENT, make_message(user_id=APPROVED_USER_ID)) is False
        assert await base_access_filter(_CLIENT, make_message(user_id=ADMIN_ID)) is True


@pytest.mark.asyncio
class TestAdminFilter:
    async def test_admin_passes(self) -> None:
        assert await admin_filter(_CLIENT, make_message(user_id=ADMIN_ID)) is True

    async def test_approved_non_admin_denied(self) -> None:
        assert await admin_filter(_CLIENT, make_message(user_id=APPROVED_USER_ID)) is False

    async def test_stranger_denied(self) -> None:
        assert await admin_filter(_CLIENT, make_message(user_id=STRANGER_ID)) is False

    async def test_missing_user_denied(self) -> None:
        assert await admin_filter(_CLIENT, make_message(user_id=None)) is False

    async def test_callback_query_from_admin_passes(self) -> None:
        query = make_callback_query(user_id=ADMIN_ID)
        assert await admin_filter(_CLIENT, query) is True


@pytest.mark.asyncio
class TestEnabledFilter:
    async def test_passes_when_command_and_plugin_enabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _always_enabled(_name: str) -> bool:
            return True

        monkeypatch.setattr(state_db_module, "is_command_enabled", _always_enabled)
        monkeypatch.setattr(state_db_module, "is_plugin_enabled", _always_enabled)
        assert await enabled_filter("ping", "general")(_CLIENT, make_message()) is True

    async def test_blocked_when_command_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _command_disabled(_name: str) -> bool:
            return False

        async def _plugin_enabled(_name: str) -> bool:
            return True

        monkeypatch.setattr(state_db_module, "is_command_enabled", _command_disabled)
        monkeypatch.setattr(state_db_module, "is_plugin_enabled", _plugin_enabled)
        assert await enabled_filter("ping", "general")(_CLIENT, make_message()) is False

    async def test_blocked_when_plugin_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _command_enabled(_name: str) -> bool:
            return True

        async def _plugin_disabled(_name: str) -> bool:
            return False

        monkeypatch.setattr(state_db_module, "is_command_enabled", _command_enabled)
        monkeypatch.setattr(state_db_module, "is_plugin_enabled", _plugin_disabled)
        assert await enabled_filter("ping", "general")(_CLIENT, make_message()) is False

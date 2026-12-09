"""Per-client session-state tests (``utils.ytdl_session``).

Sessions live as attributes on the client object and must evict entries past
the TTL (and entries without a usable timestamp) so stale callback sessions
cannot be replayed indefinitely.
"""

import time
from types import SimpleNamespace
from typing import cast

from pyrogram.client import Client

from utils.ytdl_session import (
    SESSION_TTL_SECONDS,
    YTDL_STATE_ATTR,
    YTSEARCH_STATE_ATTR,
    get_ytdl_state,
    get_ytsearch_state,
)


def _client() -> Client:
    return cast(Client, SimpleNamespace())


def _seed(client: Client, attr: str, state: dict[str, object]) -> None:
    setattr(client, attr, state)


class TestGetYtdlState:
    def test_creates_state_attribute_on_demand(self) -> None:
        client = _client()
        state = get_ytdl_state(client)
        assert state == {}
        assert getattr(client, YTDL_STATE_ATTR) is state

    def test_returns_same_dict_on_repeat_calls(self) -> None:
        client = _client()
        assert get_ytdl_state(client) is get_ytdl_state(client)

    def test_fresh_entry_kept(self) -> None:
        client = _client()
        _seed(client, YTDL_STATE_ATTR, {"fresh000": {"timestamp": time.time(), "url": "u"}})
        assert "fresh000" in get_ytdl_state(client)

    def test_expired_entry_evicted(self) -> None:
        client = _client()
        old = time.time() - SESSION_TTL_SECONDS - 1
        _seed(
            client,
            YTDL_STATE_ATTR,
            {
                "old00000": {"timestamp": old},
                "fresh000": {"timestamp": time.time()},
            },
        )
        state = get_ytdl_state(client)
        assert "old00000" not in state
        assert "fresh000" in state

    def test_missing_or_invalid_timestamp_evicted(self) -> None:
        client = _client()
        _seed(
            client,
            YTDL_STATE_ATTR,
            {
                "nostamp0": {"url": "u"},
                "badstamp": {"timestamp": "soon"},
            },
        )
        assert get_ytdl_state(client) == {}

    def test_non_dict_attribute_replaced(self) -> None:
        client = _client()
        _seed(client, YTDL_STATE_ATTR, "not-a-dict")  # pyright: ignore[reportArgumentType]
        state = get_ytdl_state(client)
        assert state == {}
        assert isinstance(getattr(client, YTDL_STATE_ATTR), dict)


class TestGetYtsearchState:
    def test_uses_separate_attribute(self) -> None:
        client = _client()
        ytdl_state = get_ytdl_state(client)
        search_state = get_ytsearch_state(client)
        assert ytdl_state is not search_state
        search_state["sess0001"] = {  # pyright: ignore[reportTypedDictItem]
            "results": [],
            "timestamp": time.time(),
            "user_id": 111,
        }
        assert "sess0001" not in ytdl_state
        assert getattr(client, YTSEARCH_STATE_ATTR) is search_state

    def test_expired_search_entry_evicted(self) -> None:
        client = _client()
        old = time.time() - SESSION_TTL_SECONDS - 5
        _seed(
            client,
            YTSEARCH_STATE_ATTR,
            {"stale001": {"results": [], "timestamp": old, "user_id": 1}},
        )
        assert get_ytsearch_state(client) == {}

"""Per-client session state management for ytdl plugin interactions."""

import time
from typing import Literal, TypedDict, cast

from pyrogram import Client

SESSION_TTL_SECONDS: float = 3600.0

# SECURITY NOTE: Session state is stored as dynamic attributes on the
# mutable Client object and validated only by user_id.  A future hardening
# pass should introduce HMAC-signed session tokens or a server-side session
# store to prevent session-forgery via crafted callback data.
YTDL_STATE_ATTR: str = "_ytdl_state"
YTSEARCH_STATE_ATTR: str = "_ytsearch_state"


class YtdlSession(TypedDict, total=False):
    """Runtime state for a pending ytdl interaction."""

    url: str
    timestamp: float
    type: Literal["audio", "video"]
    info: dict[str, object]
    user_id: int
    command_message_id: int


class YtSearchSession(TypedDict):
    """Runtime state for cached YouTube search results."""

    results: list[dict[str, object]]
    timestamp: float
    user_id: int


def _get_session_state(client: Client, attr: str) -> dict[str, object]:
    """Returns or creates a per-client session dict, evicting stale entries.

    Args:
        client: Active bot client instance.
        attr: Attribute name used to store the dict on the client object.

    Returns:
        Mutable session dict with stale entries removed.
    """
    state = getattr(client, attr, None)
    if not isinstance(state, dict):
        state = {}
        setattr(client, attr, state)
    cutoff = time.time() - SESSION_TTL_SECONDS
    stale = [
        k
        for k, v in state.items()
        if not isinstance(v.get("timestamp"), (int, float))
        or v.get("timestamp", 0) < cutoff
    ]
    for k in stale:
        del state[k]
    return state


def get_ytdl_state(client: Client) -> dict[str, YtdlSession]:
    """Returns per-client ytdl state storage, evicting entries older than TTL.

    Args:
        client: Active bot client instance.

    Returns:
        Mapping from short session IDs to ``YtdlSession`` objects.
    """
    return cast(dict[str, YtdlSession], _get_session_state(client, YTDL_STATE_ATTR))


def get_ytsearch_state(client: Client) -> dict[str, YtSearchSession]:
    """Returns per-client ytsearch state storage, evicting entries older than TTL.

    Args:
        client: Active bot client instance.

    Returns:
        Mapping from short session IDs to ``YtSearchSession`` objects.
    """
    return cast(
        dict[str, YtSearchSession],
        _get_session_state(client, YTSEARCH_STATE_ATTR),
    )

"""Per-client session state management for ytdl plugin interactions."""

import time
from typing import Literal, TypedDict, cast

from pyrogram import Client

SESSION_TTL_SECONDS: float = 3600.0

YTDL_STATE_ATTR: str = "_ytdl_state"
YTSEARCH_STATE_ATTR: str = "_ytsearch_state"


class YtdlSession(TypedDict, total=False):
    """Runtime state for a pending ytdl interaction."""

    url: str
    timestamp: float
    type: Literal["audio", "video"]
    info: dict[str, object]
    user_id: int


class YtSearchSession(TypedDict):
    """Runtime state for cached YouTube search results."""

    results: list[dict[str, object]]
    timestamp: float
    user_id: int


def get_ytdl_state(client: Client) -> dict[str, YtdlSession]:
    """Returns per-client ytdl state storage, evicting entries older than TTL.

    Lazily initialises the state dict on the first call for a given client.
    Stale entries (older than ``SESSION_TTL_SECONDS``) are evicted on every
    access to prevent unbounded memory growth.

    Args:
        client: Active bot client instance.

    Returns:
        Mapping from short session IDs to ``YtdlSession`` objects.
    """
    state = getattr(client, YTDL_STATE_ATTR, None)
    if not isinstance(state, dict):
        state = {}
        setattr(client, YTDL_STATE_ATTR, state)
    typed: dict[str, YtdlSession] = cast(dict[str, YtdlSession], state)
    cutoff = time.time() - SESSION_TTL_SECONDS
    stale = [k for k, v in typed.items() if v.get("timestamp", 0) < cutoff]
    for k in stale:
        del typed[k]
    return typed


def get_ytsearch_state(client: Client) -> dict[str, YtSearchSession]:
    """Returns per-client ytsearch state storage, evicting entries older than TTL.

    Lazily initialises the state dict on the first call for a given client.
    Stale entries (older than ``SESSION_TTL_SECONDS``) are evicted on every
    access to prevent unbounded memory growth.

    Args:
        client: Active bot client instance.

    Returns:
        Mapping from short session IDs to ``YtSearchSession`` objects.
    """
    state = getattr(client, YTSEARCH_STATE_ATTR, None)
    if not isinstance(state, dict):
        state = {}
        setattr(client, YTSEARCH_STATE_ATTR, state)
    typed: dict[str, YtSearchSession] = cast(dict[str, YtSearchSession], state)
    cutoff = time.time() - SESSION_TTL_SECONDS
    stale = [k for k, v in typed.items() if v.get("timestamp", 0) < cutoff]
    for k in stale:
        del typed[k]
    return typed

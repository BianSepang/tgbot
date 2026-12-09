"""aria2 status/cleanup helper tests (``utils.aria2_client`` pure parts).

Daemon lifecycle and JSON-RPC are network/subprocess concerns and are not
exercised here; the status-dict interpretation and sidecar cleanup that the
download monitor relies on are.
"""

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import aiohttp
import pytest
from pyrogram.client import Client
from pyrogram.types import Message, ReplyParameters

import utils.aria2_client as aria2_module
from tests.test_download_upload import make_entry
from utils.aria2_client import (
    Aria2RPCError,
    Aria2Status,
    ChatDownloadState,
    _is_expected_shutdown_disconnect,
    bt_name_from_aria2,
    cleanup_file,
    dirpath_from_aria2,
    filename_from_aria2,
    filepath_from_aria2,
    get_chat_state,
    is_available,
    refresh_status_message,
)


class TestFilenameFromAria2:
    def test_basename_of_first_file_path(self) -> None:
        status: Aria2Status = {"files": [{"path": "/downloads/sub/movie.mkv"}]}
        assert filename_from_aria2(status) == "movie.mkv"

    def test_falls_back_to_first_uri_basename(self) -> None:
        status: Aria2Status = {
            "files": [{"path": "", "uris": [{"uri": "https://cdn.example.com/a/b.zip?x=1"}]}]
        }
        assert filename_from_aria2(status) == "b.zip"

    def test_uri_without_filename_falls_back_to_download(self) -> None:
        status: Aria2Status = {"files": [{"uris": [{"uri": "https://cdn.example.com/"}]}]}
        assert filename_from_aria2(status) == "download"

    @pytest.mark.parametrize(
        "status",
        [{}, {"files": []}, {"files": [{"path": 123}]}, {"files": "nope"}],
    )
    def test_malformed_status_falls_back(self, status: Aria2Status) -> None:
        assert filename_from_aria2(status) == "download"  # pyright: ignore[reportArgumentType]


class TestBtNameFromAria2:
    def test_extracts_info_name(self) -> None:
        status: Aria2Status = {"bittorrent": {"info": {"name": "Ubuntu ISO"}}}
        assert bt_name_from_aria2(status) == "Ubuntu ISO"

    @pytest.mark.parametrize(
        "status",
        [
            {},
            {"bittorrent": {}},
            {"bittorrent": {"info": {}}},
            {"bittorrent": {"info": {"name": ""}}},
            {"bittorrent": {"info": {"name": 42}}},
        ],
    )
    def test_missing_name_returns_none(self, status: Aria2Status) -> None:
        assert bt_name_from_aria2(status) is None


@pytest.mark.asyncio
class TestFilepathFromAria2:
    async def test_existing_file_path_returned(self, tmp_path: Path) -> None:
        target = tmp_path / "f.bin"
        target.write_bytes(b"x")
        status: Aria2Status = {"files": [{"path": str(target)}]}
        assert await filepath_from_aria2(status) == str(target)

    async def test_missing_file_returns_none(self, tmp_path: Path) -> None:
        status: Aria2Status = {"files": [{"path": str(tmp_path / "nope.bin")}]}
        assert await filepath_from_aria2(status) is None

    async def test_no_files_returns_none(self) -> None:
        assert await filepath_from_aria2({}) is None


@pytest.mark.asyncio
class TestDirpathFromAria2:
    async def test_single_file_delegates_to_filepath(self, tmp_path: Path) -> None:
        target = tmp_path / "f.bin"
        target.write_bytes(b"x")
        status: Aria2Status = {"files": [{"path": str(target)}]}
        assert await dirpath_from_aria2(status) == str(target)

    async def test_multi_file_returns_parent_dir(self, tmp_path: Path) -> None:
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "a.txt").write_text("a", encoding="utf-8")
        (bundle / "b.txt").write_text("b", encoding="utf-8")
        status: Aria2Status = {
            "files": [{"path": str(bundle / "a.txt")}, {"path": str(bundle / "b.txt")}]
        }
        assert await dirpath_from_aria2(status) == str(bundle)

    async def test_multi_file_missing_dir_returns_none(self, tmp_path: Path) -> None:
        status: Aria2Status = {
            "files": [
                {"path": str(tmp_path / "gone" / "a.txt")},
                {"path": str(tmp_path / "gone" / "b.txt")},
            ]
        }
        assert await dirpath_from_aria2(status) is None

    async def test_empty_files_returns_none(self) -> None:
        assert await dirpath_from_aria2({"files": []}) is None


@pytest.mark.asyncio
class TestCleanupFile:
    async def test_removes_file_and_aria2_sidecar(self, tmp_path: Path) -> None:
        target = tmp_path / "movie.mp4"
        sidecar = tmp_path / "movie.mp4.aria2"
        target.write_bytes(b"x")
        sidecar.write_bytes(b"state")
        await cleanup_file(target, logging.getLogger("test.cleanup"))
        assert not target.exists()
        assert not sidecar.exists()

    async def test_missing_files_are_silent(self, tmp_path: Path) -> None:
        await cleanup_file(tmp_path / "nope.bin", logging.getLogger("test.cleanup"))


class TestChatStateRegistry:
    def test_same_chat_returns_same_state_object(self) -> None:
        first = get_chat_state(918273645)
        second = get_chat_state(918273645)
        assert first is second

    def test_different_chats_get_different_states(self) -> None:
        assert get_chat_state(918273645) is not get_chat_state(918273646)


class TestRpcErrorAndAvailability:
    def test_rpc_error_carries_code_and_message(self) -> None:
        err = Aria2RPCError(1, "Unauthorized")
        assert err.code == 1
        assert "Unauthorized" in str(err)

    def test_unavailable_when_flag_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(aria2_module, "ARIA2_AVAILABLE", False)
        assert is_available() is False

    def test_available_flag_with_dead_process(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _DeadProc:
            returncode = 1

        monkeypatch.setattr(aria2_module, "ARIA2_AVAILABLE", True)
        monkeypatch.setattr(aria2_module, "_process", _DeadProc())
        assert is_available() is False

    def test_expected_shutdown_disconnect(self) -> None:
        assert _is_expected_shutdown_disconnect(aiohttp.ClientConnectionError()) is True
        assert _is_expected_shutdown_disconnect(ValueError("x")) is False


class _PanelClient:
    """Fake client capturing the fresh-panel ``send_message`` kwargs."""

    def __init__(self) -> None:
        self.send_kwargs: dict[str, object] = {}

    async def send_message(self, _chat_id: int, _text: str, **kwargs: object) -> Message:
        self.send_kwargs = kwargs
        return cast(Message, SimpleNamespace(id=1234))


@pytest.mark.asyncio
class TestRefreshStatusMessageReplyParameters:
    """Fresh panels must use ReplyParameters, not the deprecated kwarg."""

    async def test_reply_id_mapped_to_reply_parameters(self) -> None:
        client = _PanelClient()
        state = ChatDownloadState()
        state.generic_entries["e1"] = make_entry()
        await refresh_status_message(
            cast(Client, client), -100123, state, reply_to_message_id=321
        )
        assert "reply_to_message_id" not in client.send_kwargs
        reply_parameters = cast(ReplyParameters, client.send_kwargs["reply_parameters"])
        assert reply_parameters.message_id == 321
        assert state.status_message is not None

    async def test_no_reply_id_passes_none_reply_parameters(self) -> None:
        client = _PanelClient()
        state = ChatDownloadState()
        state.generic_entries["e1"] = make_entry()
        await refresh_status_message(cast(Client, client), -100123, state)
        assert client.send_kwargs["reply_parameters"] is None

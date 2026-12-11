"""Formatting/status-panel tests (``utils.download_upload``).

These pure renderers are what users see in every progress panel, so exact
strings (bars, sizes, durations, status blocks) are pinned here. ``time`` is
controlled in the transfer-status tests so speed/ETA math is deterministic.
"""

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.types import Message, ReplyParameters

import utils.download_upload as upload_module
from core.message import SafeMessage
from tests.conftest import make_user
from utils.download_upload import (
    StatusEntry,
    TelegramUploadMetadata,
    build_panel_text,
    build_progress_bar,
    detect_tg_media_type,
    format_duration,
    format_size,
    is_html_file,
    make_transfer_progress_callback,
    media_file_name,
    raise_if_cancelled,
    reset_transfer_status,
    resolve_path_in_download_dir,
    send_telegram_media,
    tg_message_link,
    update_transfer_status,
)

UNKNOWN_TIME = "\u2212\u2212:\u2212\u2212"


def make_entry(**overrides: object) -> StatusEntry:
    """Builds a complete ``StatusEntry`` with sensible defaults."""
    entry: StatusEntry = {
        "id": "abcd1234",
        "filename": "file.bin",
        "status": "downloading",
        "progress_pct": 50.0,
        "current_bytes": 500.0,
        "total_bytes": 1000.0,
        "speed": 100.0,
        "eta": 5.0,
        "elapsed": 65.0,
        "error_msg": "",
        "bt_seeders": 0,
        "bt_leechers": 0,
    }
    cast(dict[str, object], entry).update(overrides)
    return entry


class TestBuildProgressBar:
    @pytest.mark.parametrize(
        ("pct", "expected"),
        [
            (0.0, "[○○○○○○○○○○]"),
            (50.0, "[●●●●●○○○○○]"),
            (100.0, "[●●●●●●●●●●]"),
            (-20.0, "[○○○○○○○○○○]"),
            (150.0, "[●●●●●●●●●●]"),
            (25.0, "[●●○○○○○○○○]"),
        ],
    )
    def test_bar_clamps_and_rounds(self, pct: float, expected: str) -> None:
        assert build_progress_bar(pct) == expected

    def test_custom_width_and_chars(self) -> None:
        assert build_progress_bar(100.0, width=4, filled_char="#", empty_char="-") == "[####]"


class TestFormatSize:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (0.0, "0 B"),
            (512.0, "512 B"),
            (1023.0, "1023 B"),
            (1024.0, "1.0 KB"),
            (1536.0, "1.5 KB"),
            (1024 * 1024, "1.00 MB"),
            (5 * 1024 * 1024, "5.00 MB"),
            (1024**3, "1.00 GB"),
            (2.5 * 1024**3, "2.50 GB"),
        ],
    )
    def test_units(self, value: float, expected: str) -> None:
        assert format_size(value) == expected


class TestFormatDuration:
    def test_compact_minutes_and_hours(self) -> None:
        assert format_duration(65, style="compact") == "01:05"
        assert format_duration(3661, style="compact") == "1:01:01"
        assert format_duration(600, style="compact") == "10:00"

    @pytest.mark.parametrize("raw", [None, 0, -5, "soon", float("inf")])
    def test_compact_unknown(self, raw: object) -> None:
        assert format_duration(raw, style="compact") == UNKNOWN_TIME  # pyright: ignore[reportArgumentType]

    def test_verbose(self) -> None:
        assert format_duration(0) == "0 seconds"
        assert format_duration(1) == "1 second"
        assert format_duration(60) == "1 minute"
        assert format_duration(120) == "2 minutes"
        assert format_duration(3600) == "1 hour"
        assert format_duration(3661) == "1 hour 1 minute 1 second"
        assert format_duration(7322) == "2 hours 2 minutes 2 seconds"

    @pytest.mark.parametrize("raw", [None, -1, "x"])
    def test_verbose_unknown(self, raw: object) -> None:
        assert format_duration(raw) == "Unknown"  # pyright: ignore[reportArgumentType]


class TestTransferStatus:
    def test_reset_clears_everything(self) -> None:
        entry = make_entry(
            status="error",
            progress_pct=99.0,
            current_bytes=9.0,
            total_bytes=9.0,
            speed=9.0,
            eta=9.0,
            elapsed=9.0,
            error_msg="boom",
            bt_seeders=3,
            bt_leechers=4,
        )
        reset_transfer_status(entry, status="uploading")
        assert entry == {
            "id": "abcd1234",
            "filename": "file.bin",
            "status": "uploading",
            "progress_pct": 0.0,
            "current_bytes": 0.0,
            "total_bytes": 0.0,
            "speed": 0.0,
            "eta": 0.0,
            "elapsed": 0.0,
            "error_msg": "",
            "bt_seeders": 0,
            "bt_leechers": 0,
        }

    def test_update_computes_pct_speed_eta(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(upload_module.time, "time", lambda: 1010.0)
        entry = make_entry()
        current, tick = update_transfer_status(
            entry,
            current=500,
            total=1000,
            started_at=1000.0,
            last_bytes=400,
            last_tick=1009.0,
            status="downloading",
        )
        assert (current, tick) == (500.0, 1010.0)
        assert entry["progress_pct"] == 50.0
        assert entry["speed"] == 100.0  # (500-400) / 1s
        assert entry["eta"] == 5.0  # (1000-500) / 100
        assert entry["elapsed"] == 10.0

    def test_update_zero_total_and_complete(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(upload_module.time, "time", lambda: 1000.0)
        entry = make_entry()
        update_transfer_status(
            entry,
            current=0,
            total=0,
            started_at=1000.0,
            last_bytes=0.0,
            last_tick=1000.0,
            status="downloading",
        )
        assert entry["progress_pct"] == 0.0
        assert entry["eta"] == 0.0
        update_transfer_status(
            entry,
            current=1000,
            total=1000,
            started_at=1000.0,
            last_bytes=500.0,
            last_tick=1000.0,
            status="complete",
        )
        assert entry["eta"] == 0.0  # nothing remaining


class TestRaiseIfCancelled:
    def test_unset_event_is_noop(self) -> None:
        entry = make_entry(status="downloading")
        raise_if_cancelled(asyncio.Event(), entry)
        assert entry["status"] == "downloading"

    def test_set_event_marks_and_raises(self) -> None:
        event = asyncio.Event()
        event.set()
        entry = make_entry(status="downloading")
        with pytest.raises(asyncio.CancelledError):
            raise_if_cancelled(event, entry)
        assert entry["status"] == "cancelled"


@pytest.mark.asyncio
class TestProgressCallback:
    async def test_callback_updates_entry_and_schedules_refresh(self) -> None:
        entry = make_entry()
        refreshes: list[bool] = []

        async def _refresh() -> None:
            refreshes.append(True)

        callback = make_transfer_progress_callback(
            status_entry=entry,
            cancel_event=asyncio.Event(),
            refresh=_refresh,
            started_at=time.time(),
            status="uploading",
        )
        await callback(250, 1000)
        await asyncio.sleep(0)  # let the scheduled refresh task run
        assert entry["status"] == "uploading"
        assert entry["progress_pct"] == 25.0
        assert refreshes == [True]

    async def test_callback_raises_when_cancelled(self) -> None:
        entry = make_entry()
        event = asyncio.Event()
        event.set()

        async def _refresh() -> None:
            return None

        callback = make_transfer_progress_callback(
            status_entry=entry,
            cancel_event=event,
            refresh=_refresh,
            started_at=time.time(),
            status="uploading",
        )
        with pytest.raises(asyncio.CancelledError):
            await callback(1, 10)
        assert entry["status"] == "cancelled"


class TestResolvePathInDownloadDir:
    def test_inside_and_outside(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "downloads"
        monkeypatch.setattr(upload_module, "_DOWNLOADS_DIR", root)
        assert resolve_path_in_download_dir(str(root / "a.txt")) == (root / "a.txt").resolve()
        assert resolve_path_in_download_dir(str(tmp_path / "escape.txt")) is None
        assert resolve_path_in_download_dir("a.txt") == (root / "a.txt").resolve()


class TestTgMessageLink:
    def test_supergroup_link(self) -> None:
        assert tg_message_link(-1001234567890, 42) == "https://t.me/c/1234567890/42"

    @pytest.mark.parametrize("chat_id", [12345, -12345, -999999])
    def test_non_supergroup_has_no_link(self, chat_id: int) -> None:
        assert tg_message_link(chat_id, 42) == ""


class TestDetectMediaType:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("song.mp3", "audio"),
            ("clip.mp4", "video"),
            ("movie.mkv", "video"),
            ("archive.zip", "document"),
            ("noext", "document"),
        ],
    )
    def test_guess(self, name: str, expected: str) -> None:
        assert detect_tg_media_type(Path(name)) == expected


def _safe_message_with(**media: object) -> SafeMessage:
    base: dict[str, object] = {
        "document": None,
        "video": None,
        "audio": None,
        "animation": None,
        "voice": None,
        "video_note": None,
        "photo": None,
        "from_user": make_user(),
    }
    base.update(media)
    return SafeMessage(cast(Message, SimpleNamespace(**base)))


class TestMediaFileName:
    def test_document_name_preferred(self) -> None:
        msg = _safe_message_with(
            document=SimpleNamespace(file_name="a.pdf", file_id="fid1")
        )
        assert media_file_name(msg) == "a.pdf"

    def test_fallback_names_from_file_id(self) -> None:
        cases = [
            ({"video": SimpleNamespace(file_name=None, file_id="v1")}, "v1.mp4"),
            ({"audio": SimpleNamespace(file_name=None, file_id="a1")}, "a1.mp3"),
            ({"voice": SimpleNamespace(file_id="vo1")}, "vo1.ogg"),
            ({"video_note": SimpleNamespace(file_id="vn1")}, "vn1.mp4"),
            ({"photo": SimpleNamespace(file_id="p1")}, "p1.jpg"),
            ({"document": SimpleNamespace(file_name=None, file_id="d1")}, "d1"),
        ]
        for media, expected in cases:
            assert media_file_name(_safe_message_with(**media)) == expected

    def test_no_media_returns_none(self) -> None:
        assert media_file_name(_safe_message_with()) is None


class TestBuildPanelText:
    def test_empty(self) -> None:
        assert build_panel_text([]) == "Nothing to show."

    def test_pending_complete_error_cancelled_blocks(self) -> None:
        text = build_panel_text(
            [
                make_entry(id="id1", status="pending", filename="queued.bin"),
                make_entry(id="id2", status="complete", filename="done.bin", total_bytes=2048),
                make_entry(id="id3", status="error", filename="bad.bin", error_msg="boom"),
                make_entry(id="id4", status="cancelled", filename="stop.bin"),
            ]
        )
        assert "> **Name :** `queued.bin`\n**ID :** `id1` | ⏳ Queued" in text
        assert "✅ Complete | **Size :** 2.0 KB" in text
        assert "❌ boom" in text
        assert "🚫 Cancelled" in text
        assert text.count("\n\n") == 3

    def test_downloading_block_includes_bar_speed_peers_eta(self) -> None:
        text = build_panel_text(
            [
                make_entry(
                    status="downloading",
                    progress_pct=50.0,
                    current_bytes=500,
                    total_bytes=1000,
                    speed=100,
                    eta=5,
                    elapsed=65,
                    bt_seeders=3,
                    bt_leechers=2,
                )
            ]
        )
        assert "⬇️ Downloading" in text
        assert "[●●●●●○○○○○] **50.0%**" in text
        assert "**Size :** 500 B / 1000 B" in text
        assert "**Speed :** 100 B/s" in text
        assert "**S :** 3 | **L :** 2" in text
        assert "**Elapsed :** 01:05 | **ETA :** 00:05" in text

    def test_uploading_unknown_total_and_zero_eta(self) -> None:
        text = build_panel_text(
            [make_entry(status="uploading", total_bytes=0, eta=0, elapsed=0)]
        )
        assert "⬆️ Uploading" in text
        assert "/ Unknown" in text
        assert UNKNOWN_TIME in text

    def test_processing_and_unknown_status(self) -> None:
        text = build_panel_text(
            [
                make_entry(id="p1", status="processing", progress_pct=10.0),
                make_entry(id="p2", status="weird", filename=""),
            ]
        )
        assert "⚙️ Processing" in text
        assert "**ID :** `p2` | weird" in text
        assert "`unknown`" in text  # empty filename falls back to "unknown"


class _RecordingClient:
    """Fake client recording send_* kwargs; optionally fails video sends."""

    def __init__(self, *, fail_video: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self._fail_video = fail_video

    def _sent(self, method: str, kwargs: dict[str, object]) -> Message:
        self.calls.append((method, kwargs))
        return cast(Message, SimpleNamespace(id=99))

    async def send_document(self, _chat_id: int, _path: str, **kwargs: object) -> Message:
        return self._sent("send_document", kwargs)

    async def send_audio(self, _chat_id: int, _path: str, **kwargs: object) -> Message:
        return self._sent("send_audio", kwargs)

    async def send_video(self, _chat_id: int, _path: str, **kwargs: object) -> Message:
        if self._fail_video:
            self.calls.append(("send_video", kwargs))
            raise RuntimeError("video send failed")
        return self._sent("send_video", kwargs)


def _metadata() -> TelegramUploadMetadata:
    return TelegramUploadMetadata(
        duration=3,
        width=640,
        height=480,
        performer=None,
        track_title=None,
        thumbnail_path=None,
    )


@pytest.mark.asyncio
class TestSendTelegramMediaReplyParameters:
    """Kurigram deprecated ``reply_to_message_id``; sends must use ReplyParameters."""

    async def _send(
        self,
        client: _RecordingClient,
        *,
        media_type: str,
        reply_to: int | None,
        fallback: bool = False,
    ) -> None:
        await send_telegram_media(
            cast(Client, client),
            chat_id=-100123,
            file_path=Path("file.bin"),
            file_name="file.bin",
            caption="cap",
            media_type=media_type,  # pyright: ignore[reportArgumentType]
            progress=None,
            metadata=_metadata(),
            fallback_to_document=fallback,
            reply_to_message_id=reply_to,
        )

    @pytest.mark.parametrize(
        ("media_type", "method"),
        [("document", "send_document"), ("audio", "send_audio"), ("video", "send_video")],
    )
    async def test_reply_id_mapped_to_reply_parameters(
        self, media_type: str, method: str
    ) -> None:
        client = _RecordingClient()
        await self._send(client, media_type=media_type, reply_to=77)
        called_method, kwargs = client.calls[0]
        assert called_method == method
        assert "reply_to_message_id" not in kwargs
        reply_parameters = cast(ReplyParameters, kwargs["reply_parameters"])
        assert reply_parameters.message_id == 77

    async def test_no_reply_id_passes_none_reply_parameters(self) -> None:
        client = _RecordingClient()
        await self._send(client, media_type="document", reply_to=None)
        _method, kwargs = client.calls[0]
        assert kwargs["reply_parameters"] is None
        assert "reply_to_message_id" not in kwargs

    async def test_document_fallback_keeps_reply_parameters(self) -> None:
        client = _RecordingClient(fail_video=True)
        await self._send(client, media_type="video", reply_to=55, fallback=True)
        assert [m for m, _ in client.calls] == ["send_video", "send_document"]
        fallback_kwargs = client.calls[1][1]
        fallback_params = cast(ReplyParameters, fallback_kwargs["reply_parameters"])
        assert fallback_params.message_id == 55


@pytest.mark.asyncio
class TestIsHtmlFile:
    @pytest.mark.parametrize(
        "content",
        [
            b"<!DOCTYPE html><html>challenge</html>",
            b"<html lang=\"en\">oops</html>",
            b"<HTML>upper</HTML>",
            b"  \r\n\t<html>leading whitespace</html>",
            b"\xef\xbb\xbf<html>bom</html>",
            b"<?xml version=\"1.0\"?><html>xhtml</html>",
        ],
    )
    async def test_html_pages_detected(self, content: bytes, tmp_path: Path) -> None:
        target = tmp_path / "download.bin"
        target.write_bytes(content)
        assert await is_html_file(target) is True

    @pytest.mark.parametrize(
        "content",
        [
            b"PK\x03\x04fake-zip-payload",
            b"%PDF-1.7 real pdf",
            b"plain text, not a page",
            b"",
            b"<?xml version=\"1.0\"?><rss>feed</rss>",
        ],
    )
    async def test_real_payloads_not_flagged(self, content: bytes, tmp_path: Path) -> None:
        target = tmp_path / "download.bin"
        target.write_bytes(content)
        assert await is_html_file(target) is False

    async def test_missing_file_returns_false(self, tmp_path: Path) -> None:
        assert await is_html_file(tmp_path / "missing.bin") is False

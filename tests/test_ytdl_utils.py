"""yt-dlp validation/formatting tests (``utils.ytdl_utils`` pure helpers).

Pins the SSRF URL guard, format-id allow-list (callback-data safety,
AGENTS.md invariant 8), codec labels, session-owner checks (invariant 9),
and the 64-byte-capped format-button builders. No network/yt-dlp execution.
"""

import asyncio
from collections.abc import Mapping
from types import SimpleNamespace
from typing import cast

import pytest
from pyrogram.types import CallbackQuery

from core.message import SafeCallbackQuery
from tests.conftest import make_user
from tests.test_download_upload import make_entry
from utils.download_upload import StatusEntry
from utils.ytdl_utils import (
    build_audio_format_buttons,
    build_video_format_buttons,
    normalize_acodec,
    normalize_vcodec,
    raise_if_ytdl_cancelled,
    validate_format_id,
    validate_session_owner,
    validate_url,
)


class TestValidateUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com/watch?v=abc",
            "http://example.com/file",
            "https://8.8.8.8/video",
            "http://172.32.0.1/outside-172-private-range",
            "https://sub.domain.example.co.uk/x",
        ],
    )
    def test_public_urls_accepted(self, url: str) -> None:
        assert validate_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "http://10.0.0.5/admin",
            "http://172.16.0.1/x",
            "http://172.31.255.255/x",
            "http://192.168.1.1/x",
            "http://127.0.0.1/x",
            "http://127.1.2.3/x",
            "http://[::1]/x",
            "http://[fd00::1]/x",
            "http://[fc12::1]/x",
        ],
    )
    def test_private_and_loopback_ip_literals_rejected(self, url: str) -> None:
        assert validate_url(url) is False

    @pytest.mark.parametrize(
        "url",
        [
            "ftp://example.com/file",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "magnet:?xt=urn:btih:abc",
            "//example.com/no-scheme",
            "/relative/path",
            "https://",
            "",
            "not a url",
        ],
    )
    def test_bad_schemes_and_shapes_rejected(self, url: str) -> None:
        assert validate_url(url) is False


class TestValidateFormatId:
    @pytest.mark.parametrize(
        "fmt",
        ["137", "best", "bestvideo+bestaudio", "a/b", "x.y_z-1+2", "0" * 64],
    )
    def test_allowed_tokens(self, fmt: str) -> None:
        assert validate_format_id(fmt) is True

    @pytest.mark.parametrize(
        "fmt",
        ["", "a b", "a;b", "a|b", "a&b", "$(rm -rf)", "x" * 65, "café", "a,b"],
    )
    def test_rejected_tokens(self, fmt: str) -> None:
        assert validate_format_id(fmt) is False


class TestNormalizeCodecs:
    @pytest.mark.parametrize(
        ("codec", "expected"),
        [
            ("avc1.640028", "H.264"),
            ("avc", "H.264"),
            ("h264", "H.264"),
            ("HVC1", "H.265"),
            ("hev1", "H.265"),
            ("h265", "H.265"),
            ("vp09.00.10.08", "VP9"),
            ("vp9", "VP9"),
            ("vp08", "VP8"),
            ("av01.0.05M", "AV1"),
            ("av1", "AV1"),
            ("mp4v.20.8", "MPEG-4"),
            ("someunknowncodec", "someunknowncodec"),
            ("", ""),
        ],
    )
    def test_vcodec(self, codec: str, expected: str) -> None:
        assert normalize_vcodec(codec) == expected

    @pytest.mark.parametrize(
        ("codec", "expected"),
        [
            ("mp4a.40.2", "AAC"),
            ("aac", "AAC"),
            ("opus", "opus"),
            ("vorbis", "vorbis"),
            ("mp3", "MP3"),
            ("ac-3", "AC-3"),
            ("ac3", "AC-3"),
            ("ec-3", "E-AC-3"),
            ("flac", "FLAC"),
            ("unknown-audio", "unknown-audio"),
        ],
    )
    def test_acodec(self, codec: str, expected: str) -> None:
        assert normalize_acodec(codec) == expected


class TestRaiseIfYtdlCancelled:
    def test_unset_event_noop(self) -> None:
        entry: StatusEntry = make_entry(status="downloading")
        raise_if_ytdl_cancelled(asyncio.Event(), entry)
        assert entry["status"] == "downloading"

    def test_set_event_marks_entry_and_raises(self) -> None:
        event = asyncio.Event()
        event.set()
        entry: StatusEntry = make_entry(status="downloading", error_msg="previous")
        with pytest.raises(asyncio.CancelledError):
            raise_if_ytdl_cancelled(event, entry)
        assert entry["status"] == "cancelled"
        assert entry["error_msg"] == ""

    def test_set_event_without_entry_raises(self) -> None:
        event = asyncio.Event()
        event.set()
        with pytest.raises(asyncio.CancelledError):
            raise_if_ytdl_cancelled(event)


def _fake_query(user_id: int | None) -> tuple[SafeCallbackQuery, list[str]]:
    answers: list[str] = []

    async def _answer(text: str = "", **_kw: object) -> None:
        answers.append(text)

    raw = cast(
        CallbackQuery,
        SimpleNamespace(
            from_user=make_user(user_id) if user_id is not None else None,
            answer=_answer,
        ),
    )
    return SafeCallbackQuery(raw), answers


@pytest.mark.asyncio
class TestValidateSessionOwner:
    _STATE: Mapping[str, Mapping[str, object]] = {"abcd1234": {"user_id": 111}}

    async def test_owner_passes_without_alert(self) -> None:
        query, answers = _fake_query(111)
        assert await validate_session_owner(query, self._STATE, "abcd1234") is True
        assert answers == []

    async def test_missing_session_rejected(self) -> None:
        query, answers = _fake_query(111)
        assert await validate_session_owner(query, self._STATE, "nope0000") is False
        assert answers == ["Session expired or invalid."]

    async def test_other_user_rejected(self) -> None:
        query, answers = _fake_query(999)
        assert await validate_session_owner(query, self._STATE, "abcd1234") is False
        assert answers == ["This session belongs to another user."]

    async def test_missing_user_rejected(self) -> None:
        query, answers = _fake_query(None)
        assert await validate_session_owner(query, self._STATE, "abcd1234") is False
        assert answers == ["Session expired or invalid."]


def _video_fmt(
    format_id: str,
    *,
    height: int = 720,
    vcodec: str = "avc1.4d401f",
    vbr: float = 1000.0,
    protocol: str = "https",
    ext: str = "mp4",
) -> dict[str, object]:
    return {
        "format_id": format_id,
        "height": height,
        "vcodec": vcodec,
        "vbr": vbr,
        "protocol": protocol,
        "ext": ext,
    }


class TestBuildVideoFormatButtons:
    def test_dedups_same_height_codec_keeping_highest_bitrate(self) -> None:
        buttons = build_video_format_buttons(
            [
                _video_fmt("low", vbr=1000.0),
                _video_fmt("high", vbr=2500.0),
                _video_fmt("mid", vbr=1800.0),
            ],
            "abcd1234",
        )
        assert len(buttons) == 1
        assert buttons[0][0].callback_data == "ytdl_dl_abcd1234_high"

    def test_hls_kept_separate_from_non_hls(self) -> None:
        buttons = build_video_format_buttons(
            [
                _video_fmt("plain", protocol="https"),
                _video_fmt("hls", protocol="m3u8_native"),
            ],
            "abcd1234",
        )
        callback_datas = {row[0].callback_data for row in buttons}
        assert callback_datas == {"ytdl_dl_abcd1234_plain", "ytdl_dl_abcd1234_hls"}

    def test_sorted_by_height_descending_and_capped_at_8(self) -> None:
        formats = [
            _video_fmt(f"f{h}", height=h, vcodec=f"vp9.{h}") for h in range(100, 1300, 100)
        ]
        buttons = build_video_format_buttons(formats, "abcd1234")
        assert len(buttons) == 8
        heights = [int(row[0].text.split(" ")[1].rstrip("p•").strip("🎬 ")) for row in buttons]
        assert heights == sorted(heights, reverse=True)
        assert all(len(row[0].callback_data or "") <= 64 for row in buttons)

    def test_unsafe_format_ids_skipped(self) -> None:
        buttons = build_video_format_buttons(
            [_video_fmt("bad;rm"), _video_fmt("good1", height=360)],
            "abcd1234",
        )
        callback_datas = {row[0].callback_data for row in buttons}
        assert callback_datas == {"ytdl_dl_abcd1234_good1"}

    def test_no_usable_formats_yields_best_button(self) -> None:
        buttons = build_video_format_buttons(
            [
                {"format_id": "x", "vcodec": "none", "height": 720},
                {"format_id": "y", "vcodec": "avc1", "height": 0},
                {"format_id": "z", "vcodec": "avc1"},
            ],
            "abcd1234",
        )
        assert len(buttons) == 1
        assert buttons[0][0].callback_data == "ytdl_dl_abcd1234_best"


def _audio_fmt(
    format_id: str,
    *,
    acodec: str = "mp4a.40.2",
    abr: float = 128.0,
    ext: str = "m4a",
    asr: int = 44100,
) -> dict[str, object]:
    return {
        "format_id": format_id,
        "acodec": acodec,
        "vcodec": "none",
        "abr": abr,
        "ext": ext,
        "asr": asr,
    }


class TestBuildAudioFormatButtons:
    def test_dedups_by_codec_and_bitrate_sorted_desc(self) -> None:
        buttons = build_audio_format_buttons(
            [
                _audio_fmt("a128", abr=128.0),
                _audio_fmt("b128", abr=128.0),  # duplicate (AAC, 128) dropped
                _audio_fmt("a256", abr=256.0),
                _audio_fmt("opus96", acodec="opus", abr=96.0, ext="ogg"),
            ],
            "abcd1234",
        )
        callback_datas = [row[0].callback_data for row in buttons]
        assert callback_datas == [
            "ytdl_dl_abcd1234_a256",
            "ytdl_dl_abcd1234_a128",
            "ytdl_dl_abcd1234_opus96",
        ]
        assert "256 kbps" in (buttons[0][0].text or "")
        assert "44 kHz" in (buttons[0][0].text or "")
        assert all(len(str(b.callback_data)) <= 64 for row in buttons for b in row)

    def test_requires_audio_only_formats(self) -> None:
        buttons = build_audio_format_buttons(
            [
                {"format_id": "v", "acodec": "mp4a", "vcodec": "avc1", "abr": 128.0},
                {"format_id": "n", "acodec": "none", "vcodec": "none", "abr": 128.0},
            ],
            "abcd1234",
        )
        assert len(buttons) == 1
        assert buttons[0][0].callback_data == "ytdl_dl_abcd1234_bestaudio"

"""Direct-link generator registry/resolver tests.

Covers the link -> generator -> direct URL -> aria2c flow shared by
/download and /upload: regex matching, fallback to the original URL when
nothing matches or generation fails, SSRF re-validation of generated URLs,
the user-facing detection notice, and module-named logging.
"""

import asyncio
import logging
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.types import Message

import utils.direct_link_generator as dlg
from core.message import SafeMessage
from plugins import download as download_module
from plugins import upload as upload_module
from plugins.download import download_command
from plugins.upload import _run_upload
from tests.conftest import FakeClient, make_chat, make_user
from tests.test_download_upload import make_entry
from utils.aria2_client import ChatDownloadState
from utils.direct_link_generator.base import DirectLinkError, ResolvedLink
from utils.direct_link_generator.buzzheavier import BuzzHeavierGenerator
from utils.direct_link_generator.fuckingfast import FuckingFastGenerator
from utils.download_upload import TelegramUploadMetadata

pytestmark = pytest.mark.usefixtures("clean_registries")

PAGE_URL = "https://fake.example/page/1"
DIRECT_URL = "https://cdn.example.net/files/real.zip"


class FakeGenerator:
    """Configurable generator matching ``fake.example`` page URLs."""

    name = "fake_site"
    pattern: re.Pattern[str] = re.compile(r"^https://fake\.example/")

    def __init__(
        self,
        *,
        direct_url: str = DIRECT_URL,
        filename: str | None = "real.zip",
        headers: dict[str, str] | None = None,
        exc: Exception | None = None,
        delay: float = 0.0,
    ) -> None:
        self._direct_url = direct_url
        self._filename = filename
        self._headers = headers if headers is not None else {"User-Agent": "test-agent"}
        self._exc = exc
        self._delay = delay
        self.seen_urls: list[str] = []

    async def generate(self, url: str) -> ResolvedLink:
        """Returns the scripted resolution (or raises/sleeps as configured)."""
        self.seen_urls.append(url)
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._exc is not None:
            raise self._exc
        return ResolvedLink(
            direct_url=self._direct_url,
            filename=self._filename,
            headers=self._headers,
            source_url=url,
            generator=self.name,
        )


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> list[FakeGenerator]:
    """Starts each test with an empty generator registry."""
    monkeypatch.setattr(dlg, "GENERATORS", [])
    return dlg.GENERATORS  # pyright: ignore[reportReturnType]


@pytest.mark.asyncio
class TestResolver:
    async def test_no_match_falls_back_to_original(self, registry: list[FakeGenerator]) -> None:
        _ = registry
        result = await dlg.resolve_direct_link("https://other.example/file.zip")
        assert result["direct_url"] == "https://other.example/file.zip"
        assert result["generator"] is None
        assert dlg.match_generator("https://other.example/file.zip") is None

    async def test_match_resolves_and_sanitizes_filename(
        self, registry: list[FakeGenerator]
    ) -> None:
        fake = FakeGenerator(filename="../evil/real.zip")
        registry.append(fake)  # pyright: ignore[reportArgumentType]
        assert dlg.match_generator(PAGE_URL) is fake

        result = await dlg.resolve_direct_link(PAGE_URL)

        assert result["direct_url"] == DIRECT_URL
        assert result["filename"] == "real.zip"
        assert result["headers"] == {"User-Agent": "test-agent"}
        assert result["source_url"] == PAGE_URL
        assert result["generator"] == "fake_site"
        assert fake.seen_urls == [PAGE_URL]

    async def test_generator_failure_falls_back(self, registry: list[FakeGenerator]) -> None:
        registry.append(FakeGenerator(exc=DirectLinkError("no link found")))  # pyright: ignore[reportArgumentType]
        result = await dlg.resolve_direct_link(PAGE_URL)
        assert result["direct_url"] == PAGE_URL
        assert result["generator"] is None

    async def test_generator_timeout_falls_back(
        self, registry: list[FakeGenerator], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registry.append(FakeGenerator(delay=5.0))  # pyright: ignore[reportArgumentType]
        monkeypatch.setattr(dlg, "_RESOLVE_TIMEOUT_SECONDS", 0.05)
        result = await dlg.resolve_direct_link(PAGE_URL)
        assert result["direct_url"] == PAGE_URL
        assert result["generator"] is None

    async def test_unsafe_generated_url_falls_back(
        self, registry: list[FakeGenerator]
    ) -> None:
        registry.append(FakeGenerator(direct_url="http://192.168.1.1/real.zip"))  # pyright: ignore[reportArgumentType]
        result = await dlg.resolve_direct_link(PAGE_URL)
        assert result["direct_url"] == PAGE_URL
        assert result["generator"] is None

    async def test_success_logged_under_generator_module_name(
        self, registry: list[FakeGenerator], caplog: pytest.LogCaptureFixture
    ) -> None:
        FakeGenerator.__module__ = "utils.direct_link_generator.fake_site"
        registry.append(FakeGenerator())  # pyright: ignore[reportArgumentType]
        with caplog.at_level(logging.INFO, logger="utils.direct_link_generator.fake_site"):
            await dlg.resolve_direct_link(PAGE_URL)
        records = [
            r for r in caplog.records if r.name == "utils.direct_link_generator.fake_site"
        ]
        assert records
        assert "generated direct link" in records[0].getMessage()
        assert DIRECT_URL in records[0].getMessage()


def _command_message(
    command: list[str],
) -> tuple[SafeMessage, list[str], list[str]]:
    """Fake command message recording reply_text sends and text edits."""
    replies: list[str] = []
    edits: list[str] = []

    async def _edit_text(text: str, **_kwargs: object) -> None:
        edits.append(text)

    async def _reply_text(text: str, **_kwargs: object) -> Message:
        replies.append(text)
        return cast(Message, raw)

    raw = cast(
        Message,
        SimpleNamespace(
            id=77,
            reply_to_message=None,
            document=None,
            command=command,
            from_user=make_user(111),
            chat=make_chat(-100123),
            reply_text=_reply_text,
            edit_text=_edit_text,
        ),
    )
    return SafeMessage(raw), replies, edits


@pytest.mark.asyncio
class TestDownloadFlow:
    async def _run_download(
        self,
        monkeypatch: pytest.MonkeyPatch,
        url: str,
    ) -> tuple[list[tuple[str, dict[str, object]]], list[str], list[str]]:
        add_calls: list[tuple[str, dict[str, object]]] = []

        async def _fake_add_uri(url_: str, **kwargs: object) -> str:
            add_calls.append((url_, kwargs))
            return "gidDL12345"

        async def _noop(*_args: object, **_kwargs: object) -> None:
            return None

        async def _healthy() -> bool:
            return True

        monkeypatch.setattr(download_module, "is_available", lambda: True)
        monkeypatch.setattr(download_module, "health_check", _healthy)
        monkeypatch.setattr(download_module, "add_uri", _fake_add_uri)
        monkeypatch.setattr(download_module, "_monitor_download", _noop)
        monkeypatch.setattr(download_module, "refresh_status_message", _noop)

        message, replies, edits = _command_message(["download", url])
        await download_command(FakeClient().as_client(), message)
        return add_calls, replies, edits

    async def test_detected_direct_link_notifies_and_resolves(
        self, registry: list[FakeGenerator], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registry.append(FakeGenerator())  # pyright: ignore[reportArgumentType]
        add_calls, replies, edits = await self._run_download(monkeypatch, PAGE_URL)

        assert add_calls == [
            (
                DIRECT_URL,
                {"headers": {"User-Agent": "test-agent"}, "out": "real.zip"},
            )
        ]
        assert len(replies) == 1
        assert "Direct link detected" in replies[0]
        assert "fake_site" in replies[0]
        assert edits == ["✅ Direct link generated — downloading…"]

    async def test_generator_failure_notifies_fallback_and_uses_original(
        self, registry: list[FakeGenerator], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registry.append(FakeGenerator(exc=DirectLinkError("gone")))  # pyright: ignore[reportArgumentType]
        add_calls, replies, edits = await self._run_download(monkeypatch, PAGE_URL)

        assert add_calls[0][0] == PAGE_URL
        assert "Direct link detected" in replies[0]
        assert edits == ["⚠️ Could not generate a direct link — trying the original URL."]

    async def test_no_match_downloads_original_without_notice(
        self, registry: list[FakeGenerator], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ = registry
        add_calls, replies, edits = await self._run_download(
            monkeypatch, "https://other.example/file.zip"
        )
        assert add_calls[0][0] == "https://other.example/file.zip"
        assert replies == []
        assert edits == []


@pytest.mark.asyncio
class TestUploadFlow:
    async def test_url_mode_resolves_before_aria2_and_shows_processing(
        self,
        registry: list[FakeGenerator],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        registry.append(FakeGenerator())  # pyright: ignore[reportArgumentType]
        downloaded = tmp_path / "real.zip"
        downloaded.write_bytes(b"payload")
        add_calls: list[tuple[str, dict[str, object]]] = []
        panel_statuses: list[str] = []

        async def _fake_add_uri(url_: str, **kwargs: object) -> str:
            add_calls.append((url_, kwargs))
            return "gidUP12345"

        async def _fake_tell_status(_gid: str) -> dict[str, object]:
            return {
                "status": "complete",
                "totalLength": str(len(b"payload")),
                "completedLength": str(len(b"payload")),
                "downloadSpeed": "0",
                "files": [{"path": str(downloaded)}],
            }

        async def _fake_probe(*_args: object, **_kwargs: object) -> TelegramUploadMetadata:
            return TelegramUploadMetadata(
                duration=0, width=0, height=0, performer=None,
                track_title=None, thumbnail_path=None,
            )

        async def _fake_send(*_args: object, **_kwargs: object) -> Message:
            return cast(Message, SimpleNamespace(id=5))

        async def _fake_refresh(
            _client: Client, _chat_id: int, state: ChatDownloadState, **_kwargs: object
        ) -> None:
            entry = state.generic_entries.get("up123456")
            if entry is not None:
                panel_statuses.append(str(entry.get("status")))

        monkeypatch.setattr(upload_module, "is_available", lambda: True)
        monkeypatch.setattr(upload_module, "add_uri", _fake_add_uri)
        monkeypatch.setattr(upload_module, "get_option", _noop_options)
        monkeypatch.setattr(upload_module, "tell_status", _fake_tell_status)
        monkeypatch.setattr(upload_module, "_probe_telegram_upload_metadata", _fake_probe)
        monkeypatch.setattr(upload_module, "_send_telegram_media", _fake_send)
        monkeypatch.setattr(upload_module, "refresh_status_message", _fake_refresh)

        message, _replies, _edits = _command_message(["upload", PAGE_URL])
        status_entry = make_entry(status="pending", filename="preparing…")
        await _run_upload(
            cast(Client, FakeClient()),
            message,
            "up123456",
            status_entry,
            asyncio.Event(),
            "tg",
            [PAGE_URL],
        )

        assert add_calls == [
            (
                DIRECT_URL,
                {"headers": {"User-Agent": "test-agent"}, "out": "real.zip"},
            )
        ]
        assert "processing" in panel_statuses

    async def test_html_download_aborted_before_upload(
        self,
        registry: list[FakeGenerator],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _ = registry  # no generator: plain URL path also sniffs the result
        html_file = tmp_path / "file.zip"
        html_file.write_bytes(b"<!DOCTYPE html><html>challenge</html>")
        send_called = False

        async def _fake_add_uri(url_: str, **_kwargs: object) -> str:
            _ = url_
            return "gidUPHTML1"

        async def _fake_tell_status(_gid: str) -> dict[str, object]:
            return {
                "status": "complete",
                "totalLength": "38",
                "completedLength": "38",
                "downloadSpeed": "0",
                "files": [{"path": str(html_file)}],
            }

        async def _fake_probe(*_args: object, **_kwargs: object) -> TelegramUploadMetadata:
            return TelegramUploadMetadata(
                duration=0, width=0, height=0, performer=None,
                track_title=None, thumbnail_path=None,
            )

        async def _fake_send(*_args: object, **_kwargs: object) -> Message:
            nonlocal send_called
            send_called = True
            return cast(Message, SimpleNamespace(id=5))

        async def _noop(*_args: object, **_kwargs: object) -> None:
            return None

        monkeypatch.setattr(upload_module, "is_available", lambda: True)
        monkeypatch.setattr(upload_module, "add_uri", _fake_add_uri)
        monkeypatch.setattr(upload_module, "get_option", _noop_options)
        monkeypatch.setattr(upload_module, "tell_status", _fake_tell_status)
        monkeypatch.setattr(upload_module, "_probe_telegram_upload_metadata", _fake_probe)
        monkeypatch.setattr(upload_module, "_send_telegram_media", _fake_send)
        monkeypatch.setattr(upload_module, "refresh_status_message", _noop)

        message, replies, _edits = _command_message(
            ["upload", "https://other.example/file.zip"]
        )
        status_entry = make_entry(status="pending", filename="preparing…")
        await _run_upload(
            cast(Client, FakeClient()),
            message,
            "up123456",
            status_entry,
            asyncio.Event(),
            "tg",
            ["https://other.example/file.zip"],
        )

        assert send_called is False
        assert not html_file.exists()
        assert any("Download aborted" in r and "HTML page" in r for r in replies)


async def _noop_options(_gid: str) -> dict[str, str]:
    return {}


BUZZ_URL = "https://buzzheavier.com/euy7e9x8msz6"
BUZZ_DIRECT = "https://ts.buzzheavier.com/d/euy7e9x8msz6?v=tok123"
BUZZ_LANDING_HTML = (
    "<html><head><title>movie.mkv - BuzzHeavier</title></head><body>"
    '<p class="file-name">movie.mkv</p>'
    '<span class="size">1.2 GB</span>'
    '<a class="download-btn" hx-get="/euy7e9x8msz6/download?'
    't=MTE3MDIwMDAwMDA=.signature">Download</a>'
    '<a hx-get="/euy7e9x8msz6/download?t=MTE3MDIwMDAwMDA=.sig2&amp;alt=true">Mirror</a>'
    "</body></html>"
)


class _FakeCurlResponse:
    def __init__(self, status_code: int, text: str, headers: dict[str, str]) -> None:
        self.status_code = status_code
        self.text = text
        self.headers = headers


def _install_fake_curl(
    monkeypatch: pytest.MonkeyPatch,
    *,
    landing_status: int = 200,
    landing_html: str = BUZZ_LANDING_HTML,
    download_status: int = 204,
    redirect: str | None = BUZZ_DIRECT,
) -> list[dict[str, object]]:
    """Replaces curl_cffi with a scripted landing/download session."""
    calls: list[dict[str, object]] = []

    class _FakeSession:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "_FakeSession":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(
            self, url: str, headers: dict[str, str] | None = None, **_kwargs: object
        ) -> _FakeCurlResponse:
            calls.append({"url": url, "headers": headers})
            if "/download?" in url:
                hdrs = {"hx-redirect": redirect} if redirect else {}
                return _FakeCurlResponse(download_status, "", hdrs)
            return _FakeCurlResponse(landing_status, landing_html, {})

    package = ModuleType("curl_cffi")
    requests_module = ModuleType("curl_cffi.requests")
    requests_module.AsyncSession = _FakeSession  # pyright: ignore[reportAttributeAccessIssue]
    package.requests = requests_module  # pyright: ignore[reportAttributeAccessIssue]
    monkeypatch.setitem(sys.modules, "curl_cffi", package)
    monkeypatch.setitem(sys.modules, "curl_cffi.requests", requests_module)
    return calls


class TestBuzzHeavierPattern:
    @pytest.mark.parametrize(
        "url",
        [
            "https://buzzheavier.com/euy7e9x8msz6",
            "https://www.buzzheavier.com/euy7e9x8msz6",
            "http://buzzheavier.com/euy7e9x8msz6",
            "https://buzzheavier.com/euy7e9x8msz6/",
            "https://buzzheavier.com/euy7e9x8msz6?ref=x",
            "https://buzzheavier.com/euy7e9x8msz6/download?t=abc.def",
        ],
    )
    def test_matches_buzzheavier_urls(self, url: str) -> None:
        assert BuzzHeavierGenerator.pattern.search(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://evilbuzzheavier.com/euy7e9x8msz6",
            "https://buzzheavier.com.evil.example/euy7e9x8msz6",
            "https://buzzheavier.com/abc",
            "https://example.com/euy7e9x8msz6",
            "magnet:?xt=urn:btih:abc",
        ],
    )
    def test_rejects_lookalikes(self, url: str) -> None:
        assert BuzzHeavierGenerator.pattern.search(url) is None


@pytest.mark.asyncio
class TestBuzzHeavierGenerate:
    async def test_extracts_direct_link_and_filename(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _install_fake_curl(monkeypatch)
        result = await BuzzHeavierGenerator().generate(BUZZ_URL)

        assert result["direct_url"] == BUZZ_DIRECT
        assert result["filename"] == "movie.mkv"
        assert result["headers"] is None
        assert result["source_url"] == BUZZ_URL
        assert result["generator"] == "buzzheavier"
        # Landing fetched once, then exactly ONE /download request with HX header.
        assert calls[0]["url"] == BUZZ_URL
        download_calls = [c for c in calls if "/download?" in str(c["url"])]
        assert len(download_calls) == 1
        assert download_calls[0]["headers"] == {"HX-Request": "true"}

    async def test_landing_blocked_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_curl(monkeypatch, landing_status=403)
        with pytest.raises(DirectLinkError, match="landing page returned HTTP 403"):
            await BuzzHeavierGenerator().generate(BUZZ_URL)

    async def test_missing_download_path_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_curl(monkeypatch, landing_html="<html>no button here</html>")
        with pytest.raises(DirectLinkError, match="no hx-get download path"):
            await BuzzHeavierGenerator().generate(BUZZ_URL)

    async def test_missing_hx_redirect_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_curl(monkeypatch, redirect=None)
        with pytest.raises(DirectLinkError, match="no HX-Redirect"):
            await BuzzHeavierGenerator().generate(BUZZ_URL)

    async def test_foreign_redirect_target_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_curl(monkeypatch, redirect="https://evil.example/steal")
        with pytest.raises(DirectLinkError, match="unexpected HX-Redirect target"):
            await BuzzHeavierGenerator().generate(BUZZ_URL)

    async def test_resolver_integration(
        self, registry: list[FakeGenerator], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registry.append(BuzzHeavierGenerator())  # pyright: ignore[reportArgumentType]
        _install_fake_curl(monkeypatch)
        result = await dlg.resolve_direct_link(BUZZ_URL)
        assert result["direct_url"] == BUZZ_DIRECT
        assert result["generator"] == "buzzheavier"


FF_URL = "https://fuckingfast.co/aeyhadq7vdzg"
FF_DIRECT = "https://dl.fuckingfast.co/dl/signedtoken123"
FF_HTML = (
    "<html><body>"
    '<span class="text-xl">archive.rar</span>'
    '<button hx-post="/f/aeyhadq7vdzg/go">DOWNLOAD</button>'
    "</body></html>"
)


def _install_fake_curl_ff(
    monkeypatch: pytest.MonkeyPatch,
    *,
    landing_status: int = 200,
    landing_html: str = FF_HTML,
    go_status: int = 200,
    redirect: str | None = FF_DIRECT,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Replaces curl_cffi with a scripted landing-GET / go-POST session."""
    get_calls: list[dict[str, object]] = []
    post_calls: list[dict[str, object]] = []

    class _FakeSession:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "_FakeSession":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, url: str, **_kwargs: object) -> _FakeCurlResponse:
            get_calls.append({"url": url})
            return _FakeCurlResponse(landing_status, landing_html, {})

        async def post(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            data: object = None,
            **_kwargs: object,
        ) -> _FakeCurlResponse:
            post_calls.append({"url": url, "headers": headers, "data": data})
            hdrs = {"hx-redirect": redirect} if redirect else {}
            return _FakeCurlResponse(go_status, "", hdrs)

    package = ModuleType("curl_cffi")
    requests_module = ModuleType("curl_cffi.requests")
    requests_module.AsyncSession = _FakeSession  # pyright: ignore[reportAttributeAccessIssue]
    package.requests = requests_module  # pyright: ignore[reportAttributeAccessIssue]
    monkeypatch.setitem(sys.modules, "curl_cffi", package)
    monkeypatch.setitem(sys.modules, "curl_cffi.requests", requests_module)
    return get_calls, post_calls


class TestFuckingFastPattern:
    @pytest.mark.parametrize(
        "url",
        [
            "https://fuckingfast.co/aeyhadq7vdzg",
            "https://www.fuckingfast.co/aeyhadq7vdzg",
            "http://fuckingfast.co/aeyhadq7vdzg/",
            "https://fuckingfast.co/aeyhadq7vdzg#archive.rar",
            "https://fuckingfast.co/f/aeyhadq7vdzg/go",
        ],
    )
    def test_matches_fuckingfast_urls(self, url: str) -> None:
        assert FuckingFastGenerator.pattern.search(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://evilfuckingfast.co/aeyhadq7vdzg",
            "https://fuckingfast.co.evil.example/aeyhadq7vdzg",
            "https://fuckingfast.co/abc",
            "https://buzzheavier.com/euy7e9x8msz6",
            "https://example.com/aeyhadq7vdzg",
        ],
    )
    def test_rejects_lookalikes(self, url: str) -> None:
        assert FuckingFastGenerator.pattern.search(url) is None


@pytest.mark.asyncio
class TestFuckingFastGenerate:
    async def test_extracts_direct_link_and_filename(self, monkeypatch: pytest.MonkeyPatch) -> None:
        get_calls, post_calls = _install_fake_curl_ff(monkeypatch)
        result = await FuckingFastGenerator().generate(FF_URL)

        assert result["direct_url"] == FF_DIRECT
        assert result["filename"] == "archive.rar"
        assert result["headers"] is None
        assert result["source_url"] == FF_URL
        assert result["generator"] == "fuckingfast"
        assert get_calls == [{"url": FF_URL}]
        # Exactly ONE /go POST with the site's HX header and empty body.
        assert post_calls == [
            {
                "url": "https://fuckingfast.co/f/aeyhadq7vdzg/go",
                "headers": {"HX-Request": "true"},
                "data": "",
            }
        ]

    async def test_fragment_filename_used_when_page_has_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_curl_ff(
            monkeypatch,
            landing_html='<button hx-post="/f/aeyhadq7vdzg/go">DOWNLOAD</button>',
        )
        result = await FuckingFastGenerator().generate(f"{FF_URL}#My%20File.rar")
        assert result["filename"] == "My File.rar"
        assert result["direct_url"] == FF_DIRECT

    async def test_landing_blocked_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_curl_ff(monkeypatch, landing_status=403)
        with pytest.raises(DirectLinkError, match="landing page returned HTTP 403"):
            await FuckingFastGenerator().generate(FF_URL)

    async def test_missing_go_path_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_curl_ff(monkeypatch, landing_html="<html>no button here</html>")
        with pytest.raises(DirectLinkError, match="no hx-post '/go' path"):
            await FuckingFastGenerator().generate(FF_URL)

    async def test_missing_hx_redirect_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_curl_ff(monkeypatch, redirect=None)
        with pytest.raises(DirectLinkError, match="no HX-Redirect"):
            await FuckingFastGenerator().generate(FF_URL)

    async def test_foreign_redirect_targets_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_curl_ff(monkeypatch, redirect="https://evil.example/dl/steal")
        with pytest.raises(DirectLinkError, match="unexpected HX-Redirect target"):
            await FuckingFastGenerator().generate(FF_URL)

        _install_fake_curl_ff(monkeypatch, redirect="https://dl.fuckingfast.co/other")
        with pytest.raises(DirectLinkError, match="unexpected HX-Redirect target"):
            await FuckingFastGenerator().generate(FF_URL)

    async def test_resolver_integration(
        self, registry: list[FakeGenerator], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registry.append(FuckingFastGenerator())  # pyright: ignore[reportArgumentType]
        _install_fake_curl_ff(monkeypatch)
        result = await dlg.resolve_direct_link(FF_URL)
        assert result["direct_url"] == FF_DIRECT
        assert result["generator"] == "fuckingfast"

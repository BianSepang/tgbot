"""Magnet/torrent detection tests (``utils.torrent_utils`` pure helpers).

``download_torrent_file`` itself performs network I/O and is exercised only
through its validation contract here; the capped-download path is covered by
the detection rules that gate it.
"""

import pytest

from utils.torrent_utils import is_magnet, is_torrent_url


class TestIsMagnet:
    @pytest.mark.parametrize(
        "uri",
        [
            "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
            "magnet:?dn=name&xt=urn:btih:ABCDEF",
            "magnet:?XT=URN:BTIH:abc",
        ],
    )
    def test_valid_magnets(self, uri: str) -> None:
        assert is_magnet(uri) is True

    @pytest.mark.parametrize(
        "uri",
        [
            "magnet:?dn=name-only",
            "magnet:xt=urn:btih:missing-question-mark",
            "https://example.com/file.torrent",
            "",
            "xt=urn:btih:no-prefix",
        ],
    )
    def test_invalid(self, uri: str) -> None:
        assert is_magnet(uri) is False


class TestIsTorrentUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com/file.torrent",
            "http://example.com/a/b.TORRENT",
            "https://example.com/file.torrent?token=1",
        ],
    )
    def test_torrent_urls(self, url: str) -> None:
        assert is_torrent_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com/video.mp4",
            "https://example.com/file.torrent.exe",
            "ftp://example.com/file.torrent",
            "http://192.168.0.1/file.torrent",  # private IP rejected by validate_url
            "magnet:?xt=urn:btih:abc",
            "",
        ],
    )
    def test_non_torrent_urls(self, url: str) -> None:
        assert is_torrent_url(url) is False

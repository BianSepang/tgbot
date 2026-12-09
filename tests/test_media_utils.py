"""Media-probe degradation tests (``utils.media_utils``).

External binaries are probed at import time and must degrade per-feature
(AGENTS.md invariant 10): without ``ffprobe``/``ffmpeg`` the helpers return
empty/``None`` results instead of raising.
"""

import shutil

import pytest

import utils.media_utils as media_module
from utils.media_utils import extract_video_thumbnail, ffprobe_metadata, process_thumbnail


@pytest.mark.asyncio
class TestDegradesWithoutBinaries:
    async def test_ffprobe_metadata_all_none_without_ffprobe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(media_module.shutil, "which", lambda _name: None)
        result = await ffprobe_metadata("/definitely/missing/file.mp4")
        assert result == {
            "duration": None,
            "width": None,
            "height": None,
            "title": None,
            "performer": None,
        }

    async def test_process_thumbnail_none_for_missing_media(self) -> None:
        assert await process_thumbnail("/definitely/missing/video.mp4") is None

    async def test_extract_video_thumbnail_none_without_ffmpeg(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(media_module.shutil, "which", lambda _name: None)
        assert await extract_video_thumbnail("/definitely/missing/video.mp4") is None


class TestFfmpegAvailableFlag:
    def test_flag_matches_path_resolution(self) -> None:
        expected = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
        assert media_module.FFMPEG_AVAILABLE is expected

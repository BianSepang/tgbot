"""Configuration parsing tests (``core.config`` helpers + import guard).

``core.config`` executes at import and exits the process on missing/invalid
config, so its pure helpers are unit-tested directly and the exit behaviour
is verified in a subprocess with an empty cwd.
"""

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from core.config import (
    _get_positive_float,
    _resolve_config_path,
    _resolve_optional_existing_file,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestGetPositiveFloat:
    def test_none_returns_default(self) -> None:
        assert _get_positive_float(None, default=10.0, setting_name="x") == 10.0

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [(5, 5.0), (2.5, 2.5), (0.1, 0.1)],
    )
    def test_valid_numbers_pass_through(self, raw: object, expected: float) -> None:
        assert _get_positive_float(raw, default=10.0, setting_name="x") == expected

    @pytest.mark.parametrize("raw", [0, 0.0, -1, -0.5])
    def test_zero_and_negative_fall_back_to_default(self, raw: object) -> None:
        assert _get_positive_float(raw, default=10.0, setting_name="x") == 10.0

    @pytest.mark.parametrize("raw", [True, False, "10", "abc", [1], {"a": 1}])
    def test_non_numbers_fall_back_to_default(self, raw: object) -> None:
        # ``bool`` must be rejected even though it is an ``int`` subclass.
        assert _get_positive_float(raw, default=3.0, setting_name="x") == 3.0


class TestResolveConfigPath:
    def test_absolute_path_resolved_as_is(self, tmp_path: Path) -> None:
        target = tmp_path / "sub" / ".." / "f.txt"
        assert _resolve_config_path(str(target)) == target.resolve()

    def test_relative_path_resolved_against_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        assert _resolve_config_path("downloads") == (tmp_path / "downloads").resolve()


class TestResolveOptionalExistingFile:
    def test_none_input_returns_none(self) -> None:
        assert (
            _resolve_optional_existing_file(None, setting_name="x.y", missing_hint="hint")
            is None
        )

    def test_existing_file_returns_resolved_string(self, tmp_path: Path) -> None:
        target = tmp_path / "cookies.txt"
        target.write_text("x", encoding="utf-8")
        result = _resolve_optional_existing_file(
            str(target), setting_name="ytdl.cookies_file", missing_hint="hint"
        )
        assert result == str(target.resolve())

    def test_relative_existing_file_found_via_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "creds.json").write_text("{}", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        result = _resolve_optional_existing_file(
            "creds.json", setting_name="gdrive.credentials_file", missing_hint="hint"
        )
        assert result == str((tmp_path / "creds.json").resolve())

    def test_missing_file_returns_none(self, tmp_path: Path) -> None:
        result = _resolve_optional_existing_file(
            str(tmp_path / "nope.txt"),
            setting_name="ytdl.cookies_file",
            missing_hint="hint",
            warn_if_missing=False,
        )
        assert result is None


class TestImportGuard:
    def test_missing_config_exits_with_code_1(self, tmp_path: Path) -> None:
        # Empty cwd: ``config.toml`` looked up relative to cwd is absent,
        # so importing core.config must exit(1) instead of crashing oddly.
        env = dict(os.environ)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing}" if existing else str(REPO_ROOT)
        proc = subprocess.run(
            [sys.executable, "-c", "import core.config"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 1

    def test_sample_config_is_valid_toml(self) -> None:
        with (REPO_ROOT / "config.sample.toml").open("rb") as fh:
            parsed = tomllib.load(fh)
        assert "bot" in parsed

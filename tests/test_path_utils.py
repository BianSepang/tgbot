"""Path confinement and folder-walk tests.

Covers AGENTS.md invariant 5: every user-supplied path must stay inside the
download directory, and folder walks must skip symlinks.
"""

from pathlib import Path

import pytest

from utils.path_utils import (
    collect_all_subdirs,
    collect_folder_files,
    find_file_by_extensions,
    natural_sort_key,
    require_path_within,
    resolve_path_within,
    resolve_user_path_within,
)


def _symlink_or_skip(target: Path, link: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable on this platform: {exc}")


class TestResolvePathWithin:
    def test_inside_path_resolves(self, tmp_path: Path) -> None:
        root = tmp_path / "downloads"
        result = resolve_path_within(root, root / "a" / "b.txt")
        assert result == (root / "a" / "b.txt").resolve()

    def test_root_itself_is_allowed(self, tmp_path: Path) -> None:
        assert resolve_path_within(tmp_path, tmp_path) == tmp_path.resolve()

    def test_outside_path_rejected(self, tmp_path: Path) -> None:
        root = tmp_path / "downloads"
        assert resolve_path_within(root, tmp_path / "secret.txt") is None

    def test_sibling_prefix_trick_rejected(self, tmp_path: Path) -> None:
        # A sibling whose name merely starts with the root name must not pass
        # a string-prefix check; resolution must be path-aware.
        root = tmp_path / "downloads"
        evil = tmp_path / "downloads_evil"
        assert resolve_path_within(root, evil / "x.txt") is None

    def test_dotdot_traversal_rejected(self, tmp_path: Path) -> None:
        root = tmp_path / "downloads"
        assert resolve_path_within(root, root / ".." / "secret.txt") is None

    def test_relative_dotdot_escape_rejected(self, tmp_path: Path) -> None:
        root = tmp_path / "downloads"
        root.mkdir()
        assert resolve_path_within(root, root / "sub" / ".." / ".." / "secret") is None


class TestRequirePathWithin:
    def test_inside_returns_resolved(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        assert require_path_within(root, root / "f.txt") == (root / "f.txt").resolve()

    def test_outside_raises_oserror_with_label(self, tmp_path: Path) -> None:
        with pytest.raises(OSError, match="download dir"):
            require_path_within(tmp_path, tmp_path.parent / "x", label="download dir")


class TestResolveUserPathWithin:
    def test_absolute_inside_accepted(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        assert resolve_user_path_within(root, str(root / "f.txt")) == (root / "f.txt").resolve()

    def test_absolute_outside_rejected(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        assert resolve_user_path_within(root, str(tmp_path / "outside.txt")) is None

    def test_relative_resolves_against_root(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        result = resolve_user_path_within(root, "sub/f.txt", current_dir=tmp_path)
        assert result == (root / "sub" / "f.txt").resolve()

    def test_relative_traversal_rejected(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        assert resolve_user_path_within(root, "../escape.txt", current_dir=root) is None

    def test_relative_inside_cwd_accepted(self, tmp_path: Path) -> None:
        # Callers may pass paths relative to a cwd that is itself inside root.
        root = tmp_path / "root"
        cwd = root / "work"
        result = resolve_user_path_within(root, "f.txt", current_dir=cwd)
        assert result == (cwd / "f.txt").resolve()


class TestNaturalSortKey:
    def test_numeric_segments_sort_numerically(self) -> None:
        names = ["file10.txt", "file2.txt", "file1.txt"]
        ordered = sorted((Path(n) for n in names), key=natural_sort_key)
        assert [p.name for p in ordered] == ["file1.txt", "file2.txt", "file10.txt"]

    def test_case_insensitive(self) -> None:
        ordered = sorted((Path(n) for n in ["B2", "a10", "A2"]), key=natural_sort_key)
        assert [p.name for p in ordered] == ["A2", "a10", "B2"]


class TestCollectFolderFiles:
    def test_walks_nested_files_with_posix_relative_paths(self, tmp_path: Path) -> None:
        (tmp_path / "sub" / "deep").mkdir(parents=True)
        (tmp_path / "b.txt").write_text("b", encoding="utf-8")
        (tmp_path / "sub" / "a.txt").write_text("a", encoding="utf-8")
        (tmp_path / "sub" / "deep" / "c.txt").write_text("c", encoding="utf-8")

        files = collect_folder_files(tmp_path)
        rel_paths = [rel for _, rel in files]
        assert rel_paths == ["b.txt", "sub/a.txt", "sub/deep/c.txt"]

    def test_natural_ordering_within_directory(self, tmp_path: Path) -> None:
        for name in ("f10.txt", "f2.txt", "f1.txt"):
            (tmp_path / name).write_text("x", encoding="utf-8")
        rel_paths = [rel for _, rel in collect_folder_files(tmp_path)]
        assert rel_paths == ["f1.txt", "f2.txt", "f10.txt"]

    def test_skips_symlinked_files_and_dirs(self, tmp_path: Path) -> None:
        real_file = tmp_path / "real.txt"
        real_file.write_text("real", encoding="utf-8")
        real_dir = tmp_path / "realdir"
        real_dir.mkdir()
        (real_dir / "inside.txt").write_text("inside", encoding="utf-8")
        _symlink_or_skip(real_file, tmp_path / "link.txt")
        _symlink_or_skip(real_dir, tmp_path / "linkdir")

        rel_paths = [rel for _, rel in collect_folder_files(tmp_path)]
        assert rel_paths == ["real.txt", "realdir/inside.txt"]


class TestCollectAllSubdirs:
    def test_lists_nested_subdirs(self, tmp_path: Path) -> None:
        (tmp_path / "a" / "b").mkdir(parents=True)
        (tmp_path / "c").mkdir()
        (tmp_path / "file.txt").write_text("x", encoding="utf-8")
        assert collect_all_subdirs(tmp_path) == ["a", "a/b", "c"]

    def test_skips_symlinked_dirs(self, tmp_path: Path) -> None:
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        _symlink_or_skip(real_dir, tmp_path / "linkdir")
        assert collect_all_subdirs(tmp_path) == ["real"]


@pytest.mark.asyncio
class TestFindFileByExtensions:
    async def test_first_existing_extension_wins(self, tmp_path: Path) -> None:
        base = tmp_path / "media"
        (tmp_path / "media.webm").write_bytes(b"x")
        (tmp_path / "media.mp4").write_bytes(b"x")
        result = await find_file_by_extensions(str(base), [".mp4", ".webm"])
        assert result == str(base) + ".mp4"

    async def test_none_when_no_candidate_exists(self, tmp_path: Path) -> None:
        result = await find_file_by_extensions(str(tmp_path / "nope"), [".mp4"])
        assert result is None

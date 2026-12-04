from __future__ import annotations

from pathlib import Path

import pytest
from app.services.diff_service import DiffError, _safe_read_clone_file, _validate_relative_path


def test_diff_relative_path_rejects_traversal_and_invalid_chars() -> None:
    assert _validate_relative_path("src/app.py") == "src/app.py"
    for bad in ("../etc/passwd", "/etc/passwd", "a/../../b", "src\\app.py", "a\x00b", ""):
        with pytest.raises(DiffError):
            _validate_relative_path(bad)


def test_safe_read_clone_file_blocks_symlinks_and_outside_targets(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")

    safe_file = repo / "app.py"
    safe_file.write_text("print('ok')\n", encoding="utf-8")
    assert _safe_read_clone_file(repo, "app.py") == b"print('ok')\n"

    link = repo / "leak.txt"
    link.symlink_to(outside)
    with pytest.raises(DiffError, match="symlink"):
        _safe_read_clone_file(repo, "leak.txt")

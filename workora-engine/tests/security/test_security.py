"""Security tests for filename sanitisation, path traversal, and work-dir isolation."""

import stat
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.security import (
    create_isolated_work_dir,
    resolve_safe_path,
    sanitize_filename,
    validate_identifier,
)


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        ".",
        "..",
        "../secret.csv",
        "dir/file.csv",
        "dir\\file.csv",
        "file\x00.csv",
        "file\nname.csv",
        ".hidden",
        "trailing.",
        "CON",
        "nul.csv",
        "COM1.xlsx",
        "lpt9.txt",
    ],
)
def test_sanitize_filename_rejects_unsafe_inputs(bad_name: str) -> None:
    with pytest.raises(SecurityError) as exc_info:
        sanitize_filename(bad_name)
    assert exc_info.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED


def test_sanitize_filename_cleans_and_truncates_safely() -> None:
    assert sanitize_filename("Q4 Sales Report (Final).xlsx") == "Q4_Sales_Report_Final_.xlsx"
    long_name = "a" * 200 + ".csv"
    result = sanitize_filename(long_name)
    assert len(result) <= 150
    assert result.endswith(".csv")


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        " ",
        ".",
        "..",
        "../escape.txt",
        "sub/../../escape.txt",
        "/etc/passwd",
        "C:/Windows/System32",
        "a\\b.txt",
        "file\x00.csv",
    ],
)
def test_resolve_safe_path_blocks_traversal_and_absolute_paths(
    tmp_path: Path, bad_path: str
) -> None:
    base = tmp_path / "workspace"
    base.mkdir()
    with pytest.raises(SecurityError) as exc_info:
        resolve_safe_path(base, bad_path)
    assert exc_info.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED


def test_resolve_safe_path_blocks_symlink_escape(tmp_path: Path) -> None:
    base = tmp_path / "workspace"
    outside = tmp_path / "outside"
    base.mkdir()
    outside.mkdir()
    (base / "link").symlink_to(outside)

    with pytest.raises(SecurityError) as exc_info:
        resolve_safe_path(base, "link/secret.txt")
    assert exc_info.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED


def test_create_isolated_work_dir_sets_restricted_mode_and_blocks_symlinks(tmp_path: Path) -> None:
    base = tmp_path / "ws"
    work_dir = create_isolated_work_dir(base, "job_1234", "exec_5678")
    assert work_dir.is_dir()
    assert work_dir.is_relative_to(base.resolve())
    assert stat.S_IMODE(work_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(work_dir.parent.stat().st_mode) == 0o700

    # Reject symlinked base directory
    target = tmp_path / "real"
    target.mkdir()
    link_base = tmp_path / "link_ws"
    link_base.symlink_to(target)
    with pytest.raises(SecurityError):
        create_isolated_work_dir(link_base, "job_1234", "exec_5678")

    # Reject invalid identifier
    with pytest.raises(SecurityError):
        validate_identifier("../bad")

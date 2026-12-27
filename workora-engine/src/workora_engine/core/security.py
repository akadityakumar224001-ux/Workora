"""Security helpers for untrusted filenames, identifiers, and isolated paths."""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Final

from workora_engine.core.exceptions import ErrorCode, SecurityError

_SAFE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_SAFE_FILENAME_CHARS: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._-]+")
_WINDOWS_RESERVED_NAMES: Final[frozenset[str]] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_MAX_FILENAME_LENGTH: Final[int] = 150


def validate_identifier(value: str, *, label: str = "identifier") -> str:
    """Validate that an internal identifier contains only safe path-component characters."""
    if not isinstance(value, str) or not _SAFE_ID_PATTERN.fullmatch(value):
        raise SecurityError(
            f"Invalid {label}: must match {_SAFE_ID_PATTERN.pattern}",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            details={"label": label},
        )
    return value


def sanitize_filename(filename: str) -> str:
    """Validate and normalise an untrusted filename into a single safe basename.

    Rejects path separators, traversal tokens, NUL/control characters, and
    Windows reserved device names. Never use raw customer filenames as storage keys.
    """
    if not isinstance(filename, str) or not filename.strip():
        raise SecurityError(
            "Filename must be a non-empty string.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    if "\x00" in filename or any(ord(ch) < 32 or ord(ch) == 127 for ch in filename):
        raise SecurityError(
            "Filename contains disallowed control characters.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    if "/" in filename or "\\" in filename:
        raise SecurityError(
            "Filename must not contain path separators.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    stripped = filename.strip()
    if stripped in {".", ".."} or stripped.endswith(".") or stripped.startswith("."):
        raise SecurityError(
            "Filename uses disallowed dot placement.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )

    cleaned = _SAFE_FILENAME_CHARS.sub("_", stripped).strip("_")
    if not cleaned or cleaned in {".", ".."}:
        raise SecurityError(
            "Filename contains no usable safe characters.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )

    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        raise SecurityError(
            "Filename uses a reserved operating-system device name.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )

    if len(cleaned) > _MAX_FILENAME_LENGTH:
        suffix = PurePosixPath(cleaned).suffix
        keep_suffix = suffix if len(suffix) <= 16 else ""
        cleaned = f"{cleaned[: _MAX_FILENAME_LENGTH - len(keep_suffix)]}{keep_suffix}"
    return cleaned


def resolve_safe_path(base_dir: Path, relative_path: str | Path) -> Path:
    """Resolve `relative_path` strictly inside `base_dir`, blocking traversal and symlinks."""
    raw = str(relative_path)
    if not raw or not raw.strip():
        raise SecurityError(
            "Relative path must not be empty.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    if "\x00" in raw:
        raise SecurityError(
            "Path contains a NUL byte.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    if "\\" in raw:
        raise SecurityError(
            "Backslashes are not permitted in logical paths.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )

    posix_path = PurePosixPath(raw)
    win_path = PureWindowsPath(raw)
    if posix_path.is_absolute() or win_path.is_absolute() or win_path.drive:
        raise SecurityError(
            "Absolute paths are not permitted.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    if ".." in posix_path.parts or posix_path.parts == (".",):
        raise SecurityError(
            "Path traversal segments are not permitted.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )

    base_resolved = base_dir.resolve()
    candidate = base_resolved.joinpath(*posix_path.parts)
    candidate_resolved = candidate.resolve()
    if candidate_resolved == base_resolved or not candidate_resolved.is_relative_to(base_resolved):
        raise SecurityError(
            "Resolved path escapes the allowed base directory.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    return candidate_resolved


def create_isolated_work_dir(base_dir: Path, job_id: str, execution_id: str) -> Path:
    """Create a least-privilege (0o700) isolated working directory for one execution."""
    safe_job = validate_identifier(job_id, label="job_id")
    safe_exec = validate_identifier(execution_id, label="execution_id")

    base_dir.mkdir(parents=True, exist_ok=True)
    if base_dir.is_symlink():
        raise SecurityError(
            "Workspace base directory must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    base_resolved = base_dir.resolve()

    work_dir = resolve_safe_path(base_resolved, f"{safe_job}/{safe_exec}")
    job_dir = work_dir.parent
    if job_dir.exists() and job_dir.is_symlink():
        raise SecurityError(
            "Job directory must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    if work_dir.exists() and work_dir.is_symlink():
        raise SecurityError(
            "Execution directory must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )

    job_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(job_dir, 0o700)
    os.chmod(work_dir, 0o700)

    final_resolved = work_dir.resolve()
    if not final_resolved.is_relative_to(base_resolved):
        raise SecurityError(
            "Isolated working directory escaped workspace root.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    return final_resolved

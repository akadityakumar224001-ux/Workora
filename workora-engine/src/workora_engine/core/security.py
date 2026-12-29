"""Security helpers for untrusted filenames, identifiers, and isolated paths."""

from __future__ import annotations

import os
import re
import threading
import weakref
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Final, Iterator, Any

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.logging import LogContext, get_logger

_cleanup_logger = get_logger("core.security.cleanup")
_lifecycle_guard = threading.Lock()
_lifecycle_locks: weakref.WeakValueDictionary[tuple[str, str, str], Any] = (
    weakref.WeakValueDictionary()
)
_DEFAULT_LIFECYCLE_LOCK_TIMEOUT = 30.0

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


@contextmanager
def storage_lifecycle_lock(
    root_dir: Path,
    target_path: Path,
    *,
    timeout_seconds: float = _DEFAULT_LIFECYCLE_LOCK_TIMEOUT,
) -> Iterator[None]:
    """Coordinate local writes and cleanup by root, namespace, and job.

    This is a process-local lock only. Its scope is the first two path components under the
    verified root (for example, ``tmp/<job_id>``), so unrelated jobs and tenants do not share
    a lock. A timeout raises ``TimeoutError`` and no filesystem operation is attempted.
    """
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    root = root_dir.resolve()
    try:
        parts = target_path.relative_to(root).parts
    except ValueError as exc:
        raise SecurityError(
            "Storage lifecycle target is outside its root.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        ) from exc
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise SecurityError(
            "Storage lifecycle target is invalid.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    key = (str(root), parts[0], parts[1] if len(parts) > 1 else "")
    with _lifecycle_guard:
        lock = _lifecycle_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _lifecycle_locks[key] = lock
    if not lock.acquire(timeout=timeout_seconds):
        raise TimeoutError("Storage lifecycle lock timed out")
    try:
        yield
    finally:
        lock.release()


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


def _log_safe_cleanup_error(op: str, exc: BaseException) -> None:
    """Log safe diagnostic error type/errno only (zero paths, tenant IDs, or file contents)."""
    extra: dict[str, object] = {"error_type": type(exc).__name__}
    if isinstance(exc, OSError):
        extra["os_errno"] = exc.errno
    _cleanup_logger.warning(
        "Descriptor-relative cleanup encountered an error",
        extra=LogContext(component="security_cleanup", stage=op).to_extra(**extra),
    )


def rmtree_dir_fd_nofollow(
    parent_fd: int,
    name: str,
    *,
    _depth: int = 0,
    max_depth: int = 64,
) -> tuple[int, int]:
    """Recursively remove directory `name` under `parent_fd` using dir_fd + O_NOFOLLOW.

    Never descends through symbolic links (symlink entries themselves are unlinked without
    touching their targets), enforces `max_depth`, tolerates concurrent deletions, and logs
    only safe error types/errno. Returns `(removed_files, error_count)`.
    """
    if _depth > max_depth:
        _log_safe_cleanup_error("cleanup_depth_exceeded", RuntimeError("max depth exceeded"))
        return 0, 1
    if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
        _log_safe_cleanup_error("cleanup_invalid_name", ValueError("invalid directory name"))
        return 0, 1
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    removed = 0
    errors = 0
    try:
        cur_fd = os.open(name, dir_flags, dir_fd=parent_fd)
    except FileNotFoundError:
        return 0, 0
    except OSError as exc:
        _log_safe_cleanup_error("cleanup_open_dir", exc)
        return 0, 1
    try:
        with os.scandir(cur_fd) as it:
            entries = list(it)
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                sub_removed, sub_errors = rmtree_dir_fd_nofollow(
                    cur_fd, entry.name, _depth=_depth + 1, max_depth=max_depth
                )
                removed += sub_removed
                errors += sub_errors
            else:
                try:
                    os.unlink(entry.name, dir_fd=cur_fd)
                    removed += 1
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    errors += 1
                    _log_safe_cleanup_error("cleanup_unlink", exc)
    except OSError as exc:
        errors += 1
        _log_safe_cleanup_error("cleanup_scan_dir", exc)
    finally:
        os.close(cur_fd)
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        errors += 1
        _log_safe_cleanup_error("cleanup_rmdir", exc)
    return removed, errors


def _safe_rmtree_under_root_unlocked(
    root_dir: Path,
    target_dir: Path,
    *,
    max_depth: int = 64,
) -> tuple[int, int]:
    """Remove `target_dir` strictly anchored to `root_dir` via dir_fd + O_NOFOLLOW traversal.

    Validates that `root_dir` is not a symlink, walks every intermediate path segment using
    `O_DIRECTORY | O_NOFOLLOW`, refuses to cross symlinks or leave `root_dir`, and deletes
    `target_dir` using `rmtree_dir_fd_nofollow()`. Returns `(removed_files, error_count)`.
    Never raises for missing targets or concurrent deletion races.
    """
    if root_dir.is_symlink():
        _log_safe_cleanup_error("cleanup_root_symlink", SecurityError("root symlink"))
        return 0, 1
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        root_resolved = root_dir.resolve()
        rel_parts = target_dir.relative_to(root_resolved).parts
    except ValueError:
        try:
            rel_parts = target_dir.relative_to(root_dir).parts
        except ValueError as exc:
            _log_safe_cleanup_error("cleanup_outside_root", exc)
            return 0, 1
    if not rel_parts or any(
        not p or p in {".", ".."} or "/" in p or "\\" in p or "\x00" in p for p in rel_parts
    ):
        _log_safe_cleanup_error("cleanup_invalid_relpath", ValueError("invalid relative path"))
        return 0, 1
    try:
        parent_fd = os.open(root_dir, dir_flags)
    except FileNotFoundError:
        return 0, 0
    except OSError as exc:
        _log_safe_cleanup_error("cleanup_open_root", exc)
        return 0, 1
    try:
        for part in rel_parts[:-1]:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=parent_fd)
            except FileNotFoundError:
                return 0, 0
            except OSError as exc:
                _log_safe_cleanup_error("cleanup_open_intermediate", exc)
                return 0, 1
            os.close(parent_fd)
            parent_fd = next_fd
        return rmtree_dir_fd_nofollow(parent_fd, rel_parts[-1], max_depth=max_depth)
    finally:
        os.close(parent_fd)


def safe_rmtree_under_root(
    root_dir: Path,
    target_dir: Path,
    *,
    max_depth: int = 64,
    lock_timeout_seconds: float = _DEFAULT_LIFECYCLE_LOCK_TIMEOUT,
) -> tuple[int, int]:
    """Delete a directory under a job-scoped local lifecycle lock."""
    try:
        with storage_lifecycle_lock(
            root_dir, target_dir, timeout_seconds=lock_timeout_seconds
        ):
            return _safe_rmtree_under_root_unlocked(
                root_dir, target_dir, max_depth=max_depth
            )
    except TimeoutError as exc:
        _log_safe_cleanup_error("cleanup_lock_timeout", exc)
        return 0, 1
    except SecurityError as exc:
        _log_safe_cleanup_error("cleanup_invalid_boundary", exc)
        return 0, 1


def _safe_unlink_under_root_unlocked(root_dir: Path, target_file: Path) -> tuple[bool, int]:
    """Unlink one file or symlink without following substituted parent directories."""
    if root_dir.is_symlink():
        _log_safe_cleanup_error("unlink_root_symlink", SecurityError("root symlink"))
        return False, 1
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        root_resolved = root_dir.resolve()
        rel_parts = target_file.relative_to(root_resolved).parts
    except ValueError:
        try:
            rel_parts = target_file.relative_to(root_dir).parts
        except ValueError as exc:
            _log_safe_cleanup_error("unlink_outside_root", exc)
            return False, 1
    if not rel_parts or any(
        not part or part in {".", ".."} or "/" in part or "\\" in part or "\x00" in part
        for part in rel_parts
    ):
        _log_safe_cleanup_error("unlink_invalid_relpath", ValueError("invalid relative path"))
        return False, 1
    try:
        parent_fd = os.open(root_dir, dir_flags)
    except FileNotFoundError:
        return False, 0
    except OSError as exc:
        _log_safe_cleanup_error("unlink_open_root", exc)
        return False, 1
    try:
        for part in rel_parts[:-1]:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=parent_fd)
            except FileNotFoundError:
                return False, 0
            except OSError as exc:
                _log_safe_cleanup_error("unlink_open_intermediate", exc)
                return False, 1
            os.close(parent_fd)
            parent_fd = next_fd
        try:
            os.unlink(rel_parts[-1], dir_fd=parent_fd)
            return True, 0
        except FileNotFoundError:
            return False, 0
        except OSError as exc:
            _log_safe_cleanup_error("unlink_file", exc)
            return False, 1
    finally:
        os.close(parent_fd)


def safe_unlink_under_root(
    root_dir: Path,
    target_file: Path,
    *,
    lock_timeout_seconds: float = _DEFAULT_LIFECYCLE_LOCK_TIMEOUT,
) -> tuple[bool, int]:
    """Unlink one entry under a job-scoped local lifecycle lock."""
    try:
        with storage_lifecycle_lock(
            root_dir, target_file, timeout_seconds=lock_timeout_seconds
        ):
            return _safe_unlink_under_root_unlocked(root_dir, target_file)
    except TimeoutError as exc:
        _log_safe_cleanup_error("unlink_lock_timeout", exc)
        return False, 1
    except SecurityError as exc:
        _log_safe_cleanup_error("unlink_invalid_boundary", exc)
        return False, 1

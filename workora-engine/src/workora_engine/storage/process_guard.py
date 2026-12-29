"""Local operating-system lease enforcing one process per private storage root."""

from __future__ import annotations

import atexit
import errno
import os
import threading
from pathlib import Path
from typing import Final

from workora_engine.core.exceptions import ErrorCode, InfrastructureError, SecurityError

_LOCK_NAME: Final[str] = ".workora-process.lock"
_guard = threading.Lock()
_fds: dict[str, int] = {}


def _lock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"0")
            os.fsync(fd)
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            getattr(msvcrt, "locking")(fd, getattr(msvcrt, "LK_NBLCK"), 1)
        except OSError as exc:
            raise BlockingIOError from exc
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        getattr(msvcrt, "locking")(fd, getattr(msvcrt, "LK_UNLCK"), 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def acquire_storage_root(root_dir: Path) -> Path:
    """Acquire an advisory process lease for the canonical root, or fail closed.

    The lease remains held until normal interpreter shutdown or OS process termination.
    Repeated backend construction in this process reuses the same descriptor.
    """
    if root_dir.is_symlink():
        raise SecurityError(
            "Storage root must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Storage root is unavailable.",
        )
    root = root_dir.resolve(strict=True)
    if not root.is_dir():
        raise SecurityError(
            "Storage root must be a directory.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Storage root is unavailable.",
        )
    key = os.path.normcase(str(root))
    with _guard:
        if key in _fds:
            return root
        lock_path = root / _LOCK_NAME
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd: int | None = None
        try:
            if os.name == "nt":
                fd = os.open(lock_path, flags, 0o600)
                os.fchmod(fd, 0o600)
            else:
                root_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(
                    os, "O_NOFOLLOW", 0
                )
                # Lock the root directory inode itself. A same-UID process can unlink a
                # lock-file name, but it cannot substitute the inode held by this fd.
                fd = os.open(root, root_flags)
            _lock_fd(fd)
        except (OSError, BlockingIOError) as exc:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if isinstance(exc, BlockingIOError) or exc.errno in {
                errno.EACCES,
                errno.EAGAIN,
            }:
                raise InfrastructureError(
                    "Storage root is owned by another application process.",
                    code=ErrorCode.STORAGE_UNAVAILABLE,
                    customer_message="This storage workspace is already in use.",
                ) from exc
            raise InfrastructureError(
                f"Cannot establish storage process ownership ({type(exc).__name__}).",
                code=ErrorCode.STORAGE_UNAVAILABLE,
                customer_message="Storage root is unavailable.",
            ) from exc
        if fd is None:
            raise InfrastructureError(
                "Storage process ownership could not be established.",
                code=ErrorCode.STORAGE_UNAVAILABLE,
                customer_message="Storage root is unavailable.",
            )
        _fds[key] = fd
    return root


def _release_all() -> None:
    with _guard:
        fds = tuple(_fds.values())
        _fds.clear()
    for fd in fds:
        try:
            _unlock_fd(fd)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def _clear_inherited_locks_after_fork() -> None:
    """Forget parent-process ownership after fork; child must acquire its own lock."""
    inherited = tuple(_fds.values())
    _fds.clear()
    for fd in inherited:
        try:
            os.close(fd)
        except OSError:
            pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_clear_inherited_locks_after_fork)

atexit.register(_release_all)

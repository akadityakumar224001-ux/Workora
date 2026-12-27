"""Streaming SHA-256 hashing utilities for untrusted input files."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Final

from workora_engine.core.exceptions import ErrorCode, InputError

_DEFAULT_CHUNK_SIZE: Final[int] = 65_536


def compute_sha256_bytes(data: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def compute_sha256_file(
    path: Path,
    *,
    chunk_size: int = _DEFAULT_CHUNK_SIZE,
    max_bytes: int | None = None,
) -> tuple[str, int]:
    """Stream-hash a file using SHA-256 and return `(sha256_hex, size_bytes)`."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive.")
    digest = hashlib.sha256()
    total_bytes = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            total_bytes += len(chunk)
            if max_bytes is not None and total_bytes > max_bytes:
                raise InputError(
                    f"File exceeded maximum size of {max_bytes} bytes while hashing.",
                    code=ErrorCode.FILE_TOO_LARGE,
                    customer_message="The file exceeds the maximum permitted file size.",
                    details={"max_bytes": max_bytes},
                )
            digest.update(chunk)
    return digest.hexdigest(), total_bytes

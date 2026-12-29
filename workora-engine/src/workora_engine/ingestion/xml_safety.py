"""Hardened archive and bounded XML streaming helpers for OOXML inspection.

Mitigates zip-bomb decompression attacks, path traversal inside ZIP members,
symlink entries, nested archives, encrypted ZIP members, and XML DTD / entity
expansion payloads (`<!DOCTYPE`, `<!ENTITY`). Uses pinned `defusedxml` exclusively
with `forbid_dtd=True`, `forbid_entities=True`, and `forbid_external=True`; fails
closed if `defusedxml` is unavailable (no stdlib fallback).
"""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import PurePosixPath
from typing import IO, Any, Final, Literal

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, InputError, SecurityError

_FORBIDDEN_XML_DECL_PATTERN: Final[re.Pattern[bytes]] = re.compile(
    rb"<!\s*(?:doctype|entity|element|attlist)\b",
    re.IGNORECASE,
)
_NESTED_ARCHIVE_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".zip", ".xlsx", ".xlsm", ".xltx", ".xltm", ".docx", ".pptx", ".jar", ".tar", ".gz", ".7z"}
)
_ZIP_ENCRYPTED_FLAG: Final[int] = 0x1
_SYMLINK_FILE_TYPE: Final[int] = 0o120000
_FILE_TYPE_MASK: Final[int] = 0o170000
_MIN_RATIO_CHECK_BYTES: Final[int] = 2048
_SCAN_OVERLAP_BYTES: Final[int] = 64


class ArchiveBudget:
    """Tracks actual uncompressed bytes read across an entire ZIP archive."""

    def __init__(self, *, max_total_bytes: int, max_compression_ratio: float) -> None:
        self._max_total_bytes = max_total_bytes
        self._max_compression_ratio = max_compression_ratio
        self._total_read = 0

    @property
    def total_read(self) -> int:
        return self._total_read

    def consume(
        self,
        *,
        entry_name: str,
        entry_read: int,
        compressed_size: int,
        delta: int,
    ) -> None:
        self._total_read += delta
        if self._total_read > self._max_total_bytes:
            raise SecurityError(
                f"Archive exceeded actual decompressed size budget of "
                f"{self._max_total_bytes} bytes.",
                code=ErrorCode.ARCHIVE_BOMB_DETECTED,
                customer_message="The workbook exceeds safe expansion limits and was rejected.",
                details={"entry": entry_name, "max_bytes": self._max_total_bytes},
            )
        if entry_read >= _MIN_RATIO_CHECK_BYTES:
            if compressed_size <= 0:
                raise SecurityError(
                    f"Archive member '{entry_name}' expanded unexpectedly "
                    "from zero compressed size.",
                    code=ErrorCode.ARCHIVE_BOMB_DETECTED,
                    customer_message="The workbook failed archive safety checks and was rejected.",
                    details={"entry": entry_name},
                )
            ratio = entry_read / compressed_size
            if ratio > self._max_compression_ratio:
                raise SecurityError(
                    f"Archive member '{entry_name}' exceeded compression ratio limit "
                    f"({ratio:.1f} > {self._max_compression_ratio:.1f}).",
                    code=ErrorCode.ARCHIVE_BOMB_DETECTED,
                    customer_message="The workbook failed archive safety checks and was rejected.",
                    details={"entry": entry_name, "ratio": round(ratio, 2)},
                )


def _check_xml_safety_window(buffer: bytes, entry_name: str) -> None:
    if _FORBIDDEN_XML_DECL_PATTERN.search(buffer):
        raise SecurityError(
            f"Forbidden XML declaration (DOCTYPE/ENTITY/DTD) detected in '{entry_name}'.",
            code=ErrorCode.MALICIOUS_FILE_DETECTED,
            customer_message="The workbook contains disallowed XML declarations and was rejected.",
            details={"entry": entry_name},
        )
    # Catch null-interleaved UTF-16 DTD/ENTITY obfuscation attempts.
    if b"\x00" in buffer:
        compact = buffer.replace(b"\x00", b"")
        if _FORBIDDEN_XML_DECL_PATTERN.search(compact):
            raise SecurityError(
                f"Obfuscated XML declaration detected in '{entry_name}'.",
                code=ErrorCode.MALICIOUS_FILE_DETECTED,
                customer_message=(
                    "The workbook contains disallowed XML declarations and was rejected."
                ),
                details={"entry": entry_name},
            )


class BoundedXmlStream(io.RawIOBase):
    """Streaming wrapper enforcing byte limits, compression ratio, and DTD/ENTITY rejection."""

    def __init__(
        self,
        raw_stream: IO[bytes],
        info: zipfile.ZipInfo,
        budget: ArchiveBudget,
        *,
        max_entry_bytes: int | None = None,
    ) -> None:
        super().__init__()
        self._raw = raw_stream
        self._info = info
        self._budget = budget
        self._max_entry_bytes = max_entry_bytes
        self._entry_read = 0
        self._tail = b""

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        to_read = 65_536 if size is None or size < 0 else min(size, 65_536)
        chunk = self._raw.read(to_read)
        if not chunk:
            return b""
        self._entry_read += len(chunk)
        if self._max_entry_bytes is not None and self._entry_read > self._max_entry_bytes:
            raise SecurityError(
                f"Archive member '{self._info.filename}' exceeded entry byte limit.",
                code=ErrorCode.ARCHIVE_BOMB_DETECTED,
                customer_message="The workbook exceeded safe size limits and was rejected.",
                details={"entry": self._info.filename, "max_bytes": self._max_entry_bytes},
            )
        self._budget.consume(
            entry_name=self._info.filename,
            entry_read=self._entry_read,
            compressed_size=self._info.compress_size,
            delta=len(chunk),
        )
        window = self._tail + chunk
        _check_xml_safety_window(window, self._info.filename)
        self._tail = window[-_SCAN_OVERLAP_BYTES:]
        return chunk


def read_bounded_xml_bytes(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    budget: ArchiveBudget,
    *,
    max_entry_bytes: int,
) -> bytes:
    """Read an entire bounded XML member into memory after safety checks."""
    chunks: list[bytes] = []
    with zf.open(info, "r") as raw:
        bounded = BoundedXmlStream(raw, info, budget, max_entry_bytes=max_entry_bytes)
        while True:
            part = bounded.read(65_536)
            if not part:
                break
            chunks.append(part)
    return b"".join(chunks)


def validate_zip_central_directory(
    zf: zipfile.ZipFile, limits: LimitsConfig
) -> dict[str, zipfile.ZipInfo]:
    """Validate all ZIP central directory entries before decompressing any member."""
    infos = zf.infolist()
    if len(infos) == 0:
        raise InputError(
            "Workbook archive contains no entries.",
            code=ErrorCode.CORRUPTED_FILE,
            customer_message="The workbook appears empty or corrupted.",
        )
    if len(infos) > limits.max_archive_entries:
        raise SecurityError(
            f"Archive contains {len(infos)} entries, exceeding limit {limits.max_archive_entries}.",
            code=ErrorCode.ARCHIVE_BOMB_DETECTED,
            customer_message="The workbook contains too many internal entries and was rejected.",
            details={"entry_count": len(infos), "limit": limits.max_archive_entries},
        )

    declared_total = 0
    entries: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        name = info.filename
        if not name or "\x00" in name or "\\" in name:
            raise SecurityError(
                "Archive member name contains invalid path characters.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="The workbook contains invalid internal paths and was rejected.",
            )
        posix = PurePosixPath(name)
        if posix.is_absolute() or ".." in posix.parts:
            raise SecurityError(
                f"Archive member '{name}' attempts path traversal.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="The workbook contains unsafe internal paths and was rejected.",
            )
        if name in entries:
            raise SecurityError(
                f"Archive contains duplicate member name '{name}'.",
                code=ErrorCode.MALICIOUS_FILE_DETECTED,
                customer_message=(
                    "The workbook structure is ambiguous or tampered and was rejected."
                ),
            )
        if info.flag_bits & _ZIP_ENCRYPTED_FLAG:
            raise InputError(
                f"Archive member '{name}' is encrypted.",
                code=ErrorCode.PASSWORD_PROTECTED_FILE,
                customer_message="Password-protected or encrypted workbooks cannot be processed.",
            )
        file_type = (info.external_attr >> 16) & _FILE_TYPE_MASK
        if file_type == _SYMLINK_FILE_TYPE:
            raise SecurityError(
                f"Archive member '{name}' is a symbolic link.",
                code=ErrorCode.MALICIOUS_FILE_DETECTED,
                customer_message="The workbook contains disallowed link entries and was rejected.",
            )
        if info.file_size < 0 or info.compress_size < 0:
            raise InputError(
                f"Archive member '{name}' has invalid negative size headers.",
                code=ErrorCode.CORRUPTED_FILE,
                customer_message="The workbook archive header is corrupted.",
            )
        if not info.is_dir():
            suffix = posix.suffix.lower()
            if suffix in _NESTED_ARCHIVE_EXTENSIONS:
                raise SecurityError(
                    f"Nested archive entry '{name}' is not allowed inside a workbook.",
                    code=ErrorCode.ARCHIVE_BOMB_DETECTED,
                    customer_message="Nested archives inside workbooks are not permitted.",
                    details={"entry": name},
                )
            declared_total += info.file_size
            if declared_total > limits.max_archive_decompressed_bytes:
                raise SecurityError(
                    f"Declared decompressed size {declared_total} exceeds limit "
                    f"{limits.max_archive_decompressed_bytes}.",
                    code=ErrorCode.ARCHIVE_BOMB_DETECTED,
                    customer_message="The workbook exceeds safe expansion limits and was rejected.",
                    details={
                        "declared_bytes": declared_total,
                        "limit": limits.max_archive_decompressed_bytes,
                    },
                )
            if info.file_size >= _MIN_RATIO_CHECK_BYTES:
                if info.compress_size == 0:
                    raise SecurityError(
                        f"Archive member '{name}' reports non-empty size with zero "
                        "compressed size.",
                        code=ErrorCode.ARCHIVE_BOMB_DETECTED,
                        customer_message="The workbook failed archive safety checks.",
                    )
                ratio = info.file_size / info.compress_size
                if ratio > limits.max_archive_compression_ratio:
                    raise SecurityError(
                        f"Archive member '{name}' declared compression ratio ({ratio:.1f}) "
                        f"exceeds limit ({limits.max_archive_compression_ratio:.1f}).",
                        code=ErrorCode.ARCHIVE_BOMB_DETECTED,
                        customer_message="The workbook failed archive safety checks.",
                        details={"entry": name, "ratio": round(ratio, 2)},
                    )
        entries[name] = info
    return entries


def is_defusedxml_active() -> bool:
    """Return True when defusedxml is installed and backing safe XML parsing."""
    try:
        import defusedxml.ElementTree as _defused_et  # type: ignore[import-untyped]

        return _defused_et is not None
    except ImportError:
        return False


def _require_defused_et() -> Any:
    try:
        import defusedxml.ElementTree as _defused_et
    except ImportError as exc:
        raise SecurityError(
            "Required security dependency 'defusedxml' is unavailable; refusing unsafe XML parse.",
            code=ErrorCode.UNSAFE_CONFIGURATION,
            customer_message="Safe XML parsing is unavailable on this server.",
        ) from exc
    return _defused_et


def safe_xml_fromstring(data: bytes) -> Any:
    """Parse bounded XML bytes using `defusedxml` after raw-byte DTD/ENTITY rejection."""
    _check_xml_safety_window(data, "<xml_bytes>")
    defused_et = _require_defused_et()
    return defused_et.fromstring(
        data,
        forbid_dtd=True,
        forbid_entities=True,
        forbid_external=True,
    )


def safe_xml_iterparse(stream: Any, events: tuple[Literal["start", "end"], ...] = ("end",)) -> Any:
    """Stream-parse a `BoundedXmlStream` exclusively via `defusedxml.ElementTree`."""
    defused_et = _require_defused_et()
    return defused_et.iterparse(
        stream,
        events=events,
        forbid_dtd=True,
        forbid_entities=True,
        forbid_external=True,
    )

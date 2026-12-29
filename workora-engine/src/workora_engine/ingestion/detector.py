"""Content-based file type identification (never trusts extensions alone)."""

from __future__ import annotations

import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, InputError, SecurityError
from workora_engine.ingestion.xml_safety import (
    ArchiveBudget,
    read_bounded_xml_bytes,
    safe_xml_fromstring,
    validate_zip_central_directory,
)

_OLE2_MAGIC: Final[bytes] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGICS: Final[tuple[bytes, ...]] = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_BINARY_SIGNATURES: Final[tuple[tuple[bytes, str], ...]] = (
    (b"%PDF-", "pdf"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"II*\x00", "tiff"),
    (b"MM\x00*", "tiff"),
    (b"II+\x00", "bigtiff"),
    (b"MM\x00+", "bigtiff"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"\x7fELF", "elf_executable"),
    (b"#!", "shell_script"),
    (b"SQLite format 3\x00", "sqlite"),
    (b"\x1f\x8b", "gzip"),
    (b"BZh", "bzip2"),
    (b"7z\xbc\xaf\x27\x1c", "7z"),
    (b"Rar!\x1a\x07", "rar"),
)
_EXECUTABLE_LABELS: Final[frozenset[str]] = frozenset(
    {"elf_executable", "shell_script", "pe_executable", "mach_o_executable"}
)
_DOCUMENT_EXTENSION_MAP: Final[dict[str, str]] = {
    ".pdf": "pdf",
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".png": "png",
    ".tif": "tiff",
    ".tiff": "tiff",
}
_DEFAULT_DOCUMENT_FORMATS: Final[frozenset[str]] = frozenset({"pdf", "jpeg", "png", "tiff"})
_MACH_O_MAGICS: Final[frozenset[bytes]] = frozenset(
    {
        b"\xfe\xed\xfa\xce",
        b"\xfe\xed\xfa\xcf",
        b"\xce\xfa\xed\xfe",
        b"\xcf\xfa\xed\xfe",
    }
)
_SPREADSHEET_XLSX_CT: Final[str] = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
)
_SPREADSHEET_XLSM_CT: Final[str] = (
    "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
)
_MAX_CONTENT_TYPES_BYTES: Final[int] = 1_048_576
_SUPPORTED_EXTENSIONS: Final[frozenset[str]] = frozenset({".csv", ".xlsx", ".xlsm"})
_TEXT_BOMS: Final[tuple[tuple[bytes, str], ...]] = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\xfe\xff", "utf-16-be"),
    (b"\xff\xfe", "utf-16-le"),
)


@dataclass(frozen=True, slots=True)
class DetectionResult:
    """Result of inspecting a file's magic bytes and internal structure."""

    detected_format: str
    declared_extension: str
    has_macros: bool = False
    bom_encoding: str | None = None
    extension_mismatch: bool = False
    diagnostic: str = ""


def _read_header(path: Path, length: int = 8192) -> bytes:
    with path.open("rb") as handle:
        return handle.read(length)


def _detect_ooxml_from_zip(path: Path, limits: LimitsConfig) -> tuple[str, bool, str]:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            entries = validate_zip_central_directory(zf, limits)
            if "[Content_Types].xml" not in entries:
                return "zip", False, "ZIP archive lacks OOXML [Content_Types].xml"

            has_vba = any(name.lower() == "xl/vbaproject.bin" for name in entries)
            budget = ArchiveBudget(
                max_total_bytes=limits.max_archive_decompressed_bytes,
                max_compression_ratio=limits.max_archive_compression_ratio,
            )
            ct_bytes = read_bounded_xml_bytes(
                zf,
                entries["[Content_Types].xml"],
                budget,
                max_entry_bytes=_MAX_CONTENT_TYPES_BYTES,
            )
            try:
                root = safe_xml_fromstring(ct_bytes)
            except Exception as exc:
                if type(exc).__name__ in {
                    "ParseError",
                    "DefusedXmlException",
                    "DTDForbidden",
                    "EntitiesForbidden",
                    "ExternalReferenceForbidden",
                }:
                    raise InputError(
                        "Malformed or unsafe [Content_Types].xml in archive: "
                        f"{type(exc).__name__}",
                        code=ErrorCode.CORRUPTED_FILE,
                        customer_message="The workbook structure is corrupted and cannot be read.",
                    ) from exc
                raise

            content_types: set[str] = set()
            for elem in root.iter():
                ct = elem.attrib.get("ContentType")
                if ct:
                    content_types.add(ct)

            if _SPREADSHEET_XLSM_CT in content_types or has_vba:
                if _SPREADSHEET_XLSX_CT in content_types or _SPREADSHEET_XLSM_CT in content_types:
                    return "xlsm", has_vba or (_SPREADSHEET_XLSM_CT in content_types), (
                        "Detected macro-enabled OOXML spreadsheet (macros will NOT be executed)."
                    )
                return "xlsm", True, "Archive contains xl/vbaProject.bin."

            if _SPREADSHEET_XLSX_CT in content_types:
                if "xl/workbook.xml" not in entries:
                    raise InputError(
                        "XLSX archive missing xl/workbook.xml.",
                        code=ErrorCode.CORRUPTED_FILE,
                        customer_message=(
                            "The Excel workbook is missing required internal metadata."
                        ),
                    )
                return "xlsx", False, "Detected OOXML XLSX spreadsheet."

            return "ooxml_other", False, "Archive is an unsupported OOXML document type."
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, OSError) as exc:
        raise InputError(
            f"Invalid or corrupted ZIP/OOXML container: {type(exc).__name__}",
            code=ErrorCode.CORRUPTED_FILE,
            customer_message="The workbook file is corrupted or unreadable.",
        ) from exc


def _is_encrypted_ole2(path: Path) -> bool:
    """Heuristically detect OLE2-wrapped encrypted OOXML workbooks (UTF-16LE markers)."""
    encrypted_markers = (
        "EncryptionInfo".encode("utf-16-le"),
        "EncryptedPackage".encode("utf-16-le"),
    )
    read_cap = 262_144
    with path.open("rb") as handle:
        sample = handle.read(read_cap)
    return any(marker in sample for marker in encrypted_markers)


def detect_file_format(
    path: Path,
    *,
    declared_filename: str,
    limits: LimitsConfig,
) -> DetectionResult:
    """Identify file format via content inspection and flag extension mismatches."""
    declared_ext = Path(declared_filename).suffix.lower()
    head = _read_header(path, 8192)
    if not head:
        raise InputError(
            "File contains zero readable bytes.",
            code=ErrorCode.EMPTY_FILE,
            customer_message="The submitted file is empty.",
        )

    # 1. OLE2 container (encrypted OOXML workbook or legacy binary .xls).
    if head.startswith(_OLE2_MAGIC):
        if _is_encrypted_ole2(path):
            raise InputError(
                "OLE2 container contains EncryptionInfo/EncryptedPackage markers.",
                code=ErrorCode.PASSWORD_PROTECTED_FILE,
                customer_message="Password-protected Excel workbooks cannot be processed.",
            )
        if declared_ext in {".xlsx", ".xlsm", ".csv"}:
            raise SecurityError(
                f"File declared as '{declared_ext}' has an OLE2 binary signature.",
                code=ErrorCode.INVALID_FILE_SIGNATURE,
                customer_message="The file contents do not match its file extension.",
                details={"declared_extension": declared_ext, "detected": "ole2_legacy"},
            )
        raise InputError(
            "Legacy binary OLE2 (.xls) format is not supported in this engine build.",
            code=ErrorCode.UNSUPPORTED_FORMAT,
            customer_message=(
                "Legacy binary Excel (.xls) files are not currently supported. "
                "Please convert to .xlsx or .csv."
            ),
        )

    # 2. Known non-spreadsheet binary/executable/script signatures.
    if head.startswith(b"MZ") and b"\x00" in head[:256]:
        if declared_ext in _SUPPORTED_EXTENSIONS:
            raise SecurityError(
                f"File declared as '{declared_ext}' matched PE/DOS executable signature.",
                code=ErrorCode.INVALID_FILE_SIGNATURE,
                customer_message="The file contents do not match its file extension.",
                details={"declared_extension": declared_ext, "detected": "pe_executable"},
            )
        raise InputError(
            "Unsupported executable format detected from content signature.",
            code=ErrorCode.UNSUPPORTED_FORMAT,
            customer_message="Executable files are not supported for ingestion.",
        )

    for magic, label in _BINARY_SIGNATURES:
        if head.startswith(magic):
            if declared_ext in _SUPPORTED_EXTENSIONS:
                raise SecurityError(
                    f"File declared as '{declared_ext}' matched binary signature '{label}'.",
                    code=ErrorCode.INVALID_FILE_SIGNATURE,
                    customer_message="The file contents do not match its file extension.",
                    details={"declared_extension": declared_ext, "detected": label},
                )
            raise InputError(
                f"Unsupported file format detected from content signature: {label}.",
                code=ErrorCode.UNSUPPORTED_FORMAT,
                customer_message="This file format is not supported for ingestion.",
                details={"detected": label},
            )

    if len(head) >= 4 and head[:4] in _MACH_O_MAGICS:
        raise SecurityError(
            "Executable Mach-O signature detected.",
            code=ErrorCode.INVALID_FILE_SIGNATURE,
            customer_message="Executable files are not permitted.",
        )

    # 3. ZIP / OOXML container.
    if head.startswith(_ZIP_MAGICS):
        detected_format, has_macros, diag = _detect_ooxml_from_zip(path, limits)
        if detected_format not in {"xlsx", "xlsm"}:
            if declared_ext in _SUPPORTED_EXTENSIONS:
                raise SecurityError(
                    f"File declared as '{declared_ext}' is '{detected_format}', not a workbook.",
                    code=ErrorCode.INVALID_FILE_SIGNATURE,
                    customer_message="The file contents do not match its file extension.",
                    details={"declared_extension": declared_ext, "detected": detected_format},
                )
            raise InputError(
                f"Unsupported archive format: {detected_format}.",
                code=ErrorCode.UNSUPPORTED_FORMAT,
                customer_message="Archive files are not supported in this ingestion stage.",
                details={"detected": detected_format},
            )

        mismatch = (
            (declared_ext == ".csv")
            or (declared_ext == ".xlsx" and detected_format == "xlsm")
            or (declared_ext == ".xlsm" and detected_format == "xlsx")
        )
        return DetectionResult(
            detected_format=detected_format,
            declared_extension=declared_ext,
            has_macros=has_macros,
            extension_mismatch=mismatch,
            diagnostic=diag,
        )

    # 4. Text / CSV content check (detect BOM or reject binary NUL bytes).
    bom_encoding: str | None = None
    for bom_bytes, enc_name in _TEXT_BOMS:
        if head.startswith(bom_bytes):
            bom_encoding = enc_name
            break

    if bom_encoding is None and b"\x00" in head:
        if declared_ext in _SUPPORTED_EXTENSIONS:
            raise SecurityError(
                f"File declared as '{declared_ext}' contains raw NUL bytes (binary content).",
                code=ErrorCode.INVALID_FILE_SIGNATURE,
                customer_message="The file appears to contain binary data rather than valid text.",
                details={"declared_extension": declared_ext},
            )
        raise InputError(
            "Binary file with unknown signature rejected.",
            code=ErrorCode.UNSUPPORTED_FORMAT,
            customer_message="This file format is not supported.",
        )

    # Check extension mismatch when Excel extension contains plain text.
    mismatch = declared_ext in {".xlsx", ".xlsm"}
    return DetectionResult(
        detected_format="csv",
        declared_extension=declared_ext,
        bom_encoding=bom_encoding,
        extension_mismatch=mismatch,
        diagnostic=(
            f"Detected text/CSV stream (bom={bom_encoding})."
            if not mismatch
            else f"Declared '{declared_ext}' but content appears to be plain text/CSV."
        ),
    )


def detect_document_format(
    path: Path,
    *,
    declared_filename: str,
    allowed_formats: frozenset[str] | None = None,
    reject_extension_mismatch: bool = True,
) -> DetectionResult:
    """Identify business document formats (PDF, JPEG, PNG, TIFF) strictly by content.

    Never trusts filename extensions alone. Rejects executables, scripts, archives,
    Office documents, legacy containers, and polyglot header offsets.
    """
    active_allowed = allowed_formats if allowed_formats is not None else _DEFAULT_DOCUMENT_FORMATS
    declared_ext = Path(declared_filename).suffix.lower() if declared_filename else ""
    head = _read_header(path, 8192)
    if not head:
        raise InputError(
            "Document contains zero readable bytes.",
            code=ErrorCode.EMPTY_FILE,
            customer_message="The submitted document is empty.",
        )

    is_doc_ext = declared_ext in _DOCUMENT_EXTENSION_MAP

    if head.startswith(_OLE2_MAGIC):
        if is_doc_ext:
            raise SecurityError(
                f"Document declared as '{declared_ext}' has an OLE2 container signature.",
                code=ErrorCode.INVALID_FILE_SIGNATURE,
                customer_message="The document contents do not match its file extension.",
                details={"declared_extension": declared_ext, "detected": "ole2_container"},
            )
        raise InputError(
            "Unsupported OLE2/Office container format.",
            code=ErrorCode.UNSUPPORTED_FORMAT,
            customer_message="Office documents are not accepted by document extraction ingestion.",
        )

    if head.startswith(b"MZ") and b"\x00" in head[:256]:
        if is_doc_ext:
            raise SecurityError(
                f"Document declared as '{declared_ext}' matched PE/DOS executable signature.",
                code=ErrorCode.INVALID_FILE_SIGNATURE,
                customer_message="The document contents do not match its file extension.",
                details={
                    "declared_extension": declared_ext,
                    "detected": "pe_executable",
                    "executable": True,
                },
            )
        raise InputError(
            "Executable format rejected from document ingestion.",
            code=ErrorCode.UNSUPPORTED_FORMAT,
            customer_message="Executable files are not permitted.",
        )

    if len(head) >= 4 and head[:4] in _MACH_O_MAGICS:
        raise SecurityError(
            "Executable Mach-O signature detected.",
            code=ErrorCode.INVALID_FILE_SIGNATURE,
            customer_message="Executable files are not permitted.",
            details={"detected": "mach_o_executable", "executable": True},
        )

    if head.startswith(_ZIP_MAGICS):
        if is_doc_ext:
            raise SecurityError(
                f"Document declared as '{declared_ext}' has a ZIP/OOXML archive signature.",
                code=ErrorCode.INVALID_FILE_SIGNATURE,
                customer_message="The document contents do not match its file extension.",
                details={"declared_extension": declared_ext, "detected": "zip_or_ooxml"},
            )
        raise InputError(
            "Archive or OOXML container is not supported for document ingestion.",
            code=ErrorCode.UNSUPPORTED_FORMAT,
            customer_message="Archive and Office files are not accepted here.",
        )

    for magic, label in _BINARY_SIGNATURES:
        if not head.startswith(magic):
            continue
        if label in _DEFAULT_DOCUMENT_FORMATS:
            if label not in active_allowed:
                raise InputError(
                    f"Detected format '{label}' is disabled by ingestion policy.",
                    code=ErrorCode.UNSUPPORTED_FORMAT,
                    customer_message="This document format is not currently accepted.",
                    details={"detected": label},
                )
            expected_format = _DOCUMENT_EXTENSION_MAP.get(declared_ext)
            mismatch = bool(declared_ext) and expected_format != label
            if mismatch and reject_extension_mismatch:
                raise SecurityError(
                    f"File declared as '{declared_ext}' actually matched '{label}' signature.",
                    code=ErrorCode.INVALID_FILE_SIGNATURE,
                    customer_message="The document contents do not match its file extension.",
                    details={"declared_extension": declared_ext, "detected": label},
                )
            if not declared_ext:
                diag = f"Detected '{label}' from signature (no extension declared)."
            elif mismatch:
                diag = f"Extension mismatch: declared '{declared_ext}', detected '{label}'."
            else:
                diag = f"Detected '{label}' matching declared extension '{declared_ext}'."
            return DetectionResult(
                detected_format=label,
                declared_extension=declared_ext,
                extension_mismatch=mismatch,
                diagnostic=diag,
            )

        if is_doc_ext:
            raise SecurityError(
                f"Document declared as '{declared_ext}' matched '{label}' signature.",
                code=ErrorCode.INVALID_FILE_SIGNATURE,
                customer_message="The document contents do not match its file extension.",
                details={
                    "declared_extension": declared_ext,
                    "detected": label,
                    "executable": label in _EXECUTABLE_LABELS,
                },
            )
        raise InputError(
            f"Unsupported binary format detected: {label}.",
            code=ErrorCode.UNSUPPORTED_FORMAT,
            customer_message="This file format is not supported for document ingestion.",
            details={"detected": label},
        )

    if b"%PDF-" in head[1:1024]:
        raise SecurityError(
            "PDF header found after byte 0 (possible polyglot file).",
            code=ErrorCode.INVALID_FILE_SIGNATURE,
            customer_message="The submitted document failed structural signature validation.",
            details={"declared_extension": declared_ext, "detected": "pdf_offset_header"},
        )

    if is_doc_ext:
        raise SecurityError(
            f"Document declared as '{declared_ext}' does not match any allowed document signature.",
            code=ErrorCode.INVALID_FILE_SIGNATURE,
            customer_message="The document contents do not match its file extension.",
            details={"declared_extension": declared_ext, "detected": "unknown"},
        )
    raise InputError(
        "Content does not match any supported document signature (PDF, JPEG, PNG, TIFF).",
        code=ErrorCode.UNSUPPORTED_FORMAT,
        customer_message="Only PDF, JPG, JPEG, PNG, and TIFF documents are supported.",
    )

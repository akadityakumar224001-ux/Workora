"""Strict JSON configuration loader for DEX-1 document ingestion."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.services.document_extraction.models import (
    DEFAULT_ALLOWED_COLOR_MODES,
    DocumentFormat,
    DocumentIngestionConfig,
    DuplicatePolicy,
)

_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "allowed_formats",
        "max_document_size_bytes",
        "max_batch_bytes",
        "max_documents_per_batch",
        "max_pdf_pages",
        "max_image_width",
        "max_image_height",
        "max_image_pixels",
        "max_total_tiff_pixels",
        "max_tiff_frames",
        "max_storage_bytes",
        "max_filename_length",
        "max_concurrency",
        "allowed_color_modes",
        "reject_extension_mismatch",
        "reject_active_pdf_content",
        "quarantine_rejected_documents",
        "duplicate_policy",
        "chunk_size_bytes",
        "allow_missing_filename",
        "pdf_inspector_max_scan_bytes",
    }
)


def _require_int(raw: dict[str, Any], key: str, default: int) -> int:
    value = raw.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ProcessingError(
            f"Configuration key '{key}' must be an integer.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"key": key},
        )
    return value


def _require_bool(raw: dict[str, Any], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ProcessingError(
            f"Configuration key '{key}' must be a boolean.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"key": key},
        )
    return value


def load_document_ingestion_config(path: Path) -> DocumentIngestionConfig:
    """Load and strictly validate a DEX-1 DocumentIngestionConfig JSON file."""
    if path.suffix.lower() != ".json":
        raise ProcessingError(
            f"Unsupported document ingestion config extension: {path.suffix or '<none>'}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "Document ingestion configuration file does not exist.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to parse document ingestion config JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc

    if not isinstance(parsed, dict):
        raise ProcessingError(
            "Document ingestion config root must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    unknown = sorted(set(parsed.keys()) - _ALLOWED_KEYS)
    if unknown:
        raise ProcessingError(
            f"Unknown document ingestion config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    defaults = DocumentIngestionConfig()

    formats_raw = parsed.get("allowed_formats")
    if formats_raw is None:
        allowed_formats = defaults.allowed_formats
    elif isinstance(formats_raw, list) and all(isinstance(x, str) for x in formats_raw):
        try:
            allowed_formats = frozenset(DocumentFormat(item.lower()) for item in formats_raw)
        except ValueError as exc:
            raise ProcessingError(
                f"Invalid document format in allowed_formats: {exc}",
                code=ErrorCode.CONFIGURATION_ERROR,
            ) from exc
    else:
        raise ProcessingError(
            "allowed_formats must be a JSON list of format strings.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    modes_raw = parsed.get("allowed_color_modes")
    if modes_raw is None:
        allowed_modes = DEFAULT_ALLOWED_COLOR_MODES
    elif isinstance(modes_raw, list) and all(isinstance(x, str) and x.strip() for x in modes_raw):
        allowed_modes = frozenset(item.strip() for item in modes_raw)
    else:
        raise ProcessingError(
            "allowed_color_modes must be a JSON list of non-empty strings.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    policy_raw = parsed.get("duplicate_policy", defaults.duplicate_policy.value)
    if not isinstance(policy_raw, str):
        raise ProcessingError(
            "duplicate_policy must be a string.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        duplicate_policy = DuplicatePolicy(policy_raw.upper())
    except ValueError as exc:
        raise ProcessingError(
            f"Unsupported duplicate_policy: {policy_raw}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc

    return DocumentIngestionConfig(
        allowed_formats=allowed_formats,
        max_document_size_bytes=_require_int(
            parsed, "max_document_size_bytes", defaults.max_document_size_bytes
        ),
        max_batch_bytes=_require_int(parsed, "max_batch_bytes", defaults.max_batch_bytes),
        max_documents_per_batch=_require_int(
            parsed, "max_documents_per_batch", defaults.max_documents_per_batch
        ),
        max_pdf_pages=_require_int(parsed, "max_pdf_pages", defaults.max_pdf_pages),
        max_image_width=_require_int(parsed, "max_image_width", defaults.max_image_width),
        max_image_height=_require_int(parsed, "max_image_height", defaults.max_image_height),
        max_image_pixels=_require_int(parsed, "max_image_pixels", defaults.max_image_pixels),
        max_total_tiff_pixels=_require_int(
            parsed, "max_total_tiff_pixels", defaults.max_total_tiff_pixels
        ),
        max_tiff_frames=_require_int(parsed, "max_tiff_frames", defaults.max_tiff_frames),
        max_storage_bytes=_require_int(parsed, "max_storage_bytes", defaults.max_storage_bytes),
        max_filename_length=_require_int(
            parsed, "max_filename_length", defaults.max_filename_length
        ),
        max_concurrency=_require_int(parsed, "max_concurrency", defaults.max_concurrency),
        allowed_color_modes=allowed_modes,
        reject_extension_mismatch=_require_bool(
            parsed, "reject_extension_mismatch", defaults.reject_extension_mismatch
        ),
        reject_active_pdf_content=_require_bool(
            parsed, "reject_active_pdf_content", defaults.reject_active_pdf_content
        ),
        quarantine_rejected_documents=_require_bool(
            parsed, "quarantine_rejected_documents", defaults.quarantine_rejected_documents
        ),
        duplicate_policy=duplicate_policy,
        chunk_size_bytes=_require_int(parsed, "chunk_size_bytes", defaults.chunk_size_bytes),
        allow_missing_filename=_require_bool(
            parsed, "allow_missing_filename", defaults.allow_missing_filename
        ),
        pdf_inspector_max_scan_bytes=_require_int(
            parsed,
            "pdf_inspector_max_scan_bytes",
            defaults.pdf_inspector_max_scan_bytes,
        ),
    )

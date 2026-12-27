"""Factory helpers for structured ingestion ValidationResult records."""

from __future__ import annotations

from workora_engine.core.exceptions import ErrorCode
from workora_engine.core.models import FileId
from workora_engine.core.status import ExceptionSeverity
from workora_engine.ingestion.models import (
    ValidationCategory,
    ValidationResult,
    generate_validation_id,
)


def make_validation(
    *,
    file_id: FileId | None,
    category: ValidationCategory,
    severity: ExceptionSeverity,
    message: str,
    technical_diagnostic: str,
    error_code: ErrorCode | None = None,
    can_continue: bool | None = None,
) -> ValidationResult:
    """Create a ValidationResult with safe defaults for `can_continue`."""
    resolved_continue = (
        can_continue
        if can_continue is not None
        else severity in {ExceptionSeverity.INFO, ExceptionSeverity.WARNING}
    )
    return ValidationResult(
        validation_id=generate_validation_id(),
        file_id=file_id,
        category=category,
        severity=severity,
        error_code=error_code,
        message=message,
        technical_diagnostic=technical_diagnostic,
        can_continue=resolved_continue,
    )


def analyze_headers(
    raw_headers: list[str],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[int, ...]]:
    """Normalise header names and report duplicates and blank column positions (1-indexed)."""
    cleaned: list[str] = []
    seen: dict[str, int] = {}
    duplicates: list[str] = []
    missing_positions: list[int] = []

    for idx, value in enumerate(raw_headers, start=1):
        name = value.strip()
        cleaned.append(name)
        if not name:
            missing_positions.append(idx)
            continue
        folded = name.casefold()
        if folded in seen:
            if name not in duplicates:
                duplicates.append(name)
        else:
            seen[folded] = idx

    return tuple(cleaned), tuple(duplicates), tuple(missing_positions)

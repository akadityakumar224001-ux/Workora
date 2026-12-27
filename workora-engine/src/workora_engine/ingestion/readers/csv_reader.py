"""Streaming CSV inspection and chunked reading with strict error classification."""

from __future__ import annotations

import csv
import io
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, InputError, ProcessingError
from workora_engine.core.models import FileId
from workora_engine.core.status import ExceptionSeverity
from workora_engine.ingestion.models import (
    CsvMetadata,
    IngestionOptions,
    ValidationCategory,
    ValidationResult,
)
from workora_engine.ingestion.validators import analyze_headers, make_validation

_BOM_ENCODINGS: Final[tuple[tuple[bytes, str], ...]] = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\x00\x00\xfe\xff", "utf-32"),
    (b"\xff\xfe\x00\x00", "utf-32"),
    (b"\xfe\xff", "utf-16"),
    (b"\xff\xfe", "utf-16"),
)
_MAX_SAMPLE_LINES: Final[int] = 25


def _detect_encoding(path: Path, options: IngestionOptions) -> tuple[str, bool, str | None]:
    """Return `(encoding, has_bom, fallback_warning)` using strict decoding probes."""
    with path.open("rb") as handle:
        sample = handle.read(options.csv_sample_bytes)

    if not sample:
        raise InputError(
            "CSV file is empty.",
            code=ErrorCode.EMPTY_FILE,
            customer_message="The CSV file is empty.",
        )

    for bom, bom_enc in _BOM_ENCODINGS:
        if sample.startswith(bom):
            try:
                sample.decode(bom_enc, errors="strict")
            except UnicodeDecodeError:
                # Possible truncated multibyte character at sample boundary; verify via stream.
                try:
                    with path.open("r", encoding=bom_enc, errors="strict") as probe:
                        probe.read(min(options.csv_sample_bytes, 4096))
                except UnicodeDecodeError as exc:
                    raise InputError(
                        f"CSV BOM indicated '{bom_enc}' but content failed strict decoding.",
                        code=ErrorCode.INVALID_ENCODING,
                        customer_message="The CSV file encoding is invalid or corrupted.",
                    ) from exc
            return bom_enc, True, None

    # Reject raw NUL bytes in non-BOM CSV samples.
    if b"\x00" in sample:
        raise InputError(
            "CSV sample contains NUL bytes without a UTF-16/UTF-32 BOM.",
            code=ErrorCode.INVALID_ENCODING,
            customer_message="The CSV file contains invalid binary bytes.",
        )

    for enc in options.csv_encodings:
        if enc == "utf-8-sig":
            continue  # Checked explicitly via BOM above; plain UTF-8 handled below.
        try:
            # Handle multibyte UTF-8 truncation at sample end by streaming small read.
            if enc.lower().replace("_", "-") == "utf-8":
                with path.open("r", encoding=enc, errors="strict") as probe:
                    probe.read(options.csv_sample_bytes)
            else:
                sample.decode(enc, errors="strict")
            warning = (
                None
                if enc.lower().replace("_", "-") == "utf-8"
                else f"Detected legacy single-byte encoding '{enc}' instead of UTF-8."
            )
            return enc, False, warning
        except UnicodeDecodeError:
            continue

    raise InputError(
        f"Unable to decode CSV using configured encodings: {options.csv_encodings}",
        code=ErrorCode.INVALID_ENCODING,
        customer_message="The CSV file uses an unsupported or corrupted character encoding.",
    )


def _detect_delimiter(
    path: Path,
    *,
    encoding: str,
    candidates: tuple[str, ...],
    sample_bytes: int,
) -> tuple[str, str | None]:
    """Choose the most consistent delimiter using quote-aware parsing over sample lines."""
    with path.open("r", encoding=encoding, errors="strict", newline="") as handle:
        sample = handle.read(sample_bytes)

    non_empty_lines: list[str] = []
    # Collect lines via csv-safe newline splitting while capping count.
    for line in sample.splitlines():
        if line.strip():
            non_empty_lines.append(line)
        if len(non_empty_lines) >= _MAX_SAMPLE_LINES:
            break

    if not non_empty_lines:
        return candidates[0], "CSV sample contained only blank lines; defaulted delimiter."

    sample_text = "\n".join(non_empty_lines)
    best_delim = candidates[0]
    best_score: tuple[int, int, int] = (-1, -1, -1)

    for delim in candidates:
        try:
            rows = list(csv.reader(io.StringIO(sample_text), delimiter=delim, strict=True))
        except csv.Error:
            continue
        lengths = [len(row) for row in rows if any(cell.strip() for cell in row)]
        if not lengths:
            continue
        max_len = max(lengths)
        if max_len <= 1:
            continue
        mode_count = max(lengths.count(length) for length in set(lengths))
        # Prefer consistent multi-column rows, then higher consistency count, then width.
        score = (1 if len(set(lengths)) == 1 else 0, mode_count, max_len)
        if score > best_score:
            best_score = score
            best_delim = delim

    if best_score[0] == -1:
        return candidates[0], (
            f"Could not conclusively detect a multi-column delimiter; defaulted to "
            f"{candidates[0]!r}."
        )
    return best_delim, None


def _is_row_empty(row: list[str]) -> bool:
    return len(row) == 0 or all(cell.strip() == "" for cell in row)


def _set_csv_field_limit(max_field_bytes: int) -> int:
    previous = csv.field_size_limit()
    csv.field_size_limit(max_field_bytes)
    return previous


def inspect_csv(
    path: Path,
    *,
    file_id: FileId,
    limits: LimitsConfig,
    options: IngestionOptions,
    deadline_monotonic: float | None = None,
) -> tuple[CsvMetadata | None, list[ValidationResult]]:
    """Stream-inspect a CSV file for encoding, delimiter, headers, structure, and limits."""
    validations: list[ValidationResult] = []
    max_issues = options.max_validation_issues_per_file

    def add_issue(item: ValidationResult) -> None:
        if len(validations) < max_issues:
            validations.append(item)

    try:
        encoding, has_bom, encoding_warning = _detect_encoding(path, options)
    except InputError as exc:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.ENCODING,
                severity=ExceptionSeverity.ERROR,
                error_code=exc.code,
                message=exc.customer_message,
                technical_diagnostic=exc.message,
                can_continue=False,
            )
        )
        return None, validations

    if has_bom:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.ENCODING,
                severity=ExceptionSeverity.INFO,
                message=f"Detected byte order mark (BOM) with encoding '{encoding}'.",
                technical_diagnostic=f"BOM detected: {encoding}.",
                can_continue=True,
            )
        )
    if encoding_warning is not None:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.ENCODING,
                severity=ExceptionSeverity.WARNING,
                message=f"File was read using fallback encoding '{encoding}'.",
                technical_diagnostic=encoding_warning,
                can_continue=True,
            )
        )

    delimiter, delim_warning = _detect_delimiter(
        path,
        encoding=encoding,
        candidates=options.csv_delimiters,
        sample_bytes=options.csv_sample_bytes,
    )
    if delim_warning is not None:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.FORMAT,
                severity=ExceptionSeverity.WARNING,
                message="Delimiter detection fell back to default; please confirm column parsing.",
                technical_diagnostic=delim_warning,
                can_continue=True,
            )
        )

    prev_limit = _set_csv_field_limit(options.csv_max_field_size_bytes)
    row_count = 0
    data_row_count = 0
    empty_row_count = 0
    inconsistent_row_count = 0
    malformed_row_count = 0
    headers: tuple[str, ...] = ()
    duplicate_headers: tuple[str, ...] = ()
    missing_header_positions: tuple[int, ...] = ()
    has_header = False
    expected_cols: int | None = None
    inconsistent_logged = 0

    try:
        with path.open("r", encoding=encoding, errors="strict", newline="") as handle:
            reader = csv.reader(handle, delimiter=delimiter, strict=True)
            while True:
                if deadline_monotonic is not None and time.monotonic() > deadline_monotonic:
                    raise ProcessingError(
                        "CSV inspection exceeded configured execution timeout.",
                        code=ErrorCode.TIMEOUT_ERROR,
                        customer_message="Processing timed out while reading the CSV file.",
                    )
                try:
                    row = next(reader)
                except StopIteration:
                    break
                except UnicodeDecodeError as exc:
                    add_issue(
                        make_validation(
                            file_id=file_id,
                            category=ValidationCategory.ENCODING,
                            severity=ExceptionSeverity.ERROR,
                            error_code=ErrorCode.INVALID_ENCODING,
                            message="The CSV file contains invalid encoded characters.",
                            technical_diagnostic=(
                                f"UnicodeDecodeError near row {row_count + 1} "
                                f"(byte pos {exc.start}): {exc.reason}"
                            ),
                            can_continue=False,
                        )
                    )
                    return None, validations
                except csv.Error as exc:
                    malformed_row_count += 1
                    add_issue(
                        make_validation(
                            file_id=file_id,
                            category=ValidationCategory.STRUCTURE,
                            severity=ExceptionSeverity.ERROR,
                            error_code=ErrorCode.CSV_PARSE_ERROR,
                            message="The CSV file contains malformed quoting or record syntax.",
                            technical_diagnostic=(
                                f"csv.Error near record {row_count + 1}: {exc}"
                            ),
                            can_continue=False,
                        )
                    )
                    break

                row_count += 1
                if _is_row_empty(row):
                    empty_row_count += 1
                    continue

                if not has_header:
                    has_header = True
                    headers, duplicate_headers, missing_header_positions = analyze_headers(row)
                    expected_cols = len(headers)

                    # Treat a header row whose entries are ALL numeric as likely missing header.
                    if options.csv_require_header and missing_header_positions:
                        add_issue(
                            make_validation(
                                file_id=file_id,
                                category=ValidationCategory.HEADER,
                                severity=ExceptionSeverity.ERROR,
                                error_code=ErrorCode.MISSING_HEADER,
                                message=(
                                    "One or more CSV header column names are blank "
                                    f"(positions: {list(missing_header_positions)})."
                                ),
                                technical_diagnostic=(
                                    f"Blank header cells at 1-indexed columns "
                                    f"{list(missing_header_positions)}."
                                ),
                                can_continue=False,
                            )
                        )
                    if duplicate_headers:
                        sev = (
                            ExceptionSeverity.WARNING
                            if options.csv_allow_duplicate_headers
                            else ExceptionSeverity.ERROR
                        )
                        add_issue(
                            make_validation(
                                file_id=file_id,
                                category=ValidationCategory.HEADER,
                                severity=sev,
                                error_code=ErrorCode.DUPLICATE_HEADER,
                                message=(
                                    "Duplicate column headers were found: "
                                    f"{', '.join(duplicate_headers)}."
                                ),
                                technical_diagnostic=(
                                    f"Case-insensitive duplicate headers: {list(duplicate_headers)}"
                                ),
                                can_continue=options.csv_allow_duplicate_headers,
                            )
                        )
                    continue

                data_row_count += 1
                if expected_cols is not None and len(row) != expected_cols:
                    inconsistent_row_count += 1
                    if inconsistent_logged < 10:
                        inconsistent_logged += 1
                        sev = (
                            ExceptionSeverity.WARNING
                            if options.csv_allow_inconsistent_rows
                            else ExceptionSeverity.ERROR
                        )
                        add_issue(
                            make_validation(
                                file_id=file_id,
                                category=ValidationCategory.STRUCTURE,
                                severity=sev,
                                error_code=ErrorCode.INVALID_CSV_STRUCTURE,
                                message=(
                                    f"Row {row_count} has {len(row)} columns, "
                                    f"expected {expected_cols}."
                                ),
                                technical_diagnostic=(
                                    f"Row {row_count} width mismatch: got {len(row)}, "
                                    f"expected {expected_cols}."
                                ),
                                can_continue=options.csv_allow_inconsistent_rows,
                            )
                        )
    except ProcessingError as exc:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.RESOURCE_LIMIT,
                severity=ExceptionSeverity.ERROR,
                error_code=exc.code,
                message=exc.customer_message,
                technical_diagnostic=exc.message,
                can_continue=False,
            )
        )
        return None, validations
    except OSError as exc:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.FILE,
                severity=ExceptionSeverity.ERROR,
                error_code=ErrorCode.UNREADABLE_FILE,
                message="The CSV file could not be read.",
                technical_diagnostic=(
                    f"OSError reading CSV: {type(exc).__name__} (errno={exc.errno})"
                ),
                can_continue=False,
            )
        )
        return None, validations
    finally:
        csv.field_size_limit(prev_limit)

    if not has_header:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.HEADER,
                severity=ExceptionSeverity.ERROR,
                error_code=(
                    ErrorCode.MISSING_HEADER if empty_row_count > 0 else ErrorCode.EMPTY_FILE
                ),
                message="The CSV file contains no usable header or data rows.",
                technical_diagnostic=(
                    f"row_count={row_count}, empty_row_count={empty_row_count}."
                ),
                can_continue=False,
            )
        )
    elif data_row_count == 0 and malformed_row_count == 0:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.STRUCTURE,
                severity=ExceptionSeverity.WARNING,
                message="The CSV file has a header row but no data rows.",
                technical_diagnostic="header_present=True, data_row_count=0.",
                can_continue=True,
            )
        )

    if empty_row_count > 0:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.STRUCTURE,
                severity=ExceptionSeverity.INFO,
                message=f"Detected {empty_row_count} empty row(s) in the CSV file.",
                technical_diagnostic=(
                    f"empty_row_count={empty_row_count}, skip={options.csv_skip_empty_rows}."
                ),
                can_continue=True,
            )
        )

    if inconsistent_row_count > 10:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.STRUCTURE,
                severity=(
                    ExceptionSeverity.WARNING
                    if options.csv_allow_inconsistent_rows
                    else ExceptionSeverity.ERROR
                ),
                error_code=ErrorCode.INVALID_CSV_STRUCTURE,
                message=(
                    f"A total of {inconsistent_row_count} rows had mismatched column counts "
                    "(showing first 10)."
                ),
                technical_diagnostic=(
                    f"inconsistent_row_count={inconsistent_row_count}, "
                    f"expected_cols={expected_cols}."
                ),
                can_continue=options.csv_allow_inconsistent_rows,
            )
        )

    metadata = CsvMetadata(
        encoding=encoding,
        has_bom=has_bom,
        delimiter=delimiter,
        has_header=has_header,
        headers=headers,
        duplicate_headers=duplicate_headers,
        missing_header_positions=missing_header_positions,
        row_count=row_count,
        data_row_count=data_row_count,
        empty_row_count=empty_row_count,
        inconsistent_row_count=inconsistent_row_count,
        malformed_row_count=malformed_row_count,
    )
    return metadata, validations


def iter_csv_chunks(
    path: Path,
    *,
    encoding: str,
    delimiter: str,
    chunk_size: int,
    skip_empty_rows: bool = True,
    max_field_size_bytes: int = 1_048_576,
) -> Iterator[list[list[str]]]:
    """Yield CSV rows in bounded chunks for downstream streaming consolidation."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive.")
    prev_limit = _set_csv_field_limit(max_field_size_bytes)
    try:
        with path.open("r", encoding=encoding, errors="strict", newline="") as handle:
            reader = csv.reader(handle, delimiter=delimiter, strict=True)
            chunk: list[list[str]] = []
            for row in reader:
                if skip_empty_rows and _is_row_empty(row):
                    continue
                chunk.append(row)
                if len(chunk) >= chunk_size:
                    yield chunk
                    chunk = []
            if chunk:
                yield chunk
    finally:
        csv.field_size_limit(prev_limit)

"""Content-based format inspection and streaming chunk readers for RBI-1.

Reuses shared E3 `detect_file_format`, `inspect_csv`, `iter_csv_chunks`,
`inspect_excel`, and `iter_excel_sheet_rows` directly for CSV/XLSX/XLSM.
Adds bounded JSON and true streaming JSONL inspection/iteration without
modifying E3 modules. Parquet is explicitly deferred (`pyarrow` absent).
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, InputError, ProcessingError, SecurityError
from workora_engine.core.status import ExceptionSeverity
from workora_engine.ingestion.detector import DetectionResult, detect_file_format
from workora_engine.ingestion.readers.csv_reader import iter_csv_chunks
from workora_engine.ingestion.readers.excel_reader import iter_excel_sheet_rows
from workora_engine.services.reporting.config import RbiIngestionConfig
from workora_engine.services.reporting.models import (
    JsonSourceMetadata,
    ReportingSourceRecord,
    SourceFormat,
    SourceRecordChunk,
    SourceValidationIssue,
)

_PARQUET_MAGIC: Final[bytes] = b"PAR1"
_JSON_EXTENSIONS: Final[frozenset[str]] = frozenset({".json"})
_JSONL_EXTENSIONS: Final[frozenset[str]] = frozenset({".jsonl", ".ndjson"})
_MAX_OBSERVED_KEYS: Final[int] = 2048
_MAX_MALFORMED_ISSUE_SAMPLES: Final[int] = 20


def _reject_non_standard_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant rejected: {token}")


def _measure_json_depth(root: Any, *, max_allowed: int) -> int:
    """Measure maximum nesting depth iteratively (avoids Python recursion crashes)."""
    max_depth = 0
    stack: list[tuple[Any, int]] = [(root, 1 if isinstance(root, (dict, list)) else 0)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            max_depth = depth
        if max_depth > max_allowed:
            return max_depth
        if isinstance(node, dict):
            for val in node.values():
                if isinstance(val, (dict, list)):
                    stack.append((val, depth + 1))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append((item, depth + 1))
    return max_depth


def _detect_json_encoding(path: Path, allowed: tuple[str, ...]) -> tuple[str, bool]:
    with path.open("rb") as fh:
        head = fh.read(4)
    if head.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig", True
    if head.startswith((b"\xfe\xff", b"\xff\xfe", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")):
        raise InputError(
            "Unsupported UTF-16/UTF-32 JSON encoding; supply UTF-8 or UTF-8 with BOM.",
            code=ErrorCode.INVALID_ENCODING,
            customer_message="JSON sources must be encoded as UTF-8.",
        )
    for enc in allowed:
        if enc == "utf-8-sig":
            continue
        return enc, False
    return "utf-8", False


def _looks_like_jsonl_stream(path: Path, encoding: str) -> bool:
    """Distinguish multi-line JSONL object streams from a single JSON document."""
    non_empty_checked = 0
    parsed_objects = 0
    with path.open("r", encoding=encoding, errors="strict") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            non_empty_checked += 1
            if not stripped.startswith("{"):
                return False
            try:
                obj = json.loads(stripped, parse_constant=_reject_non_standard_json_constant)
            except ValueError:
                return False
            if not isinstance(obj, dict):
                return False
            parsed_objects += 1
            if parsed_objects >= 2:
                return True
            if non_empty_checked >= 5:
                break
    return False


def detect_reporting_format(
    path: Path,
    *,
    declared_filename: str,
    config: RbiIngestionConfig,
) -> DetectionResult:
    """Identify CSV/XLSX/XLSM/JSON/JSONL strictly by content; reject Parquet & mismatches."""
    declared_ext = Path(declared_filename).suffix.lower()
    with path.open("rb") as fh:
        head = fh.read(8192)
    if not head:
        raise InputError(
            "Source file contains zero readable bytes.",
            code=ErrorCode.EMPTY_FILE,
            customer_message="The submitted source file is empty.",
        )

    # Explicit Parquet detection & honest deferral message.
    if head.startswith(_PARQUET_MAGIC):
        raise InputError(
            "Parquet format detected, but Parquet support is deferred in this "
            "zero-dependency build (pyarrow/DuckDB absent per ADR-RBI-001/003).",
            code=ErrorCode.UNSUPPORTED_FORMAT,
            customer_message="Parquet files are not supported in the current engine build.",
            details={"detected": "parquet"},
        )
    if declared_ext == ".parquet":
        raise SecurityError(
            "File declared as '.parquet' does not carry Parquet magic header PAR1.",
            code=ErrorCode.INVALID_FILE_SIGNATURE,
            customer_message="The file contents do not match its .parquet extension.",
            details={"declared_extension": ".parquet"},
        )

    # JSON / JSONL declared extensions: verify binary signatures first, then text structure.
    if declared_ext in _JSON_EXTENSIONS or declared_ext in _JSONL_EXTENSIONS:
        if head.startswith(
            (b"PK\x03\x04", b"\xd0\xcf\x11\xe0", b"%PDF-", b"\x89PNG", b"\xff\xd8\xff", b"\x7fELF")
        ) or (head.startswith(b"MZ") and b"\x00" in head[:256]):
            raise SecurityError(
                f"File declared as '{declared_ext}' matched a binary/archive signature.",
                code=ErrorCode.INVALID_FILE_SIGNATURE,
                customer_message="The file contents do not match its file extension.",
                details={"declared_extension": declared_ext},
            )
        if b"\x00" in head and not head.startswith((b"\xfe\xff", b"\xff\xfe")):
            raise SecurityError(
                f"File declared as '{declared_ext}' contains binary NUL bytes.",
                code=ErrorCode.INVALID_FILE_SIGNATURE,
                customer_message="The file appears to contain binary data rather than JSON text.",
                details={"declared_extension": declared_ext},
            )
        if declared_ext in _JSONL_EXTENSIONS:
            return DetectionResult(
                detected_format="jsonl",
                declared_extension=declared_ext,
                diagnostic="Declared JSONL/NDJSON text stream validated against binary signatures.",
            )
        return DetectionResult(
            detected_format="json",
            declared_extension=declared_ext,
            diagnostic="Declared JSON text document validated against binary signatures.",
        )

    # Delegate CSV/XLSX/XLSM/binary/executable detection to E3 first.
    e3_det = detect_file_format(path, declared_filename=declared_filename, limits=config.limits)
    if e3_det.detected_format == "csv" and e3_det.declared_extension in {
        "",
        ".txt",
        ".log",
        ".dat",
    }:
        # Check whether an extensionless/txt file is actually JSON or JSONL by content.
        probe_head = head.lstrip(b"\xef\xbb\xbf \t\r\n")
        if probe_head.startswith((b"{", b"[")):
            enc, has_bom = _detect_json_encoding(path, config.json_encodings)
            try:
                if _looks_like_jsonl_stream(path, enc):
                    return DetectionResult(
                        detected_format="jsonl",
                        declared_extension=declared_ext,
                        bom_encoding="utf-8-sig" if has_bom else None,
                        diagnostic="Detected JSONL stream from file content.",
                    )
            except UnicodeDecodeError:
                pass
            if probe_head.startswith(b"[") or probe_head.startswith(b"{"):
                try:
                    if path.stat().st_size <= config.json_max_file_bytes:
                        with path.open("r", encoding=enc, errors="strict") as fh:
                            json.load(fh, parse_constant=_reject_non_standard_json_constant)
                        return DetectionResult(
                            detected_format="json",
                            declared_extension=declared_ext,
                            bom_encoding="utf-8-sig" if has_bom else None,
                            diagnostic="Detected structured JSON document from file content.",
                        )
                except (UnicodeDecodeError, ValueError, OSError):
                    pass

    return e3_det


def _extract_json_records(
    parsed: Any,
    *,
    records_key: str | None,
) -> tuple[str, list[Any], tuple[str, ...], str | None]:
    if isinstance(parsed, list):
        return "array_of_objects", parsed, (), None
    if isinstance(parsed, dict):
        top_keys = tuple(str(k) for k in list(parsed.keys())[:_MAX_OBSERVED_KEYS])
        if records_key is not None:
            if records_key not in parsed or not isinstance(parsed[records_key], list):
                raise InputError(
                    f"JSON document does not contain a list at key '{records_key}'.",
                    code=ErrorCode.JSON_PARSE_ERROR,
                    customer_message=(
                        f"Expected a JSON array at configured key '{records_key}'."
                    ),
                )
            return "object_with_records", list(parsed[records_key]), top_keys, records_key
        return "object", [parsed], top_keys, None
    raise InputError(
        "JSON root value must be an object or an array of records.",
        code=ErrorCode.JSON_PARSE_ERROR,
        customer_message="JSON sources must contain an object or an array of objects.",
    )


def inspect_json_file(
    path: Path,
    *,
    config: RbiIngestionConfig,
    records_key: str | None = None,
    deadline_monotonic: float | None = None,
) -> tuple[JsonSourceMetadata, list[SourceValidationIssue]]:
    """Validate a structured JSON file within bounded byte, depth, and record limits."""
    issues: list[SourceValidationIssue] = []
    size_bytes = path.stat().st_size
    if size_bytes > config.json_max_file_bytes:
        raise ProcessingError(
            f"JSON file size {size_bytes} exceeds json_max_file_bytes "
            f"({config.json_max_file_bytes}). Use JSONL for larger datasets.",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            customer_message="The JSON file exceeds the maximum allowed size; use JSONL.",
        )

    encoding, has_bom = _detect_json_encoding(path, config.json_encodings)
    if deadline_monotonic is not None and time.monotonic() > deadline_monotonic:
        raise ProcessingError(
            "Execution timeout exceeded before JSON parsing.",
            code=ErrorCode.TIMEOUT_ERROR,
        )
    try:
        with path.open("r", encoding=encoding, errors="strict") as fh:
            parsed = json.load(fh, parse_constant=_reject_non_standard_json_constant)
    except UnicodeDecodeError as exc:
        raise InputError(
            f"JSON file failed strict '{encoding}' decoding.",
            code=ErrorCode.INVALID_ENCODING,
            customer_message="The JSON file contains invalid character encoding.",
        ) from exc
    except (ValueError, RecursionError) as exc:
        raise InputError(
            f"Malformed JSON document: {exc}",
            code=ErrorCode.JSON_PARSE_ERROR,
            customer_message="The JSON file is malformed and could not be parsed.",
        ) from exc

    max_depth = _measure_json_depth(parsed, max_allowed=config.json_max_depth)
    if max_depth > config.json_max_depth:
        raise ProcessingError(
            f"JSON nesting depth exceeded json_max_depth ({config.json_max_depth}).",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            customer_message="The JSON document is nested too deeply.",
        )

    structure_kind, records, top_keys, used_key = _extract_json_records(
        parsed, records_key=records_key
    )
    record_count = len(records)
    if record_count > config.json_max_records:
        raise ProcessingError(
            f"JSON record count {record_count} exceeds json_max_records "
            f"({config.json_max_records}).",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            customer_message="The JSON dataset exceeds the maximum permitted record count.",
        )

    if record_count == 0:
        issues.append(
            SourceValidationIssue(
                category="STRUCTURE",
                severity=ExceptionSeverity.WARNING,
                error_code=ErrorCode.EMPTY_FILE,
                message="The JSON source contains zero records.",
                technical_diagnostic="Parsed JSON array/records collection is empty.",
                can_continue=True,
            )
        )

    observed_keys: dict[str, None] = {}
    non_object_count = 0
    for rec in records:
        if isinstance(rec, Mapping):
            for key in rec:
                k_str = str(key)
                if k_str not in observed_keys:
                    if len(observed_keys) >= config.json_max_columns:
                        raise ProcessingError(
                            f"JSON distinct column/key count exceeded json_max_columns "
                            f"({config.json_max_columns}).",
                            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                            customer_message="The JSON source has too many distinct fields.",
                        )
                    observed_keys[k_str] = None
        else:
            non_object_count += 1

    if non_object_count > 0:
        issues.append(
            SourceValidationIssue(
                category="STRUCTURE",
                severity=ExceptionSeverity.ERROR,
                error_code=ErrorCode.JSON_PARSE_ERROR,
                message="JSON record array contains non-object elements.",
                technical_diagnostic=(
                    f"{non_object_count} of {record_count} JSON array elements are not objects."
                ),
                can_continue=False,
            )
        )

    meta = JsonSourceMetadata(
        structure_kind=structure_kind,
        encoding=encoding,
        has_bom=has_bom,
        record_count=record_count,
        empty_line_count=0,
        malformed_line_count=0,
        top_level_keys=top_keys,
        observed_record_keys=tuple(observed_keys.keys()),
        max_observed_depth=max_depth,
        records_key_path=used_key,
    )
    return meta, issues


def inspect_jsonl_file(
    path: Path,
    *,
    config: RbiIngestionConfig,
    deadline_monotonic: float | None = None,
) -> tuple[JsonSourceMetadata, list[SourceValidationIssue]]:
    """Incrementally validate a JSONL/NDJSON file line-by-line with bounded memory."""
    issues: list[SourceValidationIssue] = []
    encoding, has_bom = _detect_json_encoding(path, config.json_encodings)
    record_count = 0
    empty_lines = 0
    malformed_lines = 0
    max_depth = 0
    observed_keys: dict[str, None] = {}
    sample_errors = 0

    try:
        with path.open("r", encoding=encoding, errors="strict", newline="") as fh:
            line_no = 0
            while True:
                if deadline_monotonic is not None and (line_no % 5000 == 0):
                    if time.monotonic() > deadline_monotonic:
                        raise ProcessingError(
                            "Execution timeout exceeded during JSONL streaming inspection.",
                            code=ErrorCode.TIMEOUT_ERROR,
                        )
                raw_line = fh.readline(config.jsonl_max_line_bytes + 1)
                if not raw_line:
                    break
                line_no += 1
                if len(raw_line.encode("utf-8", errors="ignore")) > config.jsonl_max_line_bytes:
                    raise ProcessingError(
                        f"JSONL line {line_no} exceeded jsonl_max_line_bytes "
                        f"({config.jsonl_max_line_bytes}).",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                        customer_message="A JSONL record exceeds the maximum allowed line size.",
                    )
                stripped = raw_line.strip()
                if not stripped:
                    empty_lines += 1
                    continue
                try:
                    parsed = json.loads(
                        stripped, parse_constant=_reject_non_standard_json_constant
                    )
                except (ValueError, RecursionError) as exc:
                    malformed_lines += 1
                    if sample_errors < _MAX_MALFORMED_ISSUE_SAMPLES:
                        sample_errors += 1
                        issues.append(
                            SourceValidationIssue(
                                category="STRUCTURE",
                                severity=(
                                    ExceptionSeverity.WARNING
                                    if config.jsonl_allow_malformed_lines
                                    else ExceptionSeverity.ERROR
                                ),
                                error_code=ErrorCode.JSONL_PARSE_ERROR,
                                message=f"Malformed JSONL record on line {line_no}.",
                                technical_diagnostic=f"Line {line_no} parse error: {exc}",
                                can_continue=config.jsonl_allow_malformed_lines,
                            )
                        )
                    continue

                if not isinstance(parsed, dict):
                    malformed_lines += 1
                    if sample_errors < _MAX_MALFORMED_ISSUE_SAMPLES:
                        sample_errors += 1
                        issues.append(
                            SourceValidationIssue(
                                category="STRUCTURE",
                                severity=(
                                    ExceptionSeverity.WARNING
                                    if config.jsonl_allow_malformed_lines
                                    else ExceptionSeverity.ERROR
                                ),
                                error_code=ErrorCode.JSONL_PARSE_ERROR,
                                message=f"JSONL line {line_no} is not a JSON object.",
                                technical_diagnostic=(
                                    f"Line {line_no} decoded as {type(parsed).__name__}."
                                ),
                                can_continue=config.jsonl_allow_malformed_lines,
                            )
                        )
                    continue

                depth = _measure_json_depth(parsed, max_allowed=config.json_max_depth)
                if depth > config.json_max_depth:
                    raise ProcessingError(
                        f"JSONL line {line_no} exceeded json_max_depth ({config.json_max_depth}).",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                        customer_message="A JSONL record is nested too deeply.",
                    )
                if depth > max_depth:
                    max_depth = depth

                record_count += 1
                if record_count > config.jsonl_max_rows:
                    raise ProcessingError(
                        f"JSONL record count exceeded jsonl_max_rows ({config.jsonl_max_rows}).",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                        customer_message="The JSONL source exceeds the maximum row limit.",
                    )
                if len(observed_keys) < _MAX_OBSERVED_KEYS:
                    for key in parsed:
                        k_str = str(key)
                        if k_str not in observed_keys:
                            if len(observed_keys) >= config.json_max_columns:
                                raise ProcessingError(
                                    f"JSONL distinct key count exceeded json_max_columns "
                                    f"({config.json_max_columns}).",
                                    code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                                    customer_message=(
                                        "The JSONL source has too many distinct fields."
                                    ),
                                )
                            observed_keys[k_str] = None
    except UnicodeDecodeError as exc:
        raise InputError(
            f"JSONL file failed strict '{encoding}' decoding.",
            code=ErrorCode.INVALID_ENCODING,
            customer_message="The JSONL file contains invalid character encoding.",
        ) from exc

    if record_count == 0 and malformed_lines == 0:
        issues.append(
            SourceValidationIssue(
                category="STRUCTURE",
                severity=ExceptionSeverity.WARNING,
                error_code=ErrorCode.EMPTY_FILE,
                message="The JSONL source contains zero records.",
                technical_diagnostic=f"Skipped {empty_lines} empty line(s).",
                can_continue=True,
            )
        )

    meta = JsonSourceMetadata(
        structure_kind="jsonl_objects",
        encoding=encoding,
        has_bom=has_bom,
        record_count=record_count,
        empty_line_count=empty_lines,
        malformed_line_count=malformed_lines,
        top_level_keys=(),
        observed_record_keys=tuple(observed_keys.keys()),
        max_observed_depth=max_depth,
        records_key_path=None,
    )
    return meta, issues


def _row_to_dict(columns: tuple[str, ...], values: list[str]) -> dict[str, Any]:
    row_dict: dict[str, Any] = {}
    for idx, col in enumerate(columns):
        row_dict[col] = values[idx] if idx < len(values) else ""
    if len(values) > len(columns):
        for extra_idx in range(len(columns), len(values)):
            row_dict[f"_extra_col_{extra_idx + 1}"] = values[extra_idx]
    return row_dict


def _make_unique_headers(raw_headers: list[str]) -> tuple[str, ...]:
    seen: dict[str, int] = {}
    result: list[str] = []
    for idx, item in enumerate(raw_headers, start=1):
        base = item.strip() if item.strip() else f"_col_{idx}"
        count = seen.get(base, 0) + 1
        seen[base] = count
        result.append(base if count == 1 else f"{base}__{count}")
    return tuple(result)


def iter_source_chunks(
    source: ReportingSourceRecord,
    resolved_path: Path,
    *,
    config: RbiIngestionConfig,
    sheet_name: str | None = None,
    chunk_size: int | None = None,
    skip_empty_rows: bool = True,
) -> Iterator[SourceRecordChunk]:
    """Stream records from a registered source as `SourceRecordChunk` (no paths leaked)."""
    effective_chunk = chunk_size if chunk_size is not None else config.chunk_size_rows
    if effective_chunk <= 0:
        raise ProcessingError(
            "chunk_size must be positive.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    fmt = source.detected_format
    if fmt is SourceFormat.CSV:
        summary = source.csv_metadata_summary or {}
        encoding = str(summary.get("encoding", "utf-8"))
        delimiter = str(summary.get("delimiter", ","))
        has_header = bool(summary.get("has_header", True))
        columns: tuple[str, ...] = ()
        row_num = 0
        chunk_idx = 0
        rows_buf: list[dict[str, Any]] = []
        nums_buf: list[int] = []

        for raw_chunk in iter_csv_chunks(
            resolved_path,
            encoding=encoding,
            delimiter=delimiter,
            chunk_size=effective_chunk,
            skip_empty_rows=skip_empty_rows,
            max_field_size_bytes=config.csv_max_field_size_bytes,
        ):
            for raw_row in raw_chunk:
                row_num += 1
                if not columns:
                    if has_header:
                        columns = _make_unique_headers(raw_row)
                        continue
                    columns = tuple(f"_col_{i}" for i in range(1, len(raw_row) + 1))
                rows_buf.append(_row_to_dict(columns, raw_row))
                nums_buf.append(row_num)
                if len(rows_buf) >= effective_chunk:
                    yield SourceRecordChunk(
                        source_id=source.source_id,
                        source_version=source.source_version,
                        detected_format=fmt,
                        sheet_name=None,
                        chunk_index=chunk_idx,
                        columns=columns,
                        row_numbers=tuple(nums_buf),
                        rows=tuple(rows_buf),
                    )
                    chunk_idx += 1
                    rows_buf = []
                    nums_buf = []
        if rows_buf:
            yield SourceRecordChunk(
                source_id=source.source_id,
                source_version=source.source_version,
                detected_format=fmt,
                sheet_name=None,
                chunk_index=chunk_idx,
                columns=columns,
                row_numbers=tuple(nums_buf),
                rows=tuple(rows_buf),
            )
        return

    if fmt in {SourceFormat.XLSX, SourceFormat.XLSM}:
        target_sheet = sheet_name
        if target_sheet is None:
            selected = [ws.sheet_name for ws in source.worksheet_refs if ws.selected]
            if not selected:
                raise InputError(
                    "No selected worksheet available in workbook source.",
                    code=ErrorCode.EMPTY_WORKSHEET,
                    customer_message="The workbook has no selected non-empty worksheet.",
                )
            target_sheet = selected[0]

        e3_opts = config.to_e3_ingestion_options()
        columns = ()
        row_num = 0
        chunk_idx = 0
        rows_buf = []
        nums_buf = []
        for raw_row in iter_excel_sheet_rows(
            resolved_path,
            sheet_name=target_sheet,
            limits=config.limits,
            options=e3_opts,
        ):
            row_num += 1
            if not columns:
                columns = _make_unique_headers(raw_row)
                continue
            rows_buf.append(_row_to_dict(columns, raw_row))
            nums_buf.append(row_num)
            if len(rows_buf) >= effective_chunk:
                yield SourceRecordChunk(
                    source_id=source.source_id,
                    source_version=source.source_version,
                    detected_format=fmt,
                    sheet_name=target_sheet,
                    chunk_index=chunk_idx,
                    columns=columns,
                    row_numbers=tuple(nums_buf),
                    rows=tuple(rows_buf),
                )
                chunk_idx += 1
                rows_buf = []
                nums_buf = []
        if rows_buf:
            yield SourceRecordChunk(
                source_id=source.source_id,
                source_version=source.source_version,
                detected_format=fmt,
                sheet_name=target_sheet,
                chunk_index=chunk_idx,
                columns=columns,
                row_numbers=tuple(nums_buf),
                rows=tuple(rows_buf),
            )
        return

    if fmt is SourceFormat.JSON:
        jmeta = source.json_metadata
        encoding = jmeta.encoding if jmeta else "utf-8"
        rec_key = jmeta.records_key_path if jmeta else None
        with resolved_path.open("r", encoding=encoding, errors="strict") as fh:
            parsed = json.load(fh, parse_constant=_reject_non_standard_json_constant)
        _kind, records, _top_keys, _used = _extract_json_records(parsed, records_key=rec_key)
        cols = jmeta.observed_record_keys if jmeta else ()
        chunk_idx = 0
        rows_buf = []
        nums_buf = []
        for idx, rec in enumerate(records, start=1):
            if isinstance(rec, Mapping):
                rows_buf.append(dict(rec))
                nums_buf.append(idx)
            if len(rows_buf) >= effective_chunk:
                yield SourceRecordChunk(
                    source_id=source.source_id,
                    source_version=source.source_version,
                    detected_format=fmt,
                    sheet_name=None,
                    chunk_index=chunk_idx,
                    columns=cols,
                    row_numbers=tuple(nums_buf),
                    rows=tuple(rows_buf),
                )
                chunk_idx += 1
                rows_buf = []
                nums_buf = []
        if rows_buf:
            yield SourceRecordChunk(
                source_id=source.source_id,
                source_version=source.source_version,
                detected_format=fmt,
                sheet_name=None,
                chunk_index=chunk_idx,
                columns=cols,
                row_numbers=tuple(nums_buf),
                rows=tuple(rows_buf),
            )
        return

    if fmt is SourceFormat.JSONL:
        jmeta = source.json_metadata
        encoding = jmeta.encoding if jmeta else "utf-8"
        cols = jmeta.observed_record_keys if jmeta else ()
        chunk_idx = 0
        rows_buf = []
        nums_buf = []
        with resolved_path.open("r", encoding=encoding, errors="strict", newline="") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(
                        stripped, parse_constant=_reject_non_standard_json_constant
                    )
                except ValueError:
                    if config.jsonl_allow_malformed_lines:
                        continue
                    raise InputError(
                        f"Malformed JSONL record on line {line_no}.",
                        code=ErrorCode.JSONL_PARSE_ERROR,
                    ) from None
                if not isinstance(parsed, dict):
                    if config.jsonl_allow_malformed_lines:
                        continue
                    raise InputError(
                        f"JSONL line {line_no} is not a JSON object.",
                        code=ErrorCode.JSONL_PARSE_ERROR,
                    )
                rows_buf.append(parsed)
                nums_buf.append(line_no)
                if len(rows_buf) >= effective_chunk:
                    yield SourceRecordChunk(
                        source_id=source.source_id,
                        source_version=source.source_version,
                        detected_format=fmt,
                        sheet_name=None,
                        chunk_index=chunk_idx,
                        columns=cols,
                        row_numbers=tuple(nums_buf),
                        rows=tuple(rows_buf),
                    )
                    chunk_idx += 1
                    rows_buf = []
                    nums_buf = []
        if rows_buf:
            yield SourceRecordChunk(
                source_id=source.source_id,
                source_version=source.source_version,
                detected_format=fmt,
                sheet_name=None,
                chunk_index=chunk_idx,
                columns=cols,
                row_numbers=tuple(nums_buf),
                rows=tuple(rows_buf),
            )
        return

    raise InputError(
        f"Streaming read is not supported for format '{fmt.value}'.",
        code=ErrorCode.UNSUPPORTED_FORMAT,
    )

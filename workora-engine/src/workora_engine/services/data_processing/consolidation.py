"""Streaming multi-file standardisation and consolidation engine (Milestone E5)."""

from __future__ import annotations

import os
import time
import tracemalloc
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from workora_engine.core.config import LimitsConfig
from workora_engine.core.security import safe_rmtree_under_root
from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import (
    ExecutionId,
    ExecutionManifest,
    JobId,
    OutputArtifactRef,
    canonical_sha256,
)
from workora_engine.core.status import ExceptionSeverity, QualityStatus, ServiceCode
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.ingestion.models import IngestionOptions
from workora_engine.ingestion.readers.csv_reader import iter_csv_chunks
from workora_engine.ingestion.readers.excel_reader import iter_excel_sheet_rows
from workora_engine.schema.models import MappingOutcome
from workora_engine.services.data_processing.models import (
    ConsolidationConfig,
    ConsolidationResult,
    ConsolidationSource,
    FieldLineageEntry,
    FieldStandardisationConfig,
    OutputFormat,
    ProcessingMode,
    RecordIssue,
    RuleErrorMode,
    TransformationExecutionSummary,
    UnmappedColumnPolicy,
)
from workora_engine.services.data_processing.rules import (
    apply_transformation_rule,
    validate_transformation_rules,
)
from workora_engine.services.data_processing.standardisation import standardise_field_value
from workora_engine.services.data_processing.writers import (
    StreamingCsvWriter,
    StreamingXlsxWriter,
    WrittenFileStats,
    write_json_file,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant_local import require_isolated_local_storage

_logger = get_logger("services.data_processing.consolidation")
_ISSUE_HEADERS: tuple[str, ...] = (
    "source_file_id",
    "source_worksheet",
    "source_row_number",
    "field",
    "original_value",
    "transformation_attempted",
    "error_code",
    "severity",
    "explanation",
    "recommended_action",
)


def _validate_consolidation_config(config: ConsolidationConfig) -> None:
    if not config.canonical_column_order:
        raise ProcessingError(
            "canonical_column_order must not be empty.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if len(set(config.canonical_column_order)) != len(config.canonical_column_order):
        raise ProcessingError(
            "canonical_column_order must not contain duplicate column names.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not (0.0 <= config.max_rejection_rate_percent <= 100.0):
        raise ProcessingError(
            "max_rejection_rate_percent must be between 0.0 and 100.0.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not config.output_formats:
        raise ProcessingError(
            "output_formats must contain at least one format.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if OutputFormat.PARQUET in config.output_formats:
        raise ProcessingError(
            "Parquet output requires optional 'pyarrow' or 'polars' dependency, which is not "
            "installed in this build. Use CSV (or XLSX within Excel row limits).",
            code=ErrorCode.CONFIGURATION_ERROR,
            customer_message="Parquet output is not enabled in this environment. Use CSV or XLSX.",
        )
    if config.csv_chunk_size_rows <= 0 or config.execution_timeout_seconds <= 0:
        raise ProcessingError(
            "Chunk size and timeout must be positive.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.max_temp_storage_bytes <= 0:
        raise ProcessingError(
            "max_temp_storage_bytes must be positive.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    known = set(config.canonical_column_order) | set(config.field_configs.keys())
    for rule in config.transformation_rules:
        known.add(rule.output_field)
    validate_transformation_rules(config.transformation_rules, known_fields=frozenset(known))


def _iter_source_rows(
    source: ConsolidationSource,
    *,
    path: Path,
    limits: LimitsConfig,
    chunk_size: int,
    ingestion_options: IngestionOptions | None,
    deadline: float,
) -> Iterator[list[str]]:
    fmt = source.file_metadata.detected_format
    if fmt == "csv":
        if source.file_metadata.csv_metadata is None:
            raise InputError(
                "Missing csv_metadata for CSV source.",
                code=ErrorCode.CORRUPTED_FILE,
            )
        for chunk in iter_csv_chunks(
            path,
            encoding=source.file_metadata.csv_metadata.encoding,
            delimiter=source.file_metadata.csv_metadata.delimiter,
            chunk_size=chunk_size,
            skip_empty_rows=True,
        ):
            yield from chunk
        return
    if fmt in {"xlsx", "xlsm"}:
        ws_name = source.worksheet_name or source.schema.worksheet_name
        if ws_name is None:
            raise InputError(
                "Missing worksheet_name for Excel consolidation source.",
                code=ErrorCode.EXCEL_PARSE_ERROR,
            )
        yield from iter_excel_sheet_rows(
            path,
            sheet_name=ws_name,
            limits=limits,
            options=ingestion_options,
            deadline_monotonic=deadline,
        )
        return
    raise InputError(
        f"Unsupported source format for consolidation: {fmt}",
        code=ErrorCode.UNSUPPORTED_FORMAT,
    )


def _compute_idempotency_key(
    sources: Sequence[ConsolidationSource],
    config: ConsolidationConfig,
) -> str:
    source_tuples = sorted(
        (
            s.priority,
            s.file_metadata.sha256 or "",
            s.worksheet_name or s.schema.worksheet_name or "",
            s.schema.fingerprint,
        )
        for s in sources
    )
    source_keys = [
        {
            "priority": p,
            "sha256": sha,
            "worksheet": ws,
            "schema_fp": fp,
        }
        for p, sha, ws, fp in source_tuples
    ]
    return canonical_sha256(
        {
            "config_fingerprint": config.config_fingerprint(),
            "pipeline_version": config.pipeline_version,
            "sources": source_keys,
        }
    )


def _publish_staged_file(
    staging_path: Path,
    dest_path: Path,
    *,
    storage_root: Path,
    artifact_id: str,
    fmt: str,
    stats: WrittenFileStats,
) -> OutputArtifactRef:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_path.parent, 0o700)
    os.replace(staging_path, dest_path)
    os.chmod(dest_path, 0o600)
    storage_key = dest_path.relative_to(storage_root).as_posix()
    return OutputArtifactRef(
        artifact_id=artifact_id,
        storage_key=storage_key,
        format=fmt,
        size_bytes=stats.size_bytes,
        sha256=stats.sha256,
        record_count=stats.data_row_count if fmt in {"csv", "xlsx"} else None,
    )


def _make_empty_duplicate_result(
    *,
    job_id: JobId,
    execution_id: ExecutionId,
    idem_key: str,
    config: ConsolidationConfig,
    source_count: int,
    source_hashes: tuple[str, ...],
) -> ConsolidationResult:
    manifest = ExecutionManifest(
        job_id=job_id,
        execution_id=execution_id,
        service_code=ServiceCode.DATA_PROCESSING,
        pipeline_version=config.pipeline_version,
        config_version=config.config_version,
        config_fingerprint=config.config_fingerprint(),
        source_file_hashes=source_hashes,
        output_artifacts=(),
        record_counts={
            "accepted": 0,
            "input": 0,
            "output": 0,
            "rejected": 0,
            "warning": 0,
        },
        quality_status=QualityStatus.PASS,
    )
    return ConsolidationResult(
        job_id=job_id,
        execution_id=execution_id,
        idempotency_fingerprint=idem_key,
        config_version=config.config_version,
        config_fingerprint=config.config_fingerprint(),
        pipeline_version=config.pipeline_version,
        input_file_count=source_count,
        input_record_count=0,
        accepted_record_count=0,
        warning_record_count=0,
        rejected_record_count=0,
        output_record_count=0,
        unmapped_columns_retained=(),
        output_artifacts=(),
        manifest=manifest,
        quality_status=QualityStatus.PASS,
        transformation_summaries=(),
        field_lineage=(),
        duration_ms=0,
        peak_memory_bytes=0,
        reconciliation_ok=True,
        skipped_duplicate_execution=True,
        warnings=("Duplicate execution prevented by matching idempotency fingerprint.",),
    )


def consolidate_datasets(
    sources: Sequence[ConsolidationSource],
    config: ConsolidationConfig,
    *,
    limits: LimitsConfig,
    storage: LocalStorageBackend,
    job_id: JobId | None = None,
    execution_id: ExecutionId | None = None,
    ingestion_options: IngestionOptions | None = None,
    cancellation_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int, int, int], None] | None = None,
    completed_fingerprints: set[str] | None = None,
) -> ConsolidationResult:
    """Standardise and consolidate multiple validated datasets with atomic publication."""
    storage_root = require_isolated_local_storage(storage, label="consolidation")
    if not sources:
        raise InputError(
            "Consolidation requires at least one source dataset.",
            code=ErrorCode.EMPTY_FILE,
            customer_message="No datasets were provided for consolidation.",
        )
    _validate_consolidation_config(config)

    resolved_job_id = job_id if job_id is not None else JobId.generate()
    resolved_exec_id = execution_id if execution_id is not None else ExecutionId.generate()
    cfg_fp = config.config_fingerprint()
    ctx = LogContext(
        component="data_processing.consolidation",
        job_id=resolved_job_id.value,
        execution_id=resolved_exec_id.value,
        stage="consolidation",
    )

    # Sort deterministically by priority, source SHA-256, worksheet, and display name.
    ordered_sources = sorted(
        sources,
        key=lambda s: (
            s.priority,
            s.file_metadata.sha256 or "",
            s.worksheet_name or s.schema.worksheet_name or "",
            s.file_metadata.original_filename,
        ),
    )
    source_hashes = tuple(
        sorted({s.file_metadata.sha256 for s in ordered_sources if s.file_metadata.sha256})
    )
    idem_key = _compute_idempotency_key(ordered_sources, config)

    if (
        config.enforce_idempotency
        and completed_fingerprints is not None
        and idem_key in completed_fingerprints
    ):
        _logger.info(
            "Skipping duplicate consolidation execution",
            extra=ctx.to_extra(idempotency_fingerprint=idem_key),
        )
        return _make_empty_duplicate_result(
            job_id=resolved_job_id,
            execution_id=resolved_exec_id,
            idem_key=idem_key,
            config=config,
            source_count=len(ordered_sources),
            source_hashes=source_hashes,
        )

    # Pre-flight mapping approval gate & unmapped-column policy checks.
    unmapped_all: list[str] = []
    source_col_maps: list[tuple[dict[str, int], dict[str, int], list[FieldLineageEntry]]] = []
    for src in ordered_sources:
        rep = src.mapping_report
        if rep.conflicts:
            raise DataError(
                f"Unresolved mapping conflicts in '{rep.source_file}': {'; '.join(rep.conflicts)}",
                code=ErrorCode.MAPPING_CONFLICT,
                customer_message="Column mapping conflicts must be resolved before consolidation.",
            )
        if rep.required_fields_unmapped:
            raise DataError(
                f"Required fields unmapped in '{rep.source_file}': "
                f"{', '.join(rep.required_fields_unmapped)}",
                code=ErrorCode.REQUIRED_FIELD_UNMAPPED,
                customer_message="Mandatory columns are not mapped to approved fields.",
            )
        if rep.review_required:
            raise DataError(
                f"Unapproved REVIEW_REQUIRED mappings remain in '{rep.source_file}'.",
                code=ErrorCode.SCHEMA_INCOMPATIBLE,
                customer_message="All pending column mapping reviews must be approved first.",
            )
        if src.file_metadata.storage_key is None:
            raise InputError(
                f"Source '{src.file_metadata.original_filename}' has no staged storage_key.",
                code=ErrorCode.FILE_NOT_FOUND,
                customer_message="A source input file is missing from processing storage.",
            )

        approved_map: dict[str, int] = {}
        unmapped_map: dict[str, int] = {}
        lineage_entries: list[FieldLineageEntry] = []
        col_pos_by_orig = {c.original_name: c.position - 1 for c in src.schema.columns}

        for mapping in rep.mappings:
            idx = col_pos_by_orig.get(mapping.original_column)
            if idx is None:
                continue
            rules_for_col: tuple[str, ...] = ()
            if (
                mapping.proposed_canonical_field is not None
                and mapping.outcome is MappingOutcome.AUTO_APPROVED
            ):
                approved_map[mapping.proposed_canonical_field] = idx
                if mapping.proposed_canonical_field not in config.canonical_column_order:
                    raise ProcessingError(
                        f"Approved canonical field '{mapping.proposed_canonical_field}' is not "
                        "included in canonical_column_order (refusing silent column drop).",
                        code=ErrorCode.CONFIGURATION_ERROR,
                    )
                rules_for_col = tuple(
                    r.rule_id
                    for r in config.transformation_rules
                    if r.input_field == mapping.proposed_canonical_field
                )
            else:
                if config.unmapped_policy is UnmappedColumnPolicy.REJECT:
                    raise DataError(
                        f"Unmapped column '{mapping.original_column}' rejected by policy.",
                        code=ErrorCode.SCHEMA_INCOMPATIBLE,
                        customer_message=(
                            f"Unmapped column '{mapping.original_column}' is not permitted."
                        ),
                    )
                if config.unmapped_policy is UnmappedColumnPolicy.REVIEW_REQUIRED:
                    raise DataError(
                        f"Unmapped column '{mapping.original_column}' requires review.",
                        code=ErrorCode.SCHEMA_INCOMPATIBLE,
                        customer_message="Unmapped columns require operator review before running.",
                    )
                unmapped_map[mapping.normalised_column] = idx
                if mapping.normalised_column not in unmapped_all:
                    unmapped_all.append(mapping.normalised_column)
            lineage_entries.append(
                FieldLineageEntry(
                    source_file_id=src.file_metadata.file_id.value,
                    source_worksheet=src.worksheet_name or src.schema.worksheet_name,
                    source_column=mapping.original_column,
                    normalised_column=mapping.normalised_column,
                    canonical_field=(
                        mapping.proposed_canonical_field
                        if mapping.outcome is MappingOutcome.AUTO_APPROVED
                        else None
                    ),
                    mapping_method=mapping.method.value,
                    rules_applied=rules_for_col,
                )
            )
        source_col_maps.append((approved_map, unmapped_map, lineage_entries))

    # Build deterministic output column order.
    unmapped_sorted = tuple(sorted(unmapped_all))
    derived_fields = [
        r.output_field
        for r in config.transformation_rules
        if r.output_field not in config.canonical_column_order
    ]
    extra_unmapped_cols = (
        tuple(f"_unmapped_{name}" for name in unmapped_sorted)
        if config.unmapped_policy is UnmappedColumnPolicy.INCLUDE_WITH_PREFIX
        else ()
    )
    lineage_cols: tuple[str, ...] = ()
    if config.include_lineage_columns:
        lineage_cols = (
            "_source_file_id",
            "_source_worksheet",
            "_source_row_number",
            "_execution_id",
        )
        if config.include_source_filename_in_output:
            lineage_cols = (*lineage_cols, "_source_filename")

    output_headers = (
        *config.canonical_column_order,
        *dict.fromkeys(derived_fields),
        *extra_unmapped_cols,
        *lineage_cols,
    )
    numeric_cols = frozenset(
        name
        for name, fcfg in config.field_configs.items()
        if fcfg.target_type.value in {"INTEGER", "DECIMAL", "CURRENCY", "PERCENTAGE"}
    )

    staging_dir = (
        storage_root / "tmp" / resolved_job_id.value / resolved_exec_id.value / "staging"
    )
    output_dir = storage_root / "outputs" / resolved_job_id.value / resolved_exec_id.value
    staging_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(staging_dir, 0o700)

    start_time = time.monotonic()
    deadline = start_time + config.execution_timeout_seconds
    owns_trace = not tracemalloc.is_tracing()
    if owns_trace:
        tracemalloc.start()

    csv_writer: StreamingCsvWriter | None = None
    xlsx_writer: StreamingXlsxWriter | None = None
    rejected_writer: StreamingCsvWriter | None = None
    warning_writer: StreamingCsvWriter | None = None
    unmapped_writer: StreamingCsvWriter | None = None
    published_successfully = False

    input_count = 0
    accepted_count = 0
    warning_count = 0
    rejected_count = 0
    output_count = 0
    rule_stats: dict[str, list[int]] = {
        r.rule_id: [0, 0, 0, 0] for r in config.transformation_rules
    }
    field_lineage_all: list[FieldLineageEntry] = []
    run_warnings: list[str] = []
    recommended_formats: list[str] = []

    try:
        if OutputFormat.CSV in config.output_formats:
            csv_writer = StreamingCsvWriter(
                staging_dir / "consolidated.csv",
                output_headers,
                numeric_columns=numeric_cols,
                sanitize_formulas=config.sanitize_formula_injection,
                max_bytes=config.max_temp_storage_bytes,
            )
        if OutputFormat.XLSX in config.output_formats:
            xlsx_writer = StreamingXlsxWriter(
                staging_dir / "consolidated.xlsx",
                output_headers,
                numeric_columns=numeric_cols,
                sanitize_formulas=config.sanitize_formula_injection,
                max_rows=config.excel_max_rows,
            )
        rejected_writer = StreamingCsvWriter(
            staging_dir / "rejected_records.csv",
            _ISSUE_HEADERS,
            sanitize_formulas=config.sanitize_formula_injection,
            max_bytes=config.max_temp_storage_bytes,
        )
        warning_writer = StreamingCsvWriter(
            staging_dir / "warning_records.csv",
            _ISSUE_HEADERS,
            sanitize_formulas=config.sanitize_formula_injection,
            max_bytes=config.max_temp_storage_bytes,
        )
        if unmapped_sorted and config.unmapped_policy is UnmappedColumnPolicy.RETAIN_SEPARATE:
            unmapped_writer = StreamingCsvWriter(
                staging_dir / "unmapped_columns.csv",
                ("_source_file_id", "_source_worksheet", "_source_row_number", *unmapped_sorted),
                sanitize_formulas=config.sanitize_formula_injection,
                max_bytes=config.max_temp_storage_bytes,
            )

        total_sources = len(ordered_sources)
        for src_idx, (src, (approved_map, unmapped_map, lin_entries)) in enumerate(
            zip(ordered_sources, source_col_maps, strict=True), start=1
        ):
            field_lineage_all.extend(lin_entries)
            storage_key = src.file_metadata.storage_key
            if storage_key is None:
                raise InputError("Missing storage_key.", code=ErrorCode.FILE_NOT_FOUND)
            src_path = storage.resolve_internal_path(storage_key)

            if config.verify_source_hashes and src.file_metadata.sha256 is not None:
                actual_sha, _ = compute_sha256_file(src_path)
                if actual_sha != src.file_metadata.sha256:
                    raise InputError(
                        f"Source file '{src.file_metadata.original_filename}' SHA-256 changed "
                        "since ingestion.",
                        code=ErrorCode.CORRUPTED_FILE,
                        customer_message="An input file changed unexpectedly during processing.",
                    )

            row_iter = _iter_source_rows(
                src,
                path=src_path,
                limits=limits,
                chunk_size=config.csv_chunk_size_rows,
                ingestion_options=ingestion_options,
                deadline=deadline,
            )
            # Consume header row (validated during E3/E4).
            next(row_iter, None)
            ws_label = src.worksheet_name or src.schema.worksheet_name or ""

            for row_num, raw_row in enumerate(row_iter, start=2):
                if time.monotonic() > deadline:
                    raise ProcessingError(
                        "Consolidation exceeded execution timeout.",
                        code=ErrorCode.TIMEOUT_ERROR,
                        customer_message="Processing exceeded the configured time limit.",
                    )
                if cancellation_check is not None and cancellation_check():
                    raise InfrastructureError(
                        "Consolidation cancelled by caller.",
                        code=ErrorCode.PROCESS_INTERRUPTED,
                        customer_message="Processing was cancelled before completion.",
                    )

                input_count += 1
                record: dict[str, str] = {}
                row_issues: list[RecordIssue] = []
                row_rejected = False
                row_warned = False

                # 1. Align and standardise canonical fields.
                for col_name in config.canonical_column_order:
                    col_idx = approved_map.get(col_name)
                    raw_val = (
                        raw_row[col_idx] if col_idx is not None and col_idx < len(raw_row) else ""
                    )
                    fcfg = config.field_configs.get(
                        col_name,
                        FieldStandardisationConfig(field_name=col_name),
                    )
                    std_out = standardise_field_value(
                        raw_val,
                        fcfg,
                        null_output_value=config.null_output_value,
                    )
                    if not std_out.ok:
                        issue_val = raw_val if config.expose_original_values_in_reports else None
                        issue = RecordIssue(
                            source_file_id=src.file_metadata.file_id.value,
                            source_worksheet=ws_label,
                            source_row_number=row_num,
                            field=col_name,
                            original_value=issue_val,
                            transformation_attempted=f"standardise:{fcfg.target_type.value}",
                            error_code=std_out.error_code or ErrorCode.UNEXPECTED_DATA_TYPE,
                            severity=ExceptionSeverity.ERROR,
                            explanation=std_out.explanation,
                            recommended_action=std_out.recommended_action,
                        )
                        row_issues.append(issue)
                        row_rejected = True
                        record[col_name] = config.null_output_value
                        if config.mode is ProcessingMode.STRICT:
                            raise DataError(
                                f"Strict mode halted at row {row_num} field '{col_name}': "
                                f"{std_out.explanation}",
                                code=issue.error_code,
                                customer_message=(
                                    "Strict mode halted processing due to an invalid record value."
                                ),
                            )
                    else:
                        record[col_name] = std_out.value
                        if std_out.is_warning:
                            row_warned = True
                            row_issues.append(
                                RecordIssue(
                                    source_file_id=src.file_metadata.file_id.value,
                                    source_worksheet=ws_label,
                                    source_row_number=row_num,
                                    field=col_name,
                                    original_value=(
                                        raw_val
                                        if config.expose_original_values_in_reports
                                        else None
                                    ),
                                    transformation_attempted=(
                                        f"standardise:{fcfg.target_type.value}"
                                    ),
                                    error_code=ErrorCode.UNEXPECTED_DATA_TYPE,
                                    severity=ExceptionSeverity.WARNING,
                                    explanation=std_out.explanation,
                                    recommended_action=std_out.recommended_action,
                                )
                            )

                # 2. Apply declarative transformation rules in order.
                for rule in config.transformation_rules:
                    counters = rule_stats[rule.rule_id]
                    counters[0] += 1
                    r_out = apply_transformation_rule(
                        rule,
                        record,
                        config.field_configs,
                        null_output_value=config.null_output_value,
                    )
                    if r_out.ok:
                        record[r_out.output_field] = r_out.value
                        if r_out.changed:
                            counters[1] += 1
                        if r_out.is_warning:
                            counters[2] += 1
                            row_warned = True
                            row_issues.append(
                                RecordIssue(
                                    source_file_id=src.file_metadata.file_id.value,
                                    source_worksheet=ws_label,
                                    source_row_number=row_num,
                                    field=rule.input_field,
                                    original_value=(
                                        record.get(rule.input_field)
                                        if config.expose_original_values_in_reports
                                        else None
                                    ),
                                    transformation_attempted=rule.rule_id,
                                    error_code=r_out.error_code or ErrorCode.TRANSFORMATION_ERROR,
                                    severity=ExceptionSeverity.WARNING,
                                    explanation=r_out.explanation,
                                    recommended_action=r_out.recommended_action,
                                )
                            )
                    else:
                        if rule.error_mode is RuleErrorMode.FAIL_JOB or (
                            config.mode is ProcessingMode.STRICT
                        ):
                            counters[3] += 1
                            raise DataError(
                                f"Rule '{rule.rule_id}' failed at row {row_num}: "
                                f"{r_out.explanation}",
                                code=r_out.error_code or ErrorCode.TRANSFORMATION_ERROR,
                                customer_message=(
                                    f"Transformation rule '{rule.rule_id}' failed validation."
                                ),
                            )
                        if rule.error_mode is RuleErrorMode.WARN_KEEP_ORIGINAL:
                            counters[2] += 1
                            row_warned = True
                            row_issues.append(
                                RecordIssue(
                                    source_file_id=src.file_metadata.file_id.value,
                                    source_worksheet=ws_label,
                                    source_row_number=row_num,
                                    field=rule.input_field,
                                    original_value=(
                                        record.get(rule.input_field)
                                        if config.expose_original_values_in_reports
                                        else None
                                    ),
                                    transformation_attempted=rule.rule_id,
                                    error_code=r_out.error_code or ErrorCode.TRANSFORMATION_ERROR,
                                    severity=ExceptionSeverity.WARNING,
                                    explanation=r_out.explanation,
                                    recommended_action=r_out.recommended_action,
                                )
                            )
                        else:
                            counters[3] += 1
                            row_rejected = True
                            row_issues.append(
                                RecordIssue(
                                    source_file_id=src.file_metadata.file_id.value,
                                    source_worksheet=ws_label,
                                    source_row_number=row_num,
                                    field=rule.input_field,
                                    original_value=(
                                        record.get(rule.input_field)
                                        if config.expose_original_values_in_reports
                                        else None
                                    ),
                                    transformation_attempted=rule.rule_id,
                                    error_code=r_out.error_code or ErrorCode.TRANSFORMATION_ERROR,
                                    severity=ExceptionSeverity.ERROR,
                                    explanation=r_out.explanation,
                                    recommended_action=r_out.recommended_action,
                                )
                            )

                # 3. Route unmapped columns per configured policy.
                unmapped_vals = [
                    raw_row[unmapped_map[u]]
                    if u in unmapped_map and unmapped_map[u] < len(raw_row)
                    else config.null_output_value
                    for u in unmapped_sorted
                ]
                if unmapped_writer is not None and unmapped_vals:
                    unmapped_writer.write_row(
                        [src.file_metadata.file_id.value, ws_label, str(row_num), *unmapped_vals]
                    )

                # 4. Route issues and write accepted records.
                if row_rejected:
                    rejected_count += 1
                    for iss in row_issues:
                        target_w = (
                            rejected_writer
                            if iss.severity is not ExceptionSeverity.WARNING
                            else warning_writer
                        )
                        target_w.write_row(
                            [
                                iss.source_file_id,
                                iss.source_worksheet,
                                str(iss.source_row_number),
                                iss.field,
                                iss.original_value or "",
                                iss.transformation_attempted,
                                iss.error_code.value,
                                iss.severity.value,
                                iss.explanation,
                                iss.recommended_action,
                            ]
                        )
                else:
                    if row_warned:
                        warning_count += 1
                        for iss in row_issues:
                            warning_writer.write_row(
                                [
                                    iss.source_file_id,
                                    iss.source_worksheet,
                                    str(iss.source_row_number),
                                    iss.field,
                                    iss.original_value or "",
                                    iss.transformation_attempted,
                                    iss.error_code.value,
                                    iss.severity.value,
                                    iss.explanation,
                                    iss.recommended_action,
                                ]
                            )
                    else:
                        accepted_count += 1

                    out_row = [record.get(col, config.null_output_value) for col in (
                        *config.canonical_column_order,
                        *dict.fromkeys(derived_fields),
                    )]
                    if extra_unmapped_cols:
                        out_row.extend(unmapped_vals)
                    if config.include_lineage_columns:
                        out_row.extend(
                            [
                                src.file_metadata.file_id.value,
                                ws_label,
                                str(row_num),
                                resolved_exec_id.value,
                            ]
                        )
                        if config.include_source_filename_in_output:
                            out_row.append(src.file_metadata.original_filename)

                    if csv_writer is not None:
                        csv_writer.write_row(out_row)
                    if xlsx_writer is not None:
                        xlsx_writer.write_row(out_row)
                    output_count += 1

                if progress_callback is not None and input_count % 10_000 == 0:
                    progress_callback(src_idx, total_sources, input_count)

        # Record-count reconciliation invariant (zero silent record loss!).
        reconciled = (
            input_count == accepted_count + warning_count + rejected_count
            and output_count == accepted_count + warning_count
        )
        if not reconciled:
            raise ProcessingError(
                "Record-count reconciliation invariant failed.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                customer_message="Output verification failed record-count reconciliation.",
            )

        # Evaluate rejection threshold BEFORE publishing anything.
        rejection_rate = (rejected_count / input_count * 100.0) if input_count > 0 else 0.0
        if rejection_rate > config.max_rejection_rate_percent:
            msg = (
                f"Rejection rate {rejection_rate:.2f}% exceeds configured threshold "
                f"{config.max_rejection_rate_percent:.2f}%."
            )
            if config.halt_on_rejection_threshold:
                raise DataError(
                    msg,
                    code=ErrorCode.QUALITY_THRESHOLD_EXCEEDED,
                    customer_message=(
                        "Too many records failed validation; consolidated output was not published."
                    ),
                )
            run_warnings.append(msg)

        if (
            output_count >= config.excel_max_rows - 1
            and OutputFormat.XLSX not in config.output_formats
        ):
            recommended_formats.append("CSV")

        # Close and verify every staged file.
        staged_files: list[tuple[WrittenFileStats, str, str]] = []
        if csv_writer is not None:
            stats = csv_writer.close_and_verify()
            csv_writer = None
            staged_files.append((stats, "consolidated_csv", "csv"))
        if xlsx_writer is not None:
            stats = xlsx_writer.close_and_verify()
            xlsx_writer = None
            staged_files.append((stats, "consolidated_xlsx", "xlsx"))
        rej_stats = rejected_writer.close_and_verify()
        rejected_writer = None
        staged_files.append((rej_stats, "rejected_records", "csv"))
        warn_stats = warning_writer.close_and_verify()
        warning_writer = None
        staged_files.append((warn_stats, "warning_records", "csv"))
        if unmapped_writer is not None:
            unm_stats = unmapped_writer.close_and_verify()
            unmapped_writer = None
            staged_files.append((unm_stats, "unmapped_columns", "csv"))

        # Determine overall quality outcome honestly.
        if rejected_count > 0 and rejection_rate > config.max_rejection_rate_percent:
            quality = QualityStatus.REVIEW_REQUIRED
        elif rejected_count > 0 or warning_count > 0:
            quality = QualityStatus.PASS_WITH_WARNINGS
        else:
            quality = QualityStatus.PASS

        tx_summaries = tuple(
            TransformationExecutionSummary(
                rule_id=r.rule_id,
                operation=r.operation.value,
                input_field=r.input_field,
                output_field=r.output_field,
                invocations=rule_stats[r.rule_id][0],
                changed_count=rule_stats[r.rule_id][1],
                warning_count=rule_stats[r.rule_id][2],
                rejected_count=rule_stats[r.rule_id][3],
                status="OK" if rule_stats[r.rule_id][3] == 0 else "COMPLETED_WITH_ERRORS",
            )
            for r in config.transformation_rules
        )

        # Write report JSON artifacts inside staging.
        tx_stats = write_json_file(
            staging_dir / "transformation_summary.json",
            [t.to_dict() for t in tx_summaries],
        )
        staged_files.append((tx_stats, "transformation_summary", "json"))
        lin_stats = write_json_file(
            staging_dir / "lineage.json",
            [entry.to_dict() for entry in field_lineage_all],
        )
        staged_files.append((lin_stats, "source_lineage", "json"))
        qual_stats = write_json_file(
            staging_dir / "quality_summary.json",
            {
                "input_file_count": len(ordered_sources),
                "input_record_count": input_count,
                "accepted_record_count": accepted_count,
                "warning_record_count": warning_count,
                "rejected_record_count": rejected_count,
                "output_record_count": output_count,
                "rejection_rate_percent": round(rejection_rate, 4),
                "reconciliation_ok": reconciled,
                "quality_status": quality.value,
                "unmapped_columns_retained": list(unmapped_sorted),
                "warnings": run_warnings,
            },
        )
        staged_files.append((qual_stats, "quality_summary", "json"))

        # Atomically publish all verified artifacts into outputs/<job_id>/<exec_id>/.
        published_artifacts: list[OutputArtifactRef] = []
        for stats, art_id, fmt in staged_files:
            dest_name = stats.path.name
            ref = _publish_staged_file(
                stats.path,
                output_dir / dest_name,
                storage_root=storage_root,
                artifact_id=art_id,
                fmt=fmt,
                stats=stats,
            )
            published_artifacts.append(ref)

        manifest = ExecutionManifest(
            job_id=resolved_job_id,
            execution_id=resolved_exec_id,
            service_code=ServiceCode.DATA_PROCESSING,
            pipeline_version=config.pipeline_version,
            config_version=config.config_version,
            config_fingerprint=cfg_fp,
            source_file_hashes=source_hashes,
            output_artifacts=tuple(published_artifacts),
            record_counts={
                "accepted": accepted_count,
                "input": input_count,
                "output": output_count,
                "rejected": rejected_count,
                "warning": warning_count,
            },
            quality_status=quality,
            warnings_count=warning_count,
            exceptions_count=rejected_count,
        )
        manifest_stats = write_json_file(staging_dir / "manifest.json", manifest.to_dict())
        manifest_ref = _publish_staged_file(
            manifest_stats.path,
            output_dir / "manifest.json",
            storage_root=storage_root,
            artifact_id="execution_manifest",
            fmt="json",
            stats=manifest_stats,
        )
        published_artifacts.append(manifest_ref)
        published_successfully = True

        if completed_fingerprints is not None:
            completed_fingerprints.add(idem_key)

    except OSError as exc:
        raise InfrastructureError(
            f"Storage I/O failure during consolidation: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
            customer_message="A temporary storage error prevented consolidation from completing.",
            details={"os_errno": exc.errno},
        ) from exc
    finally:
        for writer in (csv_writer, xlsx_writer, rejected_writer, warning_writer, unmapped_writer):
            if writer is not None:
                writer.abort()
        if staging_dir.exists():
            safe_rmtree_under_root(storage_root, staging_dir)
        # Never leave partial outputs behind when publication did not succeed.
        if not published_successfully and output_dir.exists():
            safe_rmtree_under_root(storage_root, output_dir)

        peak_bytes: int | None = None
        if owns_trace:
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()

    duration_ms = int((time.monotonic() - start_time) * 1000)
    _logger.info(
        "Consolidation completed and published",
        extra=ctx.to_extra(
            input_records=input_count,
            output_records=output_count,
            rejected_records=rejected_count,
            quality_status=quality.value,
            duration_ms=duration_ms,
        ),
    )
    return ConsolidationResult(
        job_id=resolved_job_id,
        execution_id=resolved_exec_id,
        idempotency_fingerprint=idem_key,
        config_version=config.config_version,
        config_fingerprint=cfg_fp,
        pipeline_version=config.pipeline_version,
        input_file_count=len(ordered_sources),
        input_record_count=input_count,
        accepted_record_count=accepted_count,
        warning_record_count=warning_count,
        rejected_record_count=rejected_count,
        output_record_count=output_count,
        unmapped_columns_retained=unmapped_sorted,
        output_artifacts=tuple(published_artifacts),
        manifest=manifest,
        quality_status=quality,
        transformation_summaries=tx_summaries,
        field_lineage=tuple(field_lineage_all),
        duration_ms=duration_ms,
        peak_memory_bytes=peak_bytes,
        reconciliation_ok=True,
        recommended_delivery_formats=tuple(recommended_formats),
        warnings=tuple(run_warnings),
    )

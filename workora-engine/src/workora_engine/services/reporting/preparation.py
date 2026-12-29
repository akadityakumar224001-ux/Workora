"""Controlled analytical data preparation engine for RBI-2.

Reuses E5 `standardisation.py` and `StreamingCsvWriter` directly.
Enforces strict safety invariants:
- NEVER overwrites original input files.
- NEVER applies unapproved rules (`approved=False` rules are recorded as REJECTED).
- NEVER silently drops rows or columns without explicit plan authorization.
- NEVER guesses ambiguous dates, currencies, missing values, or outliers.
- NEVER executes Python, SQL, or spreadsheet formulas.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.models import ExecutionId, JobId, utc_now
from workora_engine.core.security import resolve_safe_path
from workora_engine.schema.models import InferredDataType
from workora_engine.schema.normalisation import normalise_headers
from workora_engine.services.data_processing.models import FieldStandardisationConfig
from workora_engine.services.data_processing.standardisation import (
    standardise_boolean,
    standardise_date,
    standardise_decimal,
    standardise_text,
)
from workora_engine.services.data_processing.writers import StreamingCsvWriter
from workora_engine.services.reporting.models import ReportingSourceRecord, SourceRecordChunk
from workora_engine.services.reporting.profiling_models import (
    DatasetProfilingReport,
    PreparationOperation,
    PreparationPlan,
    PreparationRule,
    PreparedDatasetId,
    PreparedDatasetRecord,
    RecommendationStatus,
    TransformationStepRecord,
)
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    assert_registry_context_match,
    require_verified_tenant_context,
)
from workora_engine.storage.tenant_local import TenantScopedStorageBackend

_ALLOWED_OPS = frozenset(PreparationOperation)


def _apply_cell_rule(raw: str, rule: PreparationRule) -> tuple[str, bool, bool, str | None, str]:
    """Return `(new_val, changed, ok, error_code_str, note)` using E5 standardisers."""
    op = rule.operation
    if op is PreparationOperation.TRIM_WHITESPACE:
        cfg = FieldStandardisationConfig(
            field_name=rule.column_name or "*",
            trim_text=True,
            normalise_whitespace=False,
            unicode_form="NFC",
        )
        out = standardise_text(raw, cfg)
        return out.value, out.changed, out.ok, (
            out.error_code.value if out.error_code else None
        ), out.explanation

    if op is PreparationOperation.NORMALISE_WHITESPACE:
        cfg = FieldStandardisationConfig(
            field_name=rule.column_name or "*",
            trim_text=True,
            normalise_whitespace=True,
            unicode_form="NFKC",
        )
        out = standardise_text(raw, cfg)
        return out.value, out.changed, out.ok, (
            out.error_code.value if out.error_code else None
        ), out.explanation

    if op is PreparationOperation.CASE_NORMALISE:
        cfg = FieldStandardisationConfig(
            field_name=rule.column_name or "*",
            trim_text=True,
            case_mode=rule.case_mode,
        )
        out = standardise_text(raw, cfg)
        return out.value, out.changed, out.ok, (
            out.error_code.value if out.error_code else None
        ), out.explanation

    if op is PreparationOperation.NORMALISE_NULL_TOKENS:
        if raw.strip().casefold() in {t.strip().casefold() for t in rule.null_tokens}:
            return "", raw != "", True, None, "null_token_normalised"
        return raw, False, True, None, ""

    if op is PreparationOperation.STANDARDISE_DATE:
        if not raw.strip() or raw.strip().casefold() in {
            t.strip().casefold() for t in rule.null_tokens
        }:
            return raw, False, True, None, ""
        cfg = FieldStandardisationConfig(
            field_name=rule.column_name or "*",
            target_type=InferredDataType.DATE,
            input_date_formats=rule.input_date_formats,
            output_date_format=rule.output_date_format,
            null_tokens=rule.null_tokens,
        )
        out = standardise_date(raw, cfg)
        return out.value, out.changed, out.ok, (
            out.error_code.value if out.error_code else None
        ), out.explanation

    if op is PreparationOperation.STANDARDISE_NUMERIC:
        if not raw.strip() or raw.strip().casefold() in {
            t.strip().casefold() for t in rule.null_tokens
        }:
            return raw, False, True, None, ""
        cfg = FieldStandardisationConfig(
            field_name=rule.column_name or "*",
            target_type=InferredDataType.DECIMAL,
            decimal_separator=rule.decimal_separator,
            thousands_separator=rule.thousands_separator,
            rounding_mode=rule.rounding_mode,
            decimal_places=rule.decimal_places,
            null_tokens=rule.null_tokens,
        )
        out = standardise_decimal(raw, cfg)
        return out.value, out.changed, out.ok, (
            out.error_code.value if out.error_code else None
        ), out.explanation

    if op is PreparationOperation.STANDARDISE_BOOLEAN:
        if not raw.strip():
            return "", False, True, None, ""
        out = standardise_boolean(raw)
        return out.value, out.changed, out.ok, (
            out.error_code.value if out.error_code else None
        ), out.explanation

    if op is PreparationOperation.MAP_CATEGORIES:
        cmap = {k.strip().casefold(): v for k, v in rule.category_mapping}
        key = raw.strip().casefold()
        if key in cmap:
            mapped = cmap[key]
            return mapped, mapped != raw, True, None, ""
        return raw, False, True, None, ""

    return raw, False, True, None, ""


def prepare_dataset(
    *,
    source: ReportingSourceRecord,
    profile: DatasetProfilingReport,
    plan: PreparationPlan,
    open_chunks: Callable[[], Iterator[SourceRecordChunk]],
    storage: TenantScopedStorageBackend,
    job_id: JobId,
    execution_id: ExecutionId,
    tenant_context: TenantExecutionContext,
    max_output_bytes: int = 512 * 1024 * 1024,
) -> PreparedDatasetRecord:
    """Apply ONLY approved declarative preparation rules into a NEW immutable CSV artifact.

    Unconditionally requires a verified `TenantExecutionContext` and matching
    `TenantScopedStorageBackend` (no caller-controlled operator-mode bypass).
    """
    if not source.sha256:
        raise SecurityError(
            "Cannot prepare source without verified SHA-256 checksum.",
            code=ErrorCode.SOURCE_INTEGRITY_FAILED,
        )
    ctx = require_verified_tenant_context(tenant_context)
    if not isinstance(storage, TenantScopedStorageBackend):
        raise SecurityError(
            "TenantScopedStorageBackend is strictly required for dataset preparation.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    assert_registry_context_match(storage.context, ctx, label="prepare_dataset")
    if storage.root_dir.is_symlink() or storage.tenant_root_dir.is_symlink():
        raise SecurityError(
            "Storage root must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )

    prepared_id = PreparedDatasetId.generate()
    original_columns = tuple(c.original_name for c in profile.columns)
    blank_col_set = {c.original_name for c in profile.columns if c.is_completely_blank}

    approved_rules: list[PreparationRule] = []
    step_stats: dict[str, dict[str, Any]] = {}
    steps_final: list[TransformationStepRecord] = []

    # Separate approved vs unapproved rules upfront (unapproved NEVER run!).
    for rule in plan.rules:
        if rule.operation not in _ALLOWED_OPS:
            raise ProcessingError(
                f"Unsupported preparation operation: {rule.operation!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not rule.approved:
            steps_final.append(
                TransformationStepRecord(
                    rule_id=rule.rule_id,
                    operation=rule.operation,
                    column_name=rule.column_name,
                    status=RecommendationStatus.REJECTED,
                    approved_by=None,
                    cells_changed=0,
                    cells_failed=0,
                    rows_removed=0,
                    columns_removed=0,
                    note="Skipped because rule.approved is False.",
                )
            )
            continue
        if (
            rule.operation is PreparationOperation.REMOVE_BLANK_ROWS
            and not plan.allow_remove_blank_rows
        ):
            steps_final.append(
                TransformationStepRecord(
                    rule_id=rule.rule_id,
                    operation=rule.operation,
                    column_name=None,
                    status=RecommendationStatus.REJECTED,
                    approved_by=rule.approved_by,
                    cells_changed=0,
                    cells_failed=0,
                    rows_removed=0,
                    columns_removed=0,
                    note="Skipped because plan.allow_remove_blank_rows is False.",
                )
            )
            continue
        if (
            rule.operation is PreparationOperation.REMOVE_BLANK_COLUMNS
            and not plan.allow_remove_blank_columns
        ):
            steps_final.append(
                TransformationStepRecord(
                    rule_id=rule.rule_id,
                    operation=rule.operation,
                    column_name=rule.column_name,
                    status=RecommendationStatus.REJECTED,
                    approved_by=rule.approved_by,
                    cells_changed=0,
                    cells_failed=0,
                    rows_removed=0,
                    columns_removed=0,
                    note="Skipped because plan.allow_remove_blank_columns is False.",
                )
            )
            continue
        approved_rules.append(rule)
        step_stats[rule.rule_id] = {
            "changed": 0,
            "failed": 0,
            "rows_removed": 0,
            "cols_removed": 0,
            "note": "",
        }

    # Determine output column plan (never drop columns without explicit authorization).
    drop_blank_cols = any(
        r.operation is PreparationOperation.REMOVE_BLANK_COLUMNS for r in approved_rules
    )
    removed_cols = tuple(c for c in original_columns if drop_blank_cols and c in blank_col_set)
    kept_orig_cols = [c for c in original_columns if c not in removed_cols]
    col_rename: dict[str, str] = {}
    for r in approved_rules:
        if r.operation is PreparationOperation.APPLY_COLUMN_MAPPING:
            for src_col, tgt_col in r.column_mapping:
                if src_col in kept_orig_cols and tgt_col.strip():
                    col_rename[src_col] = tgt_col.strip()
                    step_stats[r.rule_id]["changed"] += 1
        elif r.operation is PreparationOperation.REMOVE_BLANK_COLUMNS:
            step_stats[r.rule_id]["cols_removed"] = len(removed_cols)

    mapped_headers = [col_rename.get(c, c) for c in kept_orig_cols]
    if any(r.operation is PreparationOperation.NORMALISE_HEADERS for r in approved_rules):
        norm_cols, _d, _c = normalise_headers(mapped_headers)
        prepared_columns = tuple(nc.normalised_name for nc in norm_cols)
        for r in approved_rules:
            if r.operation is PreparationOperation.NORMALISE_HEADERS:
                step_stats[r.rule_id]["changed"] = sum(
                    1
                    for before, after in zip(mapped_headers, prepared_columns, strict=True)
                    if before != after
                )
    else:
        prepared_columns = tuple(mapped_headers)

    remove_blank_rows = any(
        r.operation is PreparationOperation.REMOVE_BLANK_ROWS for r in approved_rules
    )
    cell_rules = [
        r
        for r in approved_rules
        if r.operation
        not in {
            PreparationOperation.REMOVE_BLANK_ROWS,
            PreparationOperation.REMOVE_BLANK_COLUMNS,
            PreparationOperation.NORMALISE_HEADERS,
            PreparationOperation.APPLY_COLUMN_MAPPING,
        }
    ]
    numeric_out_cols = frozenset(
        prepared_columns[idx]
        for idx, orig in enumerate(kept_orig_cols)
        if any(
            r.operation is PreparationOperation.STANDARDISE_NUMERIC
            and (r.column_name is None or r.column_name == orig)
            for r in cell_rules
        )
    )

    inner_key = f"prepared/{job_id.value}/{prepared_id.value}.csv"
    output_key = f"tenants/{ctx.tenant_id}/{inner_key}"
    prepared_dir = storage.tenant_root_dir / "prepared"
    if prepared_dir.is_symlink():
        raise SecurityError(
            "Prepared output directory must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    target_path = resolve_safe_path(storage.tenant_root_dir, inner_key)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target_path.parent, 0o700)

    tmp_path: Path | None = None
    row_before = 0
    row_after = 0
    removed_rows = 0
    exceptions_out: list[dict[str, Any]] = []
    max_exc_samples = 200

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=target_path.parent,
            prefix=".rbiprep_",
            suffix=".csv",
            delete=False,
        ) as probe_fh:
            tmp_path = Path(probe_fh.name)
        writer = StreamingCsvWriter(
            tmp_path,
            prepared_columns,
            numeric_columns=numeric_out_cols,
            sanitize_formulas=True,
            max_bytes=max_output_bytes,
        )
        try:
            for chunk in open_chunks():
                for row_num, row in zip(chunk.row_numbers, chunk.rows, strict=True):
                    row_before += 1
                    raw_kept = [
                        "" if row.get(orig) is None else str(row.get(orig))
                        for orig in kept_orig_cols
                    ]
                    if remove_blank_rows and all(v.strip() == "" for v in raw_kept):
                        removed_rows += 1
                        continue
                    out_row: list[str] = []
                    for orig, val in zip(kept_orig_cols, raw_kept, strict=True):
                        cur = val
                        for rule in cell_rules:
                            if rule.column_name is not None and rule.column_name != orig:
                                continue
                            new_val, changed, ok, err_code, note = _apply_cell_rule(cur, rule)
                            if ok:
                                if changed:
                                    step_stats[rule.rule_id]["changed"] += 1
                                cur = new_val
                            else:
                                step_stats[rule.rule_id]["failed"] += 1
                                if len(exceptions_out) < max_exc_samples:
                                    exceptions_out.append(
                                        {
                                            "row_number": row_num,
                                            "column": orig,
                                            "rule_id": rule.rule_id,
                                            "error_code": err_code,
                                            "explanation": note,
                                        }
                                    )
                        out_row.append(cur)
                    writer.write_row(out_row)
                    row_after += 1
            stats = writer.close_and_verify()
        except Exception:
            writer.abort()
            raise

        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target_path)
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise InfrastructureError(
            f"Failed to write prepared dataset: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
            details={"os_errno": exc.errno},
        ) from exc
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    for r in approved_rules:
        st = step_stats[r.rule_id]
        if r.operation is PreparationOperation.REMOVE_BLANK_ROWS:
            st["rows_removed"] = removed_rows
        steps_final.append(
            TransformationStepRecord(
                rule_id=r.rule_id,
                operation=r.operation,
                column_name=r.column_name,
                status=RecommendationStatus.APPLIED,
                approved_by=r.approved_by,
                cells_changed=int(st["changed"]),
                cells_failed=int(st["failed"]),
                rows_removed=int(st["rows_removed"]),
                columns_removed=int(st["cols_removed"]),
                note=str(st["note"]),
            )
        )

    return PreparedDatasetRecord(
        prepared_id=prepared_id,
        execution_id=execution_id,
        job_id=job_id,
        source_id=source.source_id,
        dataset_id=source.dataset_id,
        source_sha256=source.sha256,
        profile_id=profile.profile_id,
        profiling_config_version=profile.config_version,
        plan_id=plan.plan_id,
        plan_fingerprint=plan.config_fingerprint(),
        original_columns=original_columns,
        prepared_columns=prepared_columns,
        row_count_before=row_before,
        row_count_after=row_after,
        removed_blank_rows=removed_rows,
        removed_blank_columns=removed_cols,
        output_storage_key=output_key,
        output_sha256=stats.sha256,
        output_size_bytes=stats.size_bytes,
        created_at=utc_now(),
        steps=tuple(steps_final),
        exceptions=tuple(exceptions_out),
    )

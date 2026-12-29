"""Atomic staged publication of Milestone E6 deduplication and reconciliation outputs."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from workora_engine.core.security import safe_rmtree_under_root
from workora_engine.core.exceptions import ErrorCode, InfrastructureError
from workora_engine.core.models import ExecutionManifest, OutputArtifactRef
from workora_engine.core.status import ServiceCode
from workora_engine.services.data_processing.dedup_models import (
    DeduplicationConfig,
    DeduplicationResult,
    DuplicateClassification,
    ReconciliationConfig,
    ReconciliationResult,
    SourceRecord,
)
from workora_engine.services.data_processing.models import OutputFormat
from workora_engine.services.data_processing.writers import (
    StreamingCsvWriter,
    StreamingXlsxWriter,
    WrittenFileStats,
    write_json_file,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant_local import require_isolated_local_storage

_GROUP_HEADERS: tuple[str, ...] = (
    "group_id",
    "classification",
    "record_ids",
    "source_references",
    "detection_method",
    "matching_fields",
    "differing_fields",
    "heuristic_similarity_score",
    "disposition",
    "disposition_reason",
    "review_status",
    "surviving_record_id",
    "rule_id",
    "rule_version",
)
_EXCEPTION_HEADERS: tuple[str, ...] = (
    "source_reference",
    "group_id",
    "error_code",
    "severity",
    "message",
    "recommended_action",
)
_RECON_HEADERS: tuple[str, ...] = (
    "group_id",
    "status",
    "relationship_type",
    "source_a_record_ids",
    "source_b_record_ids",
    "matched_fields",
    "total_a",
    "total_b",
    "variance",
    "currency_a",
    "currency_b",
    "fx_applied",
    "date_delta_days",
    "review_status",
    "evidence",
    "rule_id",
    "rule_version",
)


def _record_columns(records: Sequence[SourceRecord]) -> tuple[str, ...]:
    cols = sorted({k for rec in records for k in rec.values})
    return ("record_id", "source_dataset_id", "source_file_id", "source_worksheet", *cols)


def _write_records_csv(
    path: Path,
    records: Sequence[SourceRecord],
    *,
    sanitize: bool,
    max_bytes: int,
) -> WrittenFileStats:
    headers = _record_columns(records)
    writer = StreamingCsvWriter(path, headers, sanitize_formulas=sanitize, max_bytes=max_bytes)
    try:
        for rec in records:
            row = [
                rec.record_id,
                rec.source_dataset_id,
                rec.source_file_id,
                rec.source_worksheet,
                *(rec.values.get(c, "") for c in headers[4:]),
            ]
            writer.write_row(row)
        return writer.close_and_verify()
    except Exception:
        writer.abort()
        raise


def _publish_all(
    staged: Sequence[tuple[WrittenFileStats, str, str]],
    output_dir: Path,
    storage_root: Path,
) -> tuple[OutputArtifactRef, ...]:
    refs: list[OutputArtifactRef] = []
    output_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(output_dir, 0o700)
    for stats, art_id, fmt in staged:
        dest = output_dir / stats.path.name
        os.replace(stats.path, dest)
        os.chmod(dest, 0o600)
        refs.append(
            OutputArtifactRef(
                artifact_id=art_id,
                storage_key=dest.relative_to(storage_root).as_posix(),
                format=fmt,
                size_bytes=stats.size_bytes,
                sha256=stats.sha256,
                record_count=stats.data_row_count if fmt in {"csv", "xlsx"} else None,
            )
        )
    return tuple(refs)


def _write_group_csv(
    path: Path,
    groups: Sequence[Any],
    *,
    sanitize: bool,
    max_bytes: int,
) -> WrittenFileStats:
    w = StreamingCsvWriter(path, _GROUP_HEADERS, sanitize_formulas=sanitize, max_bytes=max_bytes)
    try:
        for g in groups:
            w.write_row(
                [
                    g.group_id,
                    g.classification.value,
                    "|".join(g.record_ids),
                    "|".join(g.source_references),
                    g.detection_method,
                    "|".join(g.matching_fields),
                    "|".join(g.differing_fields),
                    ""
                    if g.heuristic_similarity_score is None
                    else f"{g.heuristic_similarity_score:.4f}",
                    g.disposition.value,
                    g.disposition_reason,
                    g.review_status.value,
                    g.surviving_record_id or "",
                    g.rule_id,
                    g.rule_version,
                ]
            )
        return w.close_and_verify()
    except Exception:
        w.abort()
        raise


def publish_deduplication_outputs(
    result: DeduplicationResult,
    config: DeduplicationConfig,
    *,
    storage: LocalStorageBackend,
    source_file_hashes: tuple[str, ...] = (),
) -> DeduplicationResult:
    """Atomically write, verify, and publish all Milestone E6 deduplication artifacts."""
    root = require_isolated_local_storage(storage, label="publish_deduplication_outputs")
    staging = (
        root
        / "tmp"
        / result.job_id.value
        / result.execution_id.value
        / "dedup_staging"
    )
    output_dir = root / "outputs" / result.job_id.value / result.execution_id.value / "dedup"
    staging.mkdir(parents=True, exist_ok=True)
    os.chmod(staging, 0o700)
    published = False
    staged: list[tuple[WrittenFileStats, str, str]] = []
    san = config.sanitize_formula_injection
    cap = config.max_temp_storage_bytes

    try:
        staged.append(
            (
                write_json_file(staging / "deduplication_summary.json", result.to_summary_dict()),
                "deduplication_summary",
                "json",
            )
        )
        staged.append(
            (
                write_json_file(
                    staging / "duplicate_groups.json", [g.to_dict() for g in result.groups]
                ),
                "duplicate_groups",
                "json",
            )
        )
        staged.append(
            (
                _write_group_csv(
                    staging / "exact_duplicates.csv",
                    [
                        g
                        for g in result.groups
                        if g.classification is DuplicateClassification.EXACT_DUPLICATE
                    ],
                    sanitize=san,
                    max_bytes=cap,
                ),
                "exact_duplicates",
                "csv",
            )
        )
        staged.append(
            (
                _write_group_csv(
                    staging / "probable_duplicates_review.csv",
                    [
                        g
                        for g in result.groups
                        if g.classification is DuplicateClassification.PROBABLE_DUPLICATE
                    ],
                    sanitize=san,
                    max_bytes=cap,
                ),
                "probable_duplicates_review",
                "csv",
            )
        )
        staged.append(
            (
                _write_group_csv(
                    staging / "conflicting_records.csv",
                    [
                        g
                        for g in result.groups
                        if g.classification is DuplicateClassification.CONFLICTING_DUPLICATE
                    ],
                    sanitize=san,
                    max_bytes=cap,
                ),
                "conflicting_records",
                "csv",
            )
        )
        staged.append(
            (
                _write_records_csv(
                    staging / "retained_records.csv",
                    result.retained_records,
                    sanitize=san,
                    max_bytes=cap,
                ),
                "retained_records",
                "csv",
            )
        )
        if config.allow_auto_exclude_exact or result.excluded_records:
            staged.append(
                (
                    _write_records_csv(
                        staging / "excluded_records.csv",
                        result.excluded_records,
                        sanitize=san,
                        max_bytes=cap,
                    ),
                    "excluded_records",
                    "csv",
                )
            )
        if config.allow_auto_merge_exact or result.merged_records:
            m_cols = sorted({k for m in result.merged_records for k in m.values})
            m_headers = (
                "merged_record_id",
                "group_id",
                "surviving_record_id",
                "contributing_record_ids",
                "rule_id",
                "rule_version",
                *m_cols,
            )
            mw = StreamingCsvWriter(
                staging / "merged_records.csv", m_headers, sanitize_formulas=san, max_bytes=cap
            )
            try:
                for m in result.merged_records:
                    mw.write_row(
                        [
                            m.merged_record_id,
                            m.group_id,
                            m.surviving_record_id,
                            "|".join(m.contributing_record_ids),
                            m.rule_id,
                            m.rule_version,
                            *(m.values.get(c, "") for c in m_cols),
                        ]
                    )
                staged.append((mw.close_and_verify(), "merged_records", "csv"))
            except Exception:
                mw.abort()
                raise

        if OutputFormat.XLSX in config.output_formats:
            headers = _record_columns(result.retained_records)
            xw = StreamingXlsxWriter(
                staging / "retained_records.xlsx",
                headers,
                sheet_name="Retained",
                sanitize_formulas=san,
                max_rows=config.excel_max_rows,
            )
            try:
                for rec in result.retained_records:
                    xw.write_row(
                        [
                            rec.record_id,
                            rec.source_dataset_id,
                            rec.source_file_id,
                            rec.source_worksheet,
                            *(rec.values.get(c, "") for c in headers[4:]),
                        ]
                    )
                staged.append((xw.close_and_verify(), "retained_records_xlsx", "xlsx"))
            except Exception:
                xw.abort()
                raise

        exc_writer = StreamingCsvWriter(
            staging / "exceptions.csv", _EXCEPTION_HEADERS, sanitize_formulas=san, max_bytes=cap
        )
        try:
            for e in result.exceptions:
                exc_writer.write_row(
                    [
                        e.source_reference,
                        e.group_id or "",
                        e.error_code.value,
                        e.severity.value,
                        e.message,
                        e.recommended_action,
                    ]
                )
            staged.append((exc_writer.close_and_verify(), "exceptions", "csv"))
        except Exception:
            exc_writer.abort()
            raise

        staged.append(
            (
                write_json_file(
                    staging / "lineage_audit.json",
                    {
                        "rule_id": result.rule_id,
                        "rule_version": result.rule_version,
                        "config_fingerprint": result.config_fingerprint,
                        "groups": [g.to_dict() for g in result.groups],
                    },
                ),
                "lineage_audit",
                "json",
            )
        )

        artifacts = list(_publish_all(staged, output_dir, root))
        manifest = ExecutionManifest(
            job_id=result.job_id,
            execution_id=result.execution_id,
            service_code=ServiceCode.DATA_PROCESSING,
            pipeline_version=config.pipeline_version,
            config_version=config.rule_version,
            config_fingerprint=result.config_fingerprint,
            source_file_hashes=source_file_hashes,
            output_artifacts=tuple(artifacts),
            record_counts={
                "excluded": len(result.excluded_records),
                "groups": len(result.groups),
                "input": result.input_record_count,
                "merged": len(result.merged_records),
                "retained": len(result.retained_records),
            },
            quality_status=result.quality_status,
            exceptions_count=len(result.exceptions),
        )
        m_stats = write_json_file(staging / "manifest.json", manifest.to_dict())
        artifacts.extend(
            _publish_all(
                [(m_stats, "execution_manifest", "json")], output_dir, root
            )
        )
        published = True
        return replace(result, output_artifacts=tuple(artifacts), manifest=manifest)
    except OSError as exc:
        raise InfrastructureError(
            f"Storage error while publishing dedup outputs: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    finally:
        if staging.exists():
            safe_rmtree_under_root(root, staging)
        if not published and output_dir.exists():
            safe_rmtree_under_root(root, output_dir)


def publish_reconciliation_outputs(
    result: ReconciliationResult,
    config: ReconciliationConfig,
    *,
    storage: LocalStorageBackend,
    source_file_hashes: tuple[str, ...] = (),
) -> ReconciliationResult:
    """Atomically write, verify, and publish all Milestone E6 reconciliation artifacts."""
    root = require_isolated_local_storage(storage, label="publish_reconciliation_outputs")
    staging = (
        root
        / "tmp"
        / result.job_id.value
        / result.execution_id.value
        / "recon_staging"
    )
    output_dir = root / "outputs" / result.job_id.value / result.execution_id.value / "recon"
    staging.mkdir(parents=True, exist_ok=True)
    os.chmod(staging, 0o700)
    published = False
    staged: list[tuple[WrittenFileStats, str, str]] = []
    san = config.sanitize_formula_injection
    cap = config.max_temp_storage_bytes

    try:
        staged.append(
            (
                write_json_file(staging / "reconciliation_summary.json", result.to_summary_dict()),
                "reconciliation_summary",
                "json",
            )
        )

        rw = StreamingCsvWriter(
            staging / "reconciliation_results.csv",
            _RECON_HEADERS,
            sanitize_formulas=san,
            max_bytes=cap,
        )
        try:
            for g in result.groups:
                rw.write_row(
                    [
                        g.group_id,
                        g.status.value,
                        g.relationship_type.value,
                        "|".join(g.source_a_record_ids),
                        "|".join(g.source_b_record_ids),
                        "|".join(g.matched_fields),
                        g.total_a or "",
                        g.total_b or "",
                        g.variance or "",
                        g.currency_a or "",
                        g.currency_b or "",
                        str(g.fx_applied).lower(),
                        "" if g.date_delta_days is None else str(g.date_delta_days),
                        g.review_status.value,
                        " | ".join(g.evidence),
                        g.rule_id,
                        g.rule_version,
                    ]
                )
            staged.append((rw.close_and_verify(), "reconciliation_results", "csv"))
        except Exception:
            rw.abort()
            raise

        staged.append(
            (
                _write_records_csv(
                    staging / "unmatched_source_a.csv",
                    result.unmatched_source_a,
                    sanitize=san,
                    max_bytes=cap,
                ),
                "unmatched_source_a",
                "csv",
            )
        )
        staged.append(
            (
                _write_records_csv(
                    staging / "unmatched_source_b.csv",
                    result.unmatched_source_b,
                    sanitize=san,
                    max_bytes=cap,
                ),
                "unmatched_source_b",
                "csv",
            )
        )

        ambig_w = StreamingCsvWriter(
            staging / "ambiguous_matches.csv", _RECON_HEADERS, sanitize_formulas=san, max_bytes=cap
        )
        try:
            for g in result.groups:
                if g.status.value in {
                    "AMBIGUOUS_MATCH",
                    "CONFLICT",
                    "PARTIAL_MATCH",
                    "REVIEW_REQUIRED",
                }:
                    ambig_w.write_row(
                        [
                            g.group_id,
                            g.status.value,
                            g.relationship_type.value,
                            "|".join(g.source_a_record_ids),
                            "|".join(g.source_b_record_ids),
                            "|".join(g.matched_fields),
                            g.total_a or "",
                            g.total_b or "",
                            g.variance or "",
                            g.currency_a or "",
                            g.currency_b or "",
                            str(g.fx_applied).lower(),
                            "" if g.date_delta_days is None else str(g.date_delta_days),
                            g.review_status.value,
                            " | ".join(g.evidence),
                            g.rule_id,
                            g.rule_version,
                        ]
                    )
            staged.append((ambig_w.close_and_verify(), "ambiguous_matches", "csv"))
        except Exception:
            ambig_w.abort()
            raise

        exc_w = StreamingCsvWriter(
            staging / "exceptions.csv", _EXCEPTION_HEADERS, sanitize_formulas=san, max_bytes=cap
        )
        try:
            for e in result.exceptions:
                exc_w.write_row(
                    [
                        e.source_reference,
                        e.group_id or "",
                        e.error_code.value,
                        e.severity.value,
                        e.message,
                        e.recommended_action,
                    ]
                )
            staged.append((exc_w.close_and_verify(), "exceptions", "csv"))
        except Exception:
            exc_w.abort()
            raise

        if OutputFormat.XLSX in config.output_formats:
            xw = StreamingXlsxWriter(
                staging / "reconciliation_results.xlsx",
                _RECON_HEADERS,
                sheet_name="Reconciliation",
                sanitize_formulas=san,
                max_rows=config.excel_max_rows,
            )
            try:
                for g in result.groups:
                    xw.write_row(
                        [
                            g.group_id,
                            g.status.value,
                            g.relationship_type.value,
                            "|".join(g.source_a_record_ids),
                            "|".join(g.source_b_record_ids),
                            "|".join(g.matched_fields),
                            g.total_a or "",
                            g.total_b or "",
                            g.variance or "",
                            g.currency_a or "",
                            g.currency_b or "",
                            str(g.fx_applied).lower(),
                            "" if g.date_delta_days is None else str(g.date_delta_days),
                            g.review_status.value,
                            " | ".join(g.evidence),
                            g.rule_id,
                            g.rule_version,
                        ]
                    )
                staged.append((xw.close_and_verify(), "reconciliation_results_xlsx", "xlsx"))
            except Exception:
                xw.abort()
                raise

        staged.append(
            (
                write_json_file(
                    staging / "lineage_audit.json",
                    {
                        "rule_id": result.rule_id,
                        "rule_version": result.rule_version,
                        "config_fingerprint": result.config_fingerprint,
                        "groups": [g.to_dict() for g in result.groups],
                    },
                ),
                "lineage_audit",
                "json",
            )
        )

        artifacts = list(_publish_all(staged, output_dir, root))
        manifest = ExecutionManifest(
            job_id=result.job_id,
            execution_id=result.execution_id,
            service_code=ServiceCode.DATA_PROCESSING,
            pipeline_version=config.pipeline_version,
            config_version=config.rule_version,
            config_fingerprint=result.config_fingerprint,
            source_file_hashes=source_file_hashes,
            output_artifacts=tuple(artifacts),
            record_counts={
                "groups": len(result.groups),
                "source_a": result.source_a_count,
                "source_b": result.source_b_count,
                "unmatched_a": len(result.unmatched_source_a),
                "unmatched_b": len(result.unmatched_source_b),
            },
            quality_status=result.quality_status,
            exceptions_count=len(result.exceptions),
        )
        m_stats = write_json_file(staging / "manifest.json", manifest.to_dict())
        artifacts.extend(
            _publish_all([(m_stats, "execution_manifest", "json")], output_dir, root)
        )
        published = True
        return replace(result, output_artifacts=tuple(artifacts), manifest=manifest)
    except OSError as exc:
        raise InfrastructureError(
            f"Storage error while publishing reconciliation outputs: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    finally:
        if staging.exists():
            safe_rmtree_under_root(root, staging)
        if not published and output_dir.exists():
            safe_rmtree_under_root(root, output_dir)

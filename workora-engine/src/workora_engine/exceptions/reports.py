"""Atomic staged publication of Milestone E7 quality and exception reports."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from workora_engine.core.security import safe_rmtree_under_root
from workora_engine.core.exceptions import ErrorCode, InfrastructureError, ProcessingError
from workora_engine.core.models import ExecutionManifest, OutputArtifactRef
from workora_engine.core.status import ExceptionSeverity, ServiceCode
from workora_engine.exceptions.models import DataQualityException, ExceptionStatus
from workora_engine.services.data_processing.models import OutputFormat
from workora_engine.services.data_processing.writers import (
    StreamingCsvWriter,
    StreamingXlsxWriter,
    WrittenFileStats,
    write_json_file,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant_local import require_isolated_local_storage
from workora_engine.validation.models import QualityAssessmentConfig, QualityAssessmentReport

_EXC_HEADERS: tuple[str, ...] = (
    "exception_id",
    "execution_id",
    "dataset_id",
    "source_record_ref",
    "source_file",
    "source_worksheet",
    "original_row_id",
    "column",
    "rule_id",
    "dimension",
    "category",
    "severity",
    "error_code",
    "message",
    "expected_condition",
    "actual_value_safe",
    "suggested_action",
    "status",
    "priority_score",
    "priority_reasons",
    "related_group_id",
    "timestamp",
)
_SUG_HEADERS: tuple[str, ...] = (
    "suggestion_id",
    "exception_id",
    "field",
    "original_value",
    "proposed_value",
    "rationale",
    "requires_human_review",
    "approved_by",
    "applied",
)


def _exc_row(exc: DataQualityException) -> list[str]:
    d = exc.to_dict()
    return [
        str(d["exception_id"]),
        str(d["execution_id"]),
        str(d["dataset_id"]),
        str(d["source_record_ref"]),
        str(d["source_file"]),
        str(d["source_worksheet"]),
        str(d["original_row_id"]),
        str(d["column"]),
        str(d["rule_id"]),
        str(d["dimension"]),
        str(d["category"]),
        str(d["severity"]),
        str(d["error_code"]),
        str(d["message"]),
        str(d["expected_condition"]),
        str(d["actual_value_safe"]),
        str(d["suggested_action"]),
        str(d["status"]),
        str(d["priority_score"]),
        "|".join(d["priority_reasons"]),
        str(d["related_group_id"]),
        str(d["timestamp"]),
    ]


def _write_exc_csv(
    filename: str,
    staging_dir_path: Path,
    items: Sequence[DataQualityException],
    *,
    sanitize: bool,
    max_bytes: int,
) -> WrittenFileStats:
    target = staging_dir_path / filename
    w = StreamingCsvWriter(target, _EXC_HEADERS, sanitize_formulas=sanitize, max_bytes=max_bytes)
    try:
        for exc in items:
            w.write_row(_exc_row(exc))
        return w.close_and_verify()
    except Exception:
        w.abort()
        raise


def publish_quality_reports(
    report: QualityAssessmentReport,
    config: QualityAssessmentConfig,
    *,
    storage: LocalStorageBackend,
    source_file_hashes: tuple[str, ...] = (),
) -> QualityAssessmentReport:
    """Atomically write, verify, and publish all 12 Milestone E7 reports."""
    if OutputFormat.PARQUET in config.output_formats:
        raise ProcessingError(
            "Parquet output requires optional 'pyarrow' or 'polars' dependency.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    root = require_isolated_local_storage(storage, label="publish_quality_reports")
    staging = (
        root
        / "tmp"
        / report.job_id.value
        / report.execution_id.value
        / "quality_staging"
    )
    output_dir = root / "outputs" / report.job_id.value / report.execution_id.value / "quality"
    staging.mkdir(parents=True, exist_ok=True)
    os.chmod(staging, 0o700)
    published = False
    staged: list[tuple[WrittenFileStats, str, str]] = []
    san = config.sanitize_formula_injection
    cap = config.max_temp_storage_bytes

    try:
        # 1. Overall quality summary.
        staged.append(
            (
                write_json_file(staging / "overall_quality_summary.json", report.to_summary_dict()),
                "overall_quality_summary",
                "json",
            )
        )
        # 2. Quality scorecard.
        staged.append(
            (
                write_json_file(staging / "quality_scorecard.json", report.scorecard.to_dict()),
                "quality_scorecard",
                "json",
            )
        )
        # 3. Dimension-level quality report.
        dw = StreamingCsvWriter(
            staging / "dimension_quality_report.csv",
            (
                "dimension",
                "applicable",
                "sufficient_coverage",
                "assessed_checks",
                "passed_checks",
                "failed_checks",
                "score",
                "weight",
                "critical_failures",
                "notes",
            ),
            sanitize_formulas=san,
            max_bytes=cap,
        )
        for ds in report.scorecard.dimension_scores:
            dw.write_row(
                [
                    ds.dimension.value,
                    str(ds.applicable).lower(),
                    str(ds.sufficient_coverage).lower(),
                    str(ds.assessed_checks),
                    str(ds.passed_checks),
                    str(ds.failed_checks),
                    "" if ds.score is None else f"{ds.score:.2f}",
                    f"{ds.weight:.4f}",
                    str(ds.critical_failures),
                    ds.notes,
                ]
            )
        staged.append((dw.close_and_verify(), "dimension_quality_report", "csv"))

        # 4. Column-level quality report.
        cw = StreamingCsvWriter(
            staging / "column_quality_report.csv",
            (
                "column",
                "total_records",
                "assessed_checks",
                "passed_checks",
                "failed_checks",
                "null_count",
                "empty_count",
                "issue_count",
                "critical_count",
                "pass_rate_percent",
            ),
            sanitize_formulas=san,
            max_bytes=cap,
        )
        for cs in report.column_stats:
            cw.write_row(
                [
                    cs.column,
                    str(cs.total_records),
                    str(cs.assessed_checks),
                    str(cs.passed_checks),
                    str(cs.failed_checks),
                    str(cs.null_count),
                    str(cs.empty_count),
                    str(cs.issue_count),
                    str(cs.critical_count),
                    "" if cs.pass_rate_percent is None else f"{cs.pass_rate_percent:.2f}",
                ]
            )
        staged.append((cw.close_and_verify(), "column_quality_report", "csv"))

        # 5. Rule execution report.
        rw = StreamingCsvWriter(
            staging / "rule_execution_report.csv",
            (
                "rule_id",
                "rule_name",
                "rule_type",
                "dimension",
                "severity",
                "enabled",
                "evaluated_count",
                "passed_count",
                "failed_count",
                "skipped_count",
                "status",
            ),
            sanitize_formulas=san,
            max_bytes=cap,
        )
        for rs in report.rule_stats:
            rw.write_row(
                [
                    rs.rule_id,
                    rs.rule_name,
                    rs.rule_type,
                    rs.dimension,
                    rs.severity,
                    str(rs.enabled).lower(),
                    str(rs.evaluated_count),
                    str(rs.passed_count),
                    str(rs.failed_count),
                    str(rs.skipped_count),
                    rs.status,
                ]
            )
        staged.append((rw.close_and_verify(), "rule_execution_report", "csv"))

        # 6. Exception register (+ optional XLSX).
        staged.append(
            (
                _write_exc_csv(
                    "exception_register.csv",
                    staging,
                    list(report.exceptions),
                    sanitize=san,
                    max_bytes=cap,
                ),
                "exception_register",
                "csv",
            )
        )
        if OutputFormat.XLSX in config.output_formats:
            xw = StreamingXlsxWriter(
                staging / "exception_register.xlsx",
                _EXC_HEADERS,
                sheet_name="Exceptions",
                sanitize_formulas=san,
                max_rows=config.excel_max_rows,
            )
            try:
                for exc in report.exceptions:
                    xw.write_row(_exc_row(exc))
                staged.append((xw.close_and_verify(), "exception_register_xlsx", "xlsx"))
            except Exception:
                xw.abort()
                raise

        # 7. Critical exception report.
        crit_items = [
            e for e in report.exceptions if e.severity is ExceptionSeverity.CRITICAL
        ]
        staged.append(
            (
                _write_exc_csv(
                    "critical_exceptions.csv",
                    staging,
                    list(crit_items),
                    sanitize=san,
                    max_bytes=cap,
                ),
                "critical_exceptions",
                "csv",
            )
        )
        # 8. Rejected records report.
        rej_items = [
            e
            for e in report.exceptions
            if e.status is ExceptionStatus.REJECTED
            or e.severity in {ExceptionSeverity.ERROR, ExceptionSeverity.CRITICAL}
        ]
        staged.append(
            (
                _write_exc_csv(
                    "rejected_records.csv",
                    staging,
                    list(rej_items),
                    sanitize=san,
                    max_bytes=cap,
                ),
                "rejected_records",
                "csv",
            )
        )
        # 9. Records requiring review.
        rev_items = [
            e for e in report.exceptions if e.status is ExceptionStatus.REVIEW_REQUIRED
        ]
        staged.append(
            (
                _write_exc_csv(
                    "records_requiring_review.csv",
                    staging,
                    list(rev_items),
                    sanitize=san,
                    max_bytes=cap,
                ),
                "records_requiring_review",
                "csv",
            )
        )
        # 10. Suggested corrective actions.
        sw = StreamingCsvWriter(
            staging / "suggested_corrections.csv",
            _SUG_HEADERS,
            sanitize_formulas=san,
            max_bytes=cap,
        )
        for s in report.correction_suggestions:
            d = s.to_dict()
            sw.write_row(
                [
                    d["suggestion_id"],
                    d["exception_id"],
                    d["field"],
                    d["original_value"],
                    d["proposed_value"],
                    d["rationale"],
                    str(d["requires_human_review"]).lower(),
                    d["approved_by"],
                    str(d["applied"]).lower(),
                ]
            )
        staged.append((sw.close_and_verify(), "suggested_corrections", "csv"))

        # 11. Source-to-output integrity report.
        staged.append(
            (
                write_json_file(
                    staging / "source_to_output_integrity.json", report.integrity.to_dict()
                ),
                "source_to_output_integrity",
                "json",
            )
        )

        output_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(output_dir, 0o700)
        artifacts: list[OutputArtifactRef] = []
        for stats, art_id, fmt in staged:
            dest = output_dir / stats.path.name
            os.replace(stats.path, dest)
            os.chmod(dest, 0o600)
            artifacts.append(
                OutputArtifactRef(
                    artifact_id=art_id,
                    storage_key=dest.relative_to(root).as_posix(),
                    format=fmt,
                    size_bytes=stats.size_bytes,
                    sha256=stats.sha256,
                    record_count=stats.data_row_count if fmt in {"csv", "xlsx"} else None,
                )
            )

        # 12. Execution manifest.
        manifest = ExecutionManifest(
            job_id=report.job_id,
            execution_id=report.execution_id,
            service_code=ServiceCode.DATA_PROCESSING,
            pipeline_version=config.pipeline_version,
            config_version=config.config_version,
            config_fingerprint=report.config_fingerprint,
            source_file_hashes=source_file_hashes,
            output_artifacts=tuple(artifacts),
            record_counts={
                "assessed": report.total_records_assessed,
                "invalid": report.invalid_records,
                "issues": report.total_issues,
                "review_required": report.review_required_records,
                "valid": report.valid_records,
            },
            quality_status=report.scorecard.quality_status,
            exceptions_count=report.total_issues,
        )
        m_stats = write_json_file(staging / "manifest.json", manifest.to_dict())
        m_dest = output_dir / "manifest.json"
        os.replace(m_stats.path, m_dest)
        os.chmod(m_dest, 0o600)
        artifacts.append(
            OutputArtifactRef(
                artifact_id="execution_manifest",
                storage_key=m_dest.relative_to(root).as_posix(),
                format="json",
                size_bytes=m_stats.size_bytes,
                sha256=m_stats.sha256,
                record_count=None,
            )
        )
        published = True
        return replace(report, output_artifacts=tuple(artifacts), manifest=manifest)
    except OSError as exc:
        raise InfrastructureError(
            f"Storage failure while publishing quality reports: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    finally:
        if staging.exists():
            safe_rmtree_under_root(root, staging)
        if not published and output_dir.exists():
            safe_rmtree_under_root(root, output_dir)

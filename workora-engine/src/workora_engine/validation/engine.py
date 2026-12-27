"""Unified Data Quality Assessment Engine integrating E3-E6 outputs (Milestone E7)."""

from __future__ import annotations

import time
import tracemalloc
from collections import Counter
from collections.abc import Callable, Mapping, Sequence

from workora_engine.core.exceptions import ErrorCode, InfrastructureError, ProcessingError
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.core.status import ExceptionSeverity
from workora_engine.exceptions.manager import (
    make_correction_suggestion,
    make_exception_id,
    prioritise_exceptions,
)
from workora_engine.exceptions.models import (
    CorrectionSuggestion,
    DataQualityException,
    ExceptionCategory,
    ExceptionStatus,
    QualityDimension,
)
from workora_engine.ingestion.models import IngestionResult
from workora_engine.schema.models import DriftSeverity, MappingReport, SchemaDriftReport
from workora_engine.services.data_processing.dedup_models import (
    DeduplicationResult,
    DuplicateClassification,
    MatchStatus,
    ReconciliationResult,
    SourceRecord,
)
from workora_engine.services.data_processing.models import ConsolidationResult
from workora_engine.validation.models import (
    ColumnQualityStats,
    IntegritySummary,
    QualityAssessmentConfig,
    QualityAssessmentReport,
    RuleExecutionStats,
)
from workora_engine.validation.rules import (
    CustomValidatorRegistry,
    evaluate_rule_on_record,
    validate_quality_rules,
)
from workora_engine.validation.scoring import compute_quality_scorecard

_logger = get_logger("validation.engine")
_NULL_TOKENS = frozenset({"", "null", "n/a", "na", "none", "nil"})


def _source_ref(rec: SourceRecord) -> str:
    ws = f":{rec.source_worksheet}" if rec.source_worksheet else ""
    return f"{rec.source_file_id}{ws}#row{rec.source_row_number}"


def _build_reference_index(
    reference_datasets: Mapping[str, Sequence[Mapping[str, str]]] | None,
) -> dict[tuple[str, str], frozenset[str]]:
    index: dict[tuple[str, str], frozenset[str]] = {}
    if not reference_datasets:
        return index
    for ds_name, rows in reference_datasets.items():
        cols: dict[str, set[str]] = {}
        for row in rows:
            for k, v in row.items():
                if v.strip():
                    cols.setdefault(k, set()).add(v.strip().casefold())
        for col, vals in cols.items():
            index[(ds_name, col)] = frozenset(vals)
    return index


def assess_data_quality(
    records: Sequence[SourceRecord],
    config: QualityAssessmentConfig,
    *,
    dataset_id: str = "dataset",
    job_id: JobId | None = None,
    execution_id: ExecutionId | None = None,
    reference_datasets: Mapping[str, Sequence[Mapping[str, str]]] | None = None,
    validator_registry: CustomValidatorRegistry | None = None,
    ingestion_result: IngestionResult | None = None,
    mapping_reports: Sequence[MappingReport] | None = None,
    drift_reports: Sequence[SchemaDriftReport] | None = None,
    consolidation_result: ConsolidationResult | None = None,
    deduplication_result: DeduplicationResult | None = None,
    reconciliation_result: ReconciliationResult | None = None,
    cancellation_check: Callable[[], bool] | None = None,
) -> QualityAssessmentReport:
    """Assess dataset quality and consolidate exceptions from E3-E6 without mutating data."""
    compiled_regex = validate_quality_rules(
        config.rules, validator_registry=validator_registry
    )
    resolved_job = job_id if job_id is not None else JobId.generate()
    resolved_exec = execution_id if execution_id is not None else ExecutionId.generate()
    exec_str = resolved_exec.value
    cfg_fp = config.config_fingerprint()
    ordered_recs = tuple(sorted(records, key=lambda r: r.record_id))
    assessed_record_ids = {r.record_id for r in ordered_recs}
    ref_index = _build_reference_index(reference_datasets)

    start = time.monotonic()
    deadline = start + config.execution_timeout_seconds
    owns_trace = not tracemalloc.is_tracing()
    if owns_trace:
        tracemalloc.start()

    exceptions: list[DataQualityException] = []
    suggestions: list[CorrectionSuggestion] = []
    truncated = False
    dim_counts: dict[QualityDimension, list[int]] = {
        d: [0, 0, 0] for d in QualityDimension
    }  # [assessed, passed, failed]
    # [assessed, passed, failed, nulls, empties, issues, crit]
    col_stats_acc: dict[str, list[int]] = {}
    rule_stats_acc: dict[str, list[int]] = {
        r.rule_id: [0, 0, 0, 0] for r in config.rules
    }  # [eval, pass, fail, skip]
    invalid_record_ids: set[str] = set()
    review_record_ids: set[str] = set()
    seen_unique: dict[str, set[tuple[str, ...]]] = {}

    def record_dim(dim: QualityDimension, passed: bool) -> None:
        slot = dim_counts[dim]
        slot[0] += 1
        if passed:
            slot[1] += 1
        else:
            slot[2] += 1

    def emit_exception(exc: DataQualityException) -> None:
        nonlocal truncated
        if len(exceptions) >= config.max_exceptions_emitted:
            truncated = True
            return
        exceptions.append(exc)
        if exc.correction_suggestion is not None:
            suggestions.append(exc.correction_suggestion)

    try:
        # 1. Baseline completeness scan across columns.
        all_cols = sorted({c for rec in ordered_recs for c in rec.values})
        for col in all_cols:
            col_stats_acc.setdefault(col, [0, 0, 0, 0, 0, 0, 0])
        for rec in ordered_recs:
            for col in all_cols:
                raw_v = rec.values.get(col, "")
                if raw_v.strip() == "":
                    col_stats_acc[col][4] += 1
                if raw_v.strip().casefold() in _NULL_TOKENS:
                    col_stats_acc[col][3] += 1

        # 2. Evaluate declarative rules over records (non-destructive).
        active_rules = [r for r in config.rules if r.enabled]
        for rec in ordered_recs:
            if time.monotonic() > deadline:
                raise ProcessingError(
                    "Quality assessment exceeded execution timeout.",
                    code=ErrorCode.TIMEOUT_ERROR,
                )
            if cancellation_check is not None and cancellation_check():
                raise InfrastructureError(
                    "Quality assessment cancelled by caller.",
                    code=ErrorCode.PROCESS_INTERRUPTED,
                )
            sref = _source_ref(rec)
            for rule in active_rules:
                if rule.target_dataset not in {"*", dataset_id, rec.source_dataset_id}:
                    rule_stats_acc[rule.rule_id][3] += 1
                    continue
                outcome = evaluate_rule_on_record(
                    rule,
                    rec.values,
                    compiled_regex=compiled_regex,
                    seen_unique=seen_unique,
                    reference_index=ref_index,
                    validator_registry=validator_registry,
                )
                rs = rule_stats_acc[rule.rule_id]
                if outcome.skipped:
                    rs[3] += 1
                    continue
                rs[0] += 1
                record_dim(rule.dimension, outcome.passed)
                primary_col = rule.target_columns[0] if rule.target_columns else "__record__"
                cs = col_stats_acc.setdefault(primary_col, [0, 0, 0, 0, 0, 0, 0])
                cs[0] += 1

                if outcome.passed:
                    rs[1] += 1
                    cs[1] += 1
                else:
                    rs[2] += 1
                    cs[2] += 1
                    cs[5] += 1
                    if rule.severity is ExceptionSeverity.CRITICAL:
                        cs[6] += 1
                    if rule.severity in {ExceptionSeverity.ERROR, ExceptionSeverity.CRITICAL}:
                        invalid_record_ids.add(rec.record_id)
                    else:
                        review_record_ids.add(rec.record_id)

                    safe_actual = (
                        rec.values.get(primary_col, "")
                        if config.expose_actual_values and primary_col != "__record__"
                        else None
                    )
                    eid = make_exception_id(
                        execution_id=exec_str,
                        dataset_id=dataset_id,
                        source_record_ref=sref,
                        column=primary_col,
                        rule_id=rule.rule_id,
                        error_code=outcome.error_code,
                    )
                    sug = make_correction_suggestion(
                        exception_id=eid,
                        field_name=primary_col,
                        original_value=safe_actual,
                        proposed_value=(
                            outcome.proposed_value if config.expose_actual_values else None
                        ),
                        rationale=outcome.suggested_action,
                        requires_human_review=True,
                    )
                    exc_status = (
                        ExceptionStatus.REVIEW_REQUIRED
                        if rule.severity in {ExceptionSeverity.ERROR, ExceptionSeverity.CRITICAL}
                        else ExceptionStatus.OPEN
                    )
                    emit_exception(
                        DataQualityException(
                            exception_id=eid,
                            execution_id=exec_str,
                            dataset_id=dataset_id,
                            source_record_ref=sref,
                            source_file=rec.source_file_id,
                            source_worksheet=rec.source_worksheet,
                            original_row_id=str(rec.source_row_number),
                            column=primary_col,
                            rule_id=rule.rule_id,
                            dimension=rule.dimension,
                            category=outcome.category,
                            severity=rule.severity,
                            error_code=outcome.error_code,
                            message=outcome.message,
                            expected_condition=outcome.expected_condition,
                            actual_value_safe=safe_actual,
                            suggested_action=outcome.suggested_action,
                            status=exc_status,
                            correction_suggestion=sug,
                        )
                    )

        # 3. Integrate E3 ingestion validations (zero duplicate logic).
        if ingestion_result is not None:
            for vr in ingestion_result.validation_results:
                if vr.severity is ExceptionSeverity.INFO:
                    record_dim(QualityDimension.INTEGRITY, True)
                    continue
                is_err = vr.severity in {ExceptionSeverity.ERROR, ExceptionSeverity.CRITICAL}
                record_dim(QualityDimension.VALIDITY, not is_err)
                fid = vr.file_id.value if vr.file_id is not None else "batch"
                code = vr.error_code or ErrorCode.UNREADABLE_FILE
                eid = make_exception_id(
                    execution_id=exec_str,
                    dataset_id=dataset_id,
                    source_record_ref=f"{fid}#file",
                    column="__file__",
                    rule_id="E3_INGESTION",
                    error_code=code,
                )
                emit_exception(
                    DataQualityException(
                        exception_id=eid,
                        execution_id=exec_str,
                        dataset_id=dataset_id,
                        source_record_ref=f"{fid}#file",
                        source_file=fid,
                        source_worksheet="",
                        original_row_id="0",
                        column="__file__",
                        rule_id="E3_INGESTION",
                        dimension=QualityDimension.VALIDITY,
                        category=ExceptionCategory.FORMAT_ERROR,
                        severity=vr.severity,
                        error_code=code,
                        message=vr.message,
                        expected_condition="Valid supported input file",
                        actual_value_safe=None,
                        suggested_action="Review input file format/structure before re-uploading.",
                        status=(
                            ExceptionStatus.REVIEW_REQUIRED if is_err else ExceptionStatus.OPEN
                        ),
                    )
                )

        # 4. Integrate E4 mapping & schema drift outputs.
        for mr in mapping_reports or ():
            for unmapped_req in mr.required_fields_unmapped:
                record_dim(QualityDimension.CONSISTENCY, False)
                eid = make_exception_id(
                    execution_id=exec_str,
                    dataset_id=dataset_id,
                    source_record_ref=mr.source_file,
                    column=unmapped_req,
                    rule_id="E4_MAPPING_REQUIRED",
                    error_code=ErrorCode.REQUIRED_FIELD_UNMAPPED,
                )
                emit_exception(
                    DataQualityException(
                        exception_id=eid,
                        execution_id=exec_str,
                        dataset_id=dataset_id,
                        source_record_ref=mr.source_file,
                        source_file=mr.source_file,
                        source_worksheet=mr.worksheet_name or "",
                        original_row_id="0",
                        column=unmapped_req,
                        rule_id="E4_MAPPING_REQUIRED",
                        dimension=QualityDimension.CONSISTENCY,
                        category=ExceptionCategory.SCHEMA_MISMATCH,
                        severity=ExceptionSeverity.ERROR,
                        error_code=ErrorCode.REQUIRED_FIELD_UNMAPPED,
                        message=f"Required canonical field '{unmapped_req}' is unmapped.",
                        expected_condition="Approved mapping for required field",
                        actual_value_safe=None,
                        suggested_action="Approve an explicit column mapping.",
                        status=ExceptionStatus.REVIEW_REQUIRED,
                    )
                )
            for rev in mr.review_required:
                record_dim(QualityDimension.CONSISTENCY, False)
                eid = make_exception_id(
                    execution_id=exec_str,
                    dataset_id=dataset_id,
                    source_record_ref=mr.source_file,
                    column=rev.original_column,
                    rule_id="E4_MAPPING_REVIEW",
                    error_code=ErrorCode.MAPPING_CONFLICT,
                )
                emit_exception(
                    DataQualityException(
                        exception_id=eid,
                        execution_id=exec_str,
                        dataset_id=dataset_id,
                        source_record_ref=mr.source_file,
                        source_file=mr.source_file,
                        source_worksheet=mr.worksheet_name or "",
                        original_row_id="0",
                        column=rev.original_column,
                        rule_id="E4_MAPPING_REVIEW",
                        dimension=QualityDimension.CONSISTENCY,
                        category=ExceptionCategory.SCHEMA_MISMATCH,
                        severity=ExceptionSeverity.WARNING,
                        error_code=ErrorCode.MAPPING_CONFLICT,
                        message=f"Column '{rev.original_column}' mapping requires review.",
                        expected_condition="Unambiguous approved mapping",
                        actual_value_safe=None,
                        suggested_action="Confirm or override the proposed mapping.",
                        status=ExceptionStatus.REVIEW_REQUIRED,
                    )
                )

        for dr in drift_reports or ():
            for item in dr.items:
                is_break = item.severity is DriftSeverity.BREAKING
                sev = (
                    ExceptionSeverity.CRITICAL
                    if is_break
                    else ExceptionSeverity.WARNING
                    if item.severity is DriftSeverity.WARNING
                    else ExceptionSeverity.INFO
                )
                record_dim(QualityDimension.CONSISTENCY, not is_break)
                if item.severity is DriftSeverity.INFORMATIONAL:
                    continue
                eid = make_exception_id(
                    execution_id=exec_str,
                    dataset_id=dataset_id,
                    source_record_ref=dr.current_source,
                    column=item.column,
                    rule_id=f"E4_DRIFT_{item.drift_type}",
                    error_code=ErrorCode.SCHEMA_DRIFT_DETECTED,
                )
                emit_exception(
                    DataQualityException(
                        exception_id=eid,
                        execution_id=exec_str,
                        dataset_id=dataset_id,
                        source_record_ref=dr.current_source,
                        source_file=dr.current_source,
                        source_worksheet="",
                        original_row_id="0",
                        column=item.column,
                        rule_id=f"E4_DRIFT_{item.drift_type}",
                        dimension=QualityDimension.CONSISTENCY,
                        category=ExceptionCategory.SCHEMA_MISMATCH,
                        severity=sev,
                        error_code=ErrorCode.SCHEMA_DRIFT_DETECTED,
                        message=item.detail,
                        expected_condition=f"Matches baseline v{dr.baseline_version}",
                        actual_value_safe=None,
                        suggested_action="Review schema drift before updating approved schema.",
                        status=ExceptionStatus.REVIEW_REQUIRED,
                    )
                )

        # 5. Integrate E5 consolidation integrity.
        e5_rej_count = 0
        integrity_notes: list[str] = []
        count_reconciled = True
        if consolidation_result is not None:
            e5_rej_count = consolidation_result.rejected_record_count
            record_dim(QualityDimension.INTEGRITY, consolidation_result.reconciliation_ok)
            if not consolidation_result.reconciliation_ok:
                count_reconciled = False
                integrity_notes.append("E5 source-to-output record count mismatch detected.")
                eid = make_exception_id(
                    execution_id=exec_str,
                    dataset_id=dataset_id,
                    source_record_ref=consolidation_result.execution_id.value,
                    column="__dataset__",
                    rule_id="E5_RECORD_COUNT_RECON",
                    error_code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
                emit_exception(
                    DataQualityException(
                        exception_id=eid,
                        execution_id=exec_str,
                        dataset_id=dataset_id,
                        source_record_ref=consolidation_result.execution_id.value,
                        source_file="consolidation",
                        source_worksheet="",
                        original_row_id="0",
                        column="__dataset__",
                        rule_id="E5_RECORD_COUNT_RECON",
                        dimension=QualityDimension.INTEGRITY,
                        category=ExceptionCategory.OUTPUT_VALIDATION_FAILURE,
                        severity=ExceptionSeverity.CRITICAL,
                        error_code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                        message="E5 source-to-output record counts do not reconcile.",
                        expected_condition="input == accepted + warning + rejected",
                        actual_value_safe=None,
                        suggested_action="Halt delivery and investigate missing records.",
                        status=ExceptionStatus.REVIEW_REQUIRED,
                    )
                )
            if e5_rej_count > 0:
                integrity_notes.append(f"E5 rejected {e5_rej_count} record(s).")

        # 6. Reuse E6 deduplication results (do NOT re-implement E6!).
        if deduplication_result is not None:
            if not deduplication_result.reconciliation_ok:
                count_reconciled = False
                record_dim(QualityDimension.INTEGRITY, False)
            else:
                record_dim(QualityDimension.INTEGRITY, True)

            dup_issue_groups = 0
            for grp in deduplication_result.groups:
                if grp.classification is DuplicateClassification.LEGITIMATE_REPEAT:
                    record_dim(QualityDimension.UNIQUENESS, True)
                    continue
                dup_issue_groups += 1
                record_dim(QualityDimension.UNIQUENESS, False)
                review_record_ids.update(grp.record_ids)
                if grp.classification is DuplicateClassification.CONFLICTING_DUPLICATE:
                    cat = ExceptionCategory.CONFLICTING_RECORD
                    sev = ExceptionSeverity.ERROR
                    code = ErrorCode.CONFLICTING_RECORDS
                    invalid_record_ids.update(grp.record_ids)
                else:
                    cat = ExceptionCategory.DUPLICATE_RECORD
                    sev = ExceptionSeverity.WARNING
                    code = ErrorCode.DUPLICATE_FILE
                eid = make_exception_id(
                    execution_id=exec_str,
                    dataset_id=dataset_id,
                    source_record_ref=grp.group_id,
                    column=",".join(grp.matching_fields) or "__row__",
                    rule_id=grp.rule_id,
                    error_code=code,
                )
                emit_exception(
                    DataQualityException(
                        exception_id=eid,
                        execution_id=exec_str,
                        dataset_id=dataset_id,
                        source_record_ref=grp.group_id,
                        source_file=grp.source_references[0] if grp.source_references else "",
                        source_worksheet="",
                        original_row_id=",".join(grp.record_ids),
                        column=",".join(grp.matching_fields) or "__row__",
                        rule_id=grp.rule_id,
                        dimension=QualityDimension.UNIQUENESS,
                        category=cat,
                        severity=sev,
                        error_code=code,
                        message=grp.disposition_reason,
                        expected_condition="Unique business record",
                        actual_value_safe=None,
                        suggested_action=(
                            "Verify duplicate candidates before approving disposition."
                        ),
                        status=ExceptionStatus.REVIEW_REQUIRED,
                        related_group_id=grp.group_id,
                    )
                )
            if dup_issue_groups == 0 and deduplication_result.input_record_count > 0:
                # Record clean uniqueness coverage when E6 ran and found no duplicate issues.
                dim_counts[QualityDimension.UNIQUENESS][0] += (
                    deduplication_result.input_record_count
                )
                dim_counts[QualityDimension.UNIQUENESS][1] += (
                    deduplication_result.input_record_count
                )

        # 7. Reuse E6 reconciliation results (do NOT re-implement E6!).
        if reconciliation_result is not None:
            if not reconciliation_result.reconciliation_ok:
                count_reconciled = False
                record_dim(QualityDimension.INTEGRITY, False)
            else:
                record_dim(QualityDimension.INTEGRITY, True)

            for rg in reconciliation_result.groups:
                if rg.status is MatchStatus.EXACT_MATCH:
                    record_dim(QualityDimension.ACCURACY_INDICATOR, True)
                    continue
                if rg.status is MatchStatus.MATCHED_WITH_VARIANCE:
                    record_dim(QualityDimension.ACCURACY_INDICATOR, True)
                    continue
                record_dim(QualityDimension.ACCURACY_INDICATOR, False)
                review_record_ids.update(rg.source_a_record_ids)
                review_record_ids.update(rg.source_b_record_ids)
                sev = (
                    ExceptionSeverity.ERROR
                    if rg.status in {MatchStatus.CONFLICT, MatchStatus.PARTIAL_MATCH}
                    else ExceptionSeverity.WARNING
                )
                code = (
                    ErrorCode.CURRENCY_MISMATCH
                    if any("currency" in ev.lower() for ev in rg.evidence)
                    else ErrorCode.RECONCILIATION_MISMATCH
                )
                eid = make_exception_id(
                    execution_id=exec_str,
                    dataset_id=dataset_id,
                    source_record_ref=rg.group_id,
                    column=",".join(rg.matched_fields) or "__key__",
                    rule_id=rg.rule_id,
                    error_code=code,
                )
                emit_exception(
                    DataQualityException(
                        exception_id=eid,
                        execution_id=exec_str,
                        dataset_id=dataset_id,
                        source_record_ref=rg.group_id,
                        source_file="reconciliation",
                        source_worksheet="",
                        original_row_id=",".join(
                            (*rg.source_a_record_ids, *rg.source_b_record_ids)
                        ),
                        column=",".join(rg.matched_fields) or "__key__",
                        rule_id=rg.rule_id,
                        dimension=QualityDimension.ACCURACY_INDICATOR,
                        category=ExceptionCategory.RECONCILIATION_FAILURE,
                        severity=sev,
                        error_code=code,
                        message=f"Reconciliation status: {rg.status.value}.",
                        expected_condition="Exact or within-tolerance reconciliation match",
                        actual_value_safe=None,
                        suggested_action="Review unmatched or conflicting reconciliation records.",
                        status=ExceptionStatus.REVIEW_REQUIRED,
                        related_group_id=rg.group_id,
                    )
                )
    finally:
        peak_bytes: int | None = None
        if owns_trace:
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()

    prioritised = prioritise_exceptions(
        exceptions,
        config.prioritisation,
        mandatory_fields=config.mandatory_fields,
        downstream_fields=config.downstream_dependent_fields,
    )
    dim_tuples = {d: (v[0], v[1], v[2]) for d, v in dim_counts.items()}
    scorecard = compute_quality_scorecard(
        dim_tuples,
        prioritised,
        weights=config.dimension_weights,
        min_coverage_checks=config.min_coverage_checks,
        pass_score_threshold=config.pass_score_threshold,
        warning_score_threshold=config.warning_score_threshold,
    )

    total_recs = len(ordered_recs)
    col_stats = tuple(
        ColumnQualityStats(
            column=col,
            total_records=total_recs,
            assessed_checks=st[0],
            passed_checks=st[1],
            failed_checks=st[2],
            null_count=st[3],
            empty_count=st[4],
            issue_count=st[5],
            critical_count=st[6],
            pass_rate_percent=(st[1] / st[0] * 100.0) if st[0] > 0 else None,
        )
        for col, st in sorted(col_stats_acc.items())
    )
    rule_stats = tuple(
        RuleExecutionStats(
            rule_id=r.rule_id,
            rule_name=r.name,
            rule_type=r.rule_type.value,
            dimension=r.dimension.value,
            severity=r.severity.value,
            enabled=r.enabled,
            evaluated_count=rule_stats_acc[r.rule_id][0],
            passed_count=rule_stats_acc[r.rule_id][1],
            failed_count=rule_stats_acc[r.rule_id][2],
            skipped_count=rule_stats_acc[r.rule_id][3],
            status=(
                "DISABLED"
                if not r.enabled
                else "FAILED"
                if rule_stats_acc[r.rule_id][2] > 0
                else "PASSED"
            ),
        )
        for r in config.rules
    )

    sev_counts = Counter(e.severity.value for e in prioritised)
    dim_exc_counts = Counter(e.dimension.value for e in prioritised)
    cat_counts = Counter(e.category.value for e in prioritised)
    invalid_in_scope = invalid_record_ids & assessed_record_ids
    review_in_scope = (review_record_ids & assessed_record_ids) - invalid_in_scope
    invalid_cnt = len(invalid_in_scope)
    review_cnt = len(review_in_scope)
    valid_cnt = total_recs - invalid_cnt - review_cnt

    integrity = IntegritySummary(
        source_input_records=(
            consolidation_result.input_record_count if consolidation_result else None
        ),
        e5_accepted_records=(
            consolidation_result.accepted_record_count if consolidation_result else None
        ),
        e5_warning_records=(
            consolidation_result.warning_record_count if consolidation_result else None
        ),
        e5_rejected_records=(
            consolidation_result.rejected_record_count if consolidation_result else None
        ),
        e5_output_records=(
            consolidation_result.output_record_count if consolidation_result else None
        ),
        e6_retained_records=(
            len(deduplication_result.retained_records) if deduplication_result else None
        ),
        e6_excluded_records=(
            len(deduplication_result.excluded_records) if deduplication_result else None
        ),
        e6_reconciled_groups=(
            len(reconciliation_result.groups) if reconciliation_result else None
        ),
        count_reconciled=count_reconciled,
        notes=tuple(integrity_notes),
    )

    # Refresh correction suggestions to match final prioritised list ordering cleanly.
    sugs_by_exc = {s.exception_id: s for s in suggestions}
    ordered_suggestions = tuple(
        sugs_by_exc[e.exception_id] for e in prioritised if e.exception_id in sugs_by_exc
    )
    duration_ms = int((time.monotonic() - start) * 1000)

    _logger.info(
        "Quality assessment completed",
        extra=LogContext(
            component="validation.engine",
            job_id=resolved_job.value,
            execution_id=exec_str,
            stage="quality_assessment",
        ).to_extra(
            records=total_recs,
            issues=len(prioritised),
            overall_score=scorecard.overall_score,
            quality_status=scorecard.quality_status.value,
            duration_ms=duration_ms,
        ),
    )
    return QualityAssessmentReport(
        job_id=resolved_job,
        execution_id=resolved_exec,
        dataset_id=dataset_id,
        config_fingerprint=cfg_fp,
        pipeline_version=config.pipeline_version,
        total_records_assessed=total_recs,
        valid_records=valid_cnt,
        invalid_records=invalid_cnt,
        review_required_records=review_cnt,
        rejected_records=e5_rej_count,
        total_issues=len(prioritised),
        issues_by_severity=dict(sorted(sev_counts.items())),
        issues_by_dimension=dict(sorted(dim_exc_counts.items())),
        issues_by_category=dict(sorted(cat_counts.items())),
        scorecard=scorecard,
        column_stats=col_stats,
        rule_stats=rule_stats,
        exceptions=prioritised,
        correction_suggestions=ordered_suggestions,
        integrity=integrity,
        duration_ms=duration_ms,
        peak_memory_bytes=peak_bytes,
        exceptions_truncated=truncated,
    )

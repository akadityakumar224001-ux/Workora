"""Thread-safe, transactional, optimistic-concurrency Human Review Service (DEX-7).

Enforces:
- Server-verified `AuthenticatedReviewer` + tenant isolation + RBAC matrix.
- Optimistic concurrency (`expected_version`) preventing lost updates / stale approvals.
- Idempotency keys preventing duplicate corrections or decisions on retries.
- Transactional rollback of case state and append-only audit log on persistence failure.
- Mandatory DEX-6 revalidation after corrections before approval.
- Separation of review completion, validation status, and release eligibility.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Protocol

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError, SecurityError
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import utc_now
from workora_engine.exceptions.models import ALLOWED_EXCEPTION_TRANSITIONS, ExceptionStatus
from workora_engine.services.document_extraction.dex5_models import CanonicalInvoiceRecord
from workora_engine.services.document_extraction.dex6_models import (
    DocumentValidationReport,
    ValidationOverallStatus,
    ValidationSeverity,
)
from workora_engine.services.document_extraction.dex7_corrections import (
    ALLOWED_HEADER_FIELDS,
    HIGH_RISK_TOTAL_FIELDS,
    HIGH_RISK_VENDOR_FIELDS,
    get_header_field,
    make_correction_id,
    parse_and_validate_correction_value,
    revalidate_after_corrections,
)
from workora_engine.services.document_extraction.dex7_models import (
    ALLOWED_CASE_TRANSITIONS,
    TERMINAL_OR_COMPLETED_CASE_STATUSES,
    AuditAction,
    AuditEventRecord,
    AuthenticatedReviewer,
    CorrectionType,
    ExceptionCaseState,
    ExceptionResolutionEntry,
    FieldCorrectionRecord,
    FieldReviewState,
    FieldReviewStatus,
    ReleaseEligibilityStatus,
    ReviewCase,
    ReviewCaseStatus,
    ReviewCompletionOutcome,
    ReviewConfig,
    ReviewDecisionKind,
    ReviewDecisionRecord,
    ReviewPermission,
    ReviewQueuePage,
    ReviewRole,
    SourceEvidenceView,
)
from workora_engine.services.document_extraction.dex7_security_and_audit import (
    AppendOnlyAuditLog,
    require_permission,
)

_logger = get_logger("services.document_extraction.dex7_service")


class ReviewStateStore(Protocol):
    """Pluggable persistence hook invoked inside every transactional state commit."""

    def save_case(self, case: ReviewCase) -> None: ...


def _det_case_id(tenant_id: str, derived_doc_id: str, exc_sig: str) -> str:
    seed = f"{tenant_id}:{derived_doc_id}:{exc_sig}"
    return f"rev_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]}"


def _det_decision_id(case_id: str, decision: ReviewDecisionKind, idem_key: str) -> str:
    seed = f"{case_id}:{decision.value}:{idem_key}"
    return f"dec_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]}"


def _priority_from_report(report: DocumentValidationReport) -> int:
    if report.quality_assessment.critical_exception_count > 0:
        return 100
    if report.quality_assessment.high_exception_count > 0:
        return 80
    if report.exceptions:
        return 50
    return 20


def _build_evidence_map(
    original_rec: CanonicalInvoiceRecord,
    report: DocumentValidationReport,
) -> dict[str, SourceEvidenceView]:
    exc_by_field: dict[str, list[str]] = {}
    for exc in report.exceptions:
        exc_by_field.setdefault(exc.field_or_line_ref, []).append(exc.exception_id)
    val_by_field = {f.field_name: f.status.value for f in report.field_results}
    ev_map: dict[str, SourceEvidenceView] = {}
    evidence_fields = (*ALLOWED_HEADER_FIELDS.keys(), "vendor_bank_details")
    for fname in evidence_fields:
        ef = (
            original_rec.vendor_info.vendor_bank_details
            if fname == "vendor_bank_details"
            else get_header_field(original_rec, fname)
        )
        ev_avail = (
            ef.source_page is not None
            or ef.source_element_id is not None
            or (ef.source_text is not None and bool(ef.source_text.strip()))
        )
        ev_map[fname] = SourceEvidenceView(
            document_id=original_rec.document_info.document_id,
            extraction_id=original_rec.document_info.extraction_id,
            field_name=fname,
            page_number=ef.source_page,
            bbox=ef.source_bbox,
            source_text=ef.source_text,
            native_text=ef.source_text if "OCR" not in ef.extraction_method.upper() else None,
            ocr_text=ef.source_text if "OCR" in ef.extraction_method.upper() else None,
            source_region=ef.source_region,
            table_id=None,
            cell_ref=ef.source_element_id,
            extracted_value=ef.raw_value,
            alternative_candidates=tuple(c.raw_value for c in ef.alternative_candidates),
            validation_status=val_by_field.get(fname, "NOT_ASSESSED"),
            exception_ids=tuple(exc_by_field.get(fname, ())),
            evidence_available=ev_avail,
            is_sensitive=ef.is_sensitive,
        )
    return ev_map


class HumanReviewService:
    """Backend human-review, controlled correction, and exception-resolution workflow engine."""

    def __init__(
        self,
        *,
        config: ReviewConfig | None = None,
        audit_log: AppendOnlyAuditLog | None = None,
        state_store: ReviewStateStore | None = None,
    ) -> None:
        self._config = config if config is not None else ReviewConfig()
        self._audit = audit_log if audit_log is not None else AppendOnlyAuditLog()
        self._store = state_store
        self._lock = threading.RLock()
        self._cases: dict[str, ReviewCase] = {}
        self._original_records: dict[str, CanonicalInvoiceRecord] = {}
        self._derived_records: dict[str, CanonicalInvoiceRecord] = {}
        self._validation_history: dict[str, list[DocumentValidationReport]] = {}
        self._evidence_maps: dict[str, dict[str, SourceEvidenceView]] = {}
        self._idem_results: dict[tuple[str, str], str] = {}

    @property
    def audit_log(self) -> AppendOnlyAuditLog:
        return self._audit

    def _get_case_locked(self, case_id: str) -> ReviewCase:
        case = self._cases.get(case_id)
        if case is None:
            raise ProcessingError(
                f"Review case '{case_id}' not found.",
                code=ErrorCode.FILE_NOT_FOUND,
                customer_message="Review case could not be found.",
            )
        return case

    def _check_version(self, case: ReviewCase, expected_version: int | None) -> None:
        if expected_version is not None and case.version != expected_version:
            raise ProcessingError(
                f"Stale review case version: expected {expected_version}, actual {case.version}.",
                code=ErrorCode.INVALID_STATE_TRANSITION,
                customer_message="This review case was updated by another user. Reload and retry.",
            )

    def _check_transition(self, current: ReviewCaseStatus, target: ReviewCaseStatus) -> None:
        if target not in ALLOWED_CASE_TRANSITIONS[current]:
            raise ProcessingError(
                f"Illegal review case transition: {current.value} -> {target.value}",
                code=ErrorCode.INVALID_STATE_TRANSITION,
            )

    def _commit_locked(self, new_case: ReviewCase, audit_checkpoint: int) -> ReviewCase:
        """Persist case state transactionally; rollback audit log if persistence fails."""
        prev = self._cases.get(new_case.review_case_id)
        try:
            if self._store is not None:
                self._store.save_case(new_case)
            self._cases[new_case.review_case_id] = new_case
            return new_case
        except Exception as exc:
            self._audit.rollback_to(audit_checkpoint)
            if prev is not None:
                self._cases[new_case.review_case_id] = prev
            else:
                self._cases.pop(new_case.review_case_id, None)
            raise ProcessingError(
                f"Persistence failure during review update: {type(exc).__name__}",
                code=ErrorCode.UNEXPECTED_ERROR,
                customer_message="Changes could not be saved. Please retry.",
            ) from exc

    def create_case_from_validation(
        self,
        original_record: CanonicalInvoiceRecord,
        report: DocumentValidationReport,
        *,
        actor: AuthenticatedReviewer,
        job_id: str | None = None,
        execution_id: str | None = None,
        correlation_id: str = "corr_default",
    ) -> ReviewCase:
        """Create a review case from DEX-6 output (prevents duplicate active cases)."""
        require_permission(actor, ReviewPermission.VIEW_ALL, case_tenant_id=actor.tenant_id)
        with self._lock:
            exc_ids = sorted(e.exception_id for e in report.exceptions)
            exc_sig = hashlib.sha256(",".join(exc_ids).encode("utf-8")).hexdigest()[:16]
            case_id = _det_case_id(
                actor.tenant_id, original_record.document_info.derived_document_id, exc_sig
            )
            # Duplicate active case prevention for same tenant + derived doc + unresolved issues.
            existing = self._cases.get(case_id)
            if existing is not None and existing.status not in TERMINAL_OR_COMPLETED_CASE_STATUSES:
                return existing
            for c in self._cases.values():
                if (
                    c.tenant_id == actor.tenant_id
                    and c.derived_document_id == original_record.document_info.derived_document_id
                    and c.status not in TERMINAL_OR_COMPLETED_CASE_STATUSES
                    and set(c.exception_states.keys()) == set(exc_ids)
                ):
                    return c

            prio = _priority_from_report(report)
            sla_hrs = self._config.sla_hours_by_priority.get(prio, 24)
            now = utc_now()
            exc_states = {
                e.exception_id: ExceptionCaseState(
                    exception_id=e.exception_id,
                    severity=e.severity.value,
                    category=e.category.value,
                    field_or_line_ref=e.field_or_line_ref,
                    status=e.status,
                )
                for e in report.exceptions
            }
            field_reviews = {
                f.field_name: FieldReviewState(field_name=f.field_name, status=FieldReviewStatus.UNREVIEWED)  # noqa: E501
                for f in report.field_results
            }
            reason = (
                "; ".join(report.review_reasons)
                or f"Review created from DEX-6 ({report.review_recommendation.value})."
            )
            new_case = ReviewCase(
                review_case_id=case_id,
                tenant_id=actor.tenant_id,
                job_id=job_id,
                execution_id=execution_id,
                source_document_id=original_record.document_info.document_id,
                derived_document_id=original_record.document_info.derived_document_id,
                extraction_id=original_record.document_info.extraction_id,
                validation_run_id=report.validation_run_id,
                document_type=original_record.document_info.document_type.value,
                review_reason=reason,
                priority=prio,
                status=ReviewCaseStatus.QUEUED,
                assigned_reviewer=None,
                review_configuration_version=self._config.config_version,
                version=1,
                created_at=now,
                updated_at=now,
                due_at=now + timedelta(hours=sla_hrs),
                field_reviews=field_reviews,
                exception_states=exc_states,
                latest_validation_status=report.final_status,
                completion_outcome=ReviewCompletionOutcome.REVIEW_INCOMPLETE,
                release_eligibility=ReleaseEligibilityStatus.NOT_ELIGIBLE,
                release_reasons=("Pending human review completion.",),
            )
            cp = self._audit.checkpoint_index()
            self._audit.append(
                actor_id=actor.actor_id,
                tenant_id=actor.tenant_id,
                action=AuditAction.CASE_CREATED,
                entity_type="REVIEW_CASE",
                entity_id=case_id,
                new_state_ref=f"{ReviewCaseStatus.QUEUED.value}@v1",
                reason=reason,
                correlation_id=correlation_id,
                job_id=job_id,
                document_id=new_case.source_document_id,
                case_id=case_id,
            )
            saved = self._commit_locked(new_case, cp)
            self._original_records[case_id] = original_record
            self._derived_records[case_id] = original_record
            self._validation_history[case_id] = [report]
            self._evidence_maps[case_id] = _build_evidence_map(original_record, report)
            _logger.info(
                "DEX-7 review case created.",
                extra=LogContext(
                    component="document_extraction.dex7_service",
                    event_name="dex7_case_created",
                ).to_extra(
                    case_id=case_id,
                    document_id=new_case.source_document_id,
                    priority=prio,
                    exception_count=len(exc_states),
                ),
            )
            return saved

    def get_case(self, case_id: str, *, actor: AuthenticatedReviewer) -> ReviewCase:
        with self._lock:
            case = self._get_case_locked(case_id)
            perm = (
                ReviewPermission.VIEW_ASSIGNED
                if actor.role is ReviewRole.REVIEWER
                else ReviewPermission.VIEW_ALL
            )
            require_permission(
                actor,
                perm,
                case_tenant_id=case.tenant_id,
                assigned_reviewer=case.assigned_reviewer,
                require_assignment_for_reviewer=True,
            )
            return case

    def get_original_record(
        self, case_id: str, *, actor: AuthenticatedReviewer
    ) -> CanonicalInvoiceRecord:
        self.get_case(case_id, actor=actor)
        with self._lock:
            return self._original_records[case_id]

    def get_derived_record(
        self, case_id: str, *, actor: AuthenticatedReviewer
    ) -> CanonicalInvoiceRecord:
        self.get_case(case_id, actor=actor)
        with self._lock:
            return self._derived_records[case_id]

    def get_validation_history(
        self, case_id: str, *, actor: AuthenticatedReviewer
    ) -> tuple[DocumentValidationReport, ...]:
        self.get_case(case_id, actor=actor)
        with self._lock:
            return tuple(self._validation_history[case_id])

    def list_queue(
        self,
        *,
        actor: AuthenticatedReviewer,
        status: ReviewCaseStatus | None = None,
        document_type: str | None = None,
        min_priority: int | None = None,
        assigned_reviewer: str | None = None,
        unassigned_only: bool = False,
        overdue_only: bool = False,
        pending_second_review_only: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> ReviewQueuePage:
        """Filter, aging-sort (anti-starvation), and paginate tenant-scoped queue items."""
        perm = (
            ReviewPermission.VIEW_ASSIGNED
            if actor.role is ReviewRole.REVIEWER
            else ReviewPermission.VIEW_ALL
        )
        require_permission(actor, perm)
        clamped_limit = max(1, min(limit, self._config.max_queue_page_size))
        clamped_offset = max(0, offset)
        now = utc_now()

        with self._lock:
            items: list[ReviewCase] = []
            for c in self._cases.values():
                if actor.role is not ReviewRole.ADMINISTRATOR and c.tenant_id != actor.tenant_id:
                    continue
                if actor.role is ReviewRole.REVIEWER and c.assigned_reviewer != actor.actor_id:
                    continue
                if status is not None and c.status is not status:
                    continue
                if document_type is not None and c.document_type != document_type:
                    continue
                if min_priority is not None and c.priority < min_priority:
                    continue
                if assigned_reviewer is not None and c.assigned_reviewer != assigned_reviewer:
                    continue
                if unassigned_only and c.assigned_reviewer is not None:
                    continue
                if overdue_only and (
                    c.due_at is None
                    or c.due_at >= now
                    or c.status in TERMINAL_OR_COMPLETED_CASE_STATUSES
                ):
                    continue
                if pending_second_review_only and (
                    c.status is not ReviewCaseStatus.PENDING_SECOND_REVIEW
                ):
                    continue
                items.append(c)

            def _sort_key(c: ReviewCase) -> tuple[float, str]:
                age_hours = max(0.0, (now - c.created_at).total_seconds() / 3600.0)
                eff_prio = c.priority + (age_hours * self._config.aging_boost_per_hour)
                return (-eff_prio, c.review_case_id)

            items.sort(key=_sort_key)
            page = tuple(items[clamped_offset:clamped_offset + clamped_limit])
            return ReviewQueuePage(
                items=page, total_count=len(items), offset=clamped_offset, limit=clamped_limit
            )

    def assign_case(
        self,
        case_id: str,
        assignee_id: str,
        *,
        actor: AuthenticatedReviewer,
        reason: str = "Queue assignment",
        expected_version: int | None = None,
        correlation_id: str = "corr_default",
    ) -> ReviewCase:
        if not assignee_id.strip():
            raise ProcessingError("assignee_id must be non-empty.", code=ErrorCode.CONFIGURATION_ERROR)  # noqa: E501
        with self._lock:
            case = self._get_case_locked(case_id)
            require_permission(actor, ReviewPermission.ASSIGN_CASE, case_tenant_id=case.tenant_id)
            self._check_version(case, expected_version)
            self._check_transition(case.status, ReviewCaseStatus.ASSIGNED)
            action = (
                AuditAction.CASE_REASSIGNED
                if case.assigned_reviewer is not None
                else AuditAction.CASE_ASSIGNED
            )
            now = utc_now()
            updated = replace(
                case,
                assigned_reviewer=assignee_id.strip(),
                status=ReviewCaseStatus.ASSIGNED,
                version=case.version + 1,
                updated_at=now,
            )
            cp = self._audit.checkpoint_index()
            self._audit.append(
                actor_id=actor.actor_id,
                tenant_id=case.tenant_id,
                action=action,
                entity_type="REVIEW_CASE",
                entity_id=case_id,
                previous_state_ref=f"{case.status.value}@v{case.version}:{case.assigned_reviewer}",
                new_state_ref=f"{updated.status.value}@v{updated.version}:{assignee_id.strip()}",
                reason=reason,
                correlation_id=correlation_id,
                job_id=case.job_id,
                document_id=case.source_document_id,
                case_id=case_id,
            )
            return self._commit_locked(updated, cp)

    def change_priority(
        self,
        case_id: str,
        new_priority: int,
        *,
        actor: AuthenticatedReviewer,
        reason: str,
        expected_version: int | None = None,
        correlation_id: str = "corr_default",
    ) -> ReviewCase:
        if new_priority < 0 or new_priority > 1000:
            raise ProcessingError("Priority must be between 0 and 1000.", code=ErrorCode.CONFIGURATION_ERROR)  # noqa: E501
        with self._lock:
            case = self._get_case_locked(case_id)
            require_permission(
                actor, ReviewPermission.CHANGE_PRIORITY, case_tenant_id=case.tenant_id
            )
            self._check_version(case, expected_version)
            updated = replace(case, priority=new_priority, version=case.version + 1, updated_at=utc_now())  # noqa: E501
            cp = self._audit.checkpoint_index()
            self._audit.append(
                actor_id=actor.actor_id,
                tenant_id=case.tenant_id,
                action=AuditAction.CASE_PRIORITY_CHANGED,
                entity_type="REVIEW_CASE",
                entity_id=case_id,
                previous_state_ref=f"priority={case.priority}@v{case.version}",
                new_state_ref=f"priority={new_priority}@v{updated.version}",
                reason=reason,
                correlation_id=correlation_id,
                job_id=case.job_id,
                document_id=case.source_document_id,
                case_id=case_id,
            )
            return self._commit_locked(updated, cp)

    def open_case(
        self,
        case_id: str,
        *,
        actor: AuthenticatedReviewer,
        expected_version: int | None = None,
        correlation_id: str = "corr_default",
    ) -> ReviewCase:
        with self._lock:
            case = self._get_case_locked(case_id)
            require_permission(
                actor,
                ReviewPermission.VIEW_ASSIGNED,
                case_tenant_id=case.tenant_id,
                assigned_reviewer=case.assigned_reviewer,
                require_assignment_for_reviewer=True,
            )
            self._check_version(case, expected_version)
            if case.status is ReviewCaseStatus.IN_PROGRESS:
                return case
            self._check_transition(case.status, ReviewCaseStatus.IN_PROGRESS)
            updated = replace(
                case,
                status=ReviewCaseStatus.IN_PROGRESS,
                version=case.version + 1,
                updated_at=utc_now(),
            )
            cp = self._audit.checkpoint_index()
            self._audit.append(
                actor_id=actor.actor_id,
                tenant_id=case.tenant_id,
                action=AuditAction.CASE_OPENED,
                entity_type="REVIEW_CASE",
                entity_id=case_id,
                previous_state_ref=f"{case.status.value}@v{case.version}",
                new_state_ref=f"{updated.status.value}@v{updated.version}",
                reason="Reviewer opened case for active review.",
                correlation_id=correlation_id,
                job_id=case.job_id,
                document_id=case.source_document_id,
                case_id=case_id,
            )
            return self._commit_locked(updated, cp)

    def inspect_field_evidence(
        self,
        case_id: str,
        field_name: str,
        *,
        actor: AuthenticatedReviewer,
    ) -> SourceEvidenceView:
        with self._lock:
            case = self._get_case_locked(case_id)
            require_permission(
                actor,
                ReviewPermission.INSPECT_EVIDENCE,
                case_tenant_id=case.tenant_id,
                assigned_reviewer=case.assigned_reviewer,
                require_assignment_for_reviewer=True,
            )
            ev = self._evidence_maps[case_id].get(field_name)
            if ev is None:
                raise DataError(
                    f"No evidence entry for unsupported field '{field_name}'.",
                    code=ErrorCode.INVALID_IDENTIFIER,
                )
            return ev

    def review_field(
        self,
        case_id: str,
        field_name: str,
        status: FieldReviewStatus,
        *,
        actor: AuthenticatedReviewer,
        note: str = "",
        expected_version: int | None = None,
        correlation_id: str = "corr_default",
    ) -> ReviewCase:
        if field_name not in ALLOWED_HEADER_FIELDS:
            raise DataError(
                f"Unsupported field '{field_name}'.", code=ErrorCode.UNEXPECTED_DATA_TYPE
            )
        with self._lock:
            case = self._get_case_locked(case_id)
            require_permission(
                actor,
                ReviewPermission.SUBMIT_CORRECTION,
                case_tenant_id=case.tenant_id,
                assigned_reviewer=case.assigned_reviewer,
                require_assignment_for_reviewer=True,
            )
            self._check_version(case, expected_version)
            new_fields = dict(case.field_reviews)
            prev_st = new_fields.get(field_name)
            new_fields[field_name] = FieldReviewState(
                field_name=field_name, status=status, reviewer_id=actor.actor_id, note=note
            )
            updated = replace(
                case, field_reviews=new_fields, version=case.version + 1, updated_at=utc_now()
            )
            action = (
                AuditAction.FIELD_CONFIRMED
                if status is FieldReviewStatus.CONFIRMED
                else AuditAction.FIELD_REVIEWED
            )
            cp = self._audit.checkpoint_index()
            self._audit.append(
                actor_id=actor.actor_id,
                tenant_id=case.tenant_id,
                action=action,
                entity_type="FIELD",
                entity_id=f"{case_id}:{field_name}",
                previous_state_ref=prev_st.status.value if prev_st else None,
                new_state_ref=status.value,
                reason=note or f"Field marked {status.value}.",
                correlation_id=correlation_id,
                job_id=case.job_id,
                document_id=case.source_document_id,
                case_id=case_id,
            )
            return self._commit_locked(updated, cp)

    def submit_correction(
        self,
        case_id: str,
        target_ref: str,
        corrected_value: str | None,
        *,
        correction_type: CorrectionType,
        actor: AuthenticatedReviewer,
        reason: str,
        idempotency_key: str,
        expected_version: int | None = None,
        correlation_id: str = "corr_default",
    ) -> tuple[ReviewCase, FieldCorrectionRecord]:
        if not reason.strip() or not idempotency_key.strip():
            raise ProcessingError(
                "Correction requires non-empty reason and idempotency_key.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        with self._lock:
            case = self._get_case_locked(case_id)
            require_permission(
                actor,
                ReviewPermission.SUBMIT_CORRECTION,
                case_tenant_id=case.tenant_id,
                assigned_reviewer=case.assigned_reviewer,
                require_assignment_for_reviewer=True,
            )
            idem_tuple = (case_id, f"cor:{idempotency_key}")
            if idem_tuple in self._idem_results:
                cid = self._idem_results[idem_tuple]
                existing_cor = next(c for c in case.corrections if c.correction_id == cid)
                return case, existing_cor

            self._check_version(case, expected_version)
            typed_val, norm_str, _kind = parse_and_validate_correction_value(
                target_ref, corrected_value, correction_type, self._config.default_dex6_config
            )
            orig_rec = self._original_records[case_id]
            prev_rec = self._derived_records[case_id]
            if correction_type is CorrectionType.LINE_ITEM_CORRECTION:
                lid, lfield = target_ref.split(":", 1)
                li = next((x for x in orig_rec.line_items if x.line_item_id == lid), None)
                if li is None:
                    raise DataError(
                        f"Line item '{lid}' not found.", code=ErrorCode.INVALID_IDENTIFIER
                    )
                orig_raw = str(getattr(li, lfield)) if getattr(li, lfield) is not None else None
                prev_li = next(x for x in prev_rec.line_items if x.line_item_id == lid)
                prev_norm = (
                    str(getattr(prev_li, lfield)) if getattr(prev_li, lfield) is not None else None
                )
                ev_ref: str | None = li.source_row_id
                is_sens = False
            else:
                orig_ef = get_header_field(orig_rec, target_ref)
                prev_ef = get_header_field(prev_rec, target_ref)
                orig_raw = orig_ef.raw_value
                prev_norm = (
                    str(prev_ef.value) if prev_ef.value is not None else None
                )
                ev_ref = orig_ef.source_element_id
                is_sens = orig_ef.is_sensitive

            cor_id = make_correction_id(case_id, idempotency_key, target_ref)
            cor_rec = FieldCorrectionRecord(
                correction_id=cor_id,
                review_case_id=case_id,
                document_id=case.source_document_id,
                target_ref=target_ref,
                original_extracted_value=orig_raw,
                previous_normalised_value=prev_norm,
                corrected_value=corrected_value,
                corrected_normalised_value=norm_str,
                reviewer_id=actor.actor_id,
                reason=reason.strip(),
                source_evidence_ref=ev_ref,
                correction_type=correction_type,
                schema_version=orig_rec.document_info.schema_version,
                idempotency_key=idempotency_key,
                is_sensitive=is_sens,
            )

            sec_reasons = list(case.second_review_reasons)
            sec_req = case.second_review_required
            if self._config.second_review_on_vendor_change and target_ref in HIGH_RISK_VENDOR_FIELDS:  # noqa: E501
                sec_req = True
                sec_reasons.append(f"High-risk vendor/payment field '{target_ref}' modified.")
            if self._config.second_review_on_total_change and target_ref in HIGH_RISK_TOTAL_FIELDS:
                if isinstance(typed_val, Decimal):
                    prev_dec = Decimal(prev_norm) if prev_norm is not None else None
                    delta_ok = (
                        prev_dec is None
                        or abs(typed_val - prev_dec)
                        >= self._config.second_review_amount_delta_threshold
                    )
                    if delta_ok:
                        sec_req = True
                        sec_reasons.append(f"High-risk financial field '{target_ref}' modified.")

            new_fields = dict(case.field_reviews)
            if correction_type is not CorrectionType.LINE_ITEM_CORRECTION:
                mapped_st = {
                    CorrectionType.FIELD_MARKED_MISSING: FieldReviewStatus.MARKED_MISSING,
                    CorrectionType.FIELD_MARKED_NOT_APPLICABLE: (
                        FieldReviewStatus.MARKED_NOT_APPLICABLE
                    ),
                    CorrectionType.EXTRACTION_REJECTION: FieldReviewStatus.REJECTED,
                }.get(correction_type, FieldReviewStatus.CORRECTED)
                new_fields[target_ref] = FieldReviewState(
                    field_name=target_ref, status=mapped_st, reviewer_id=actor.actor_id, note=reason
                )

            updated = replace(
                case,
                field_reviews=new_fields,
                corrections=(*case.corrections, cor_rec),
                pending_revalidation=True,
                second_review_required=sec_req,
                second_review_reasons=tuple(dict.fromkeys(sec_reasons)),
                version=case.version + 1,
                updated_at=utc_now(),
            )
            cp = self._audit.checkpoint_index()
            self._audit.append(
                actor_id=actor.actor_id,
                tenant_id=case.tenant_id,
                action=AuditAction.VALUE_CORRECTED,
                entity_type="CORRECTION",
                entity_id=cor_id,
                previous_state_ref=f"{target_ref}:prev",
                new_state_ref=f"{target_ref}:corrected:{cor_id}",
                reason=reason.strip(),
                related_id=cor_id,
                correlation_id=correlation_id,
                job_id=case.job_id,
                document_id=case.source_document_id,
                case_id=case_id,
            )
            saved = self._commit_locked(updated, cp)
            self._idem_results[idem_tuple] = cor_id
            return saved, cor_rec

    def transition_exception(
        self,
        case_id: str,
        exception_id: str,
        target_status: ExceptionStatus,
        *,
        actor: AuthenticatedReviewer,
        reason: str,
        related_correction_id: str | None = None,
        supporting_evidence: str | None = None,
        expected_version: int | None = None,
        correlation_id: str = "corr_default",
    ) -> ReviewCase:
        if not reason.strip():
            raise ProcessingError(
                "Exception resolution requires a non-empty reason.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        with self._lock:
            case = self._get_case_locked(case_id)
            exc_state = case.exception_states.get(exception_id)
            if exc_state is None:
                raise DataError(
                    f"Exception '{exception_id}' not found in case '{case_id}'.",
                    code=ErrorCode.INVALID_IDENTIFIER,
                )

            is_critical = exc_state.severity == ValidationSeverity.CRITICAL.value
            if target_status is ExceptionStatus.WAIVED:
                req_perm = (
                    ReviewPermission.WAIVE_CRITICAL
                    if is_critical
                    else ReviewPermission.WAIVE_NON_CRITICAL
                )
            elif target_status is ExceptionStatus.OPEN and exc_state.status in {
                ExceptionStatus.RESOLVED,
                ExceptionStatus.WAIVED,
                ExceptionStatus.REJECTED,
            }:
                req_perm = ReviewPermission.REOPEN_CASE
            else:
                req_perm = ReviewPermission.RESOLVE_EXCEPTION

            require_permission(
                actor,
                req_perm,
                case_tenant_id=case.tenant_id,
                assigned_reviewer=case.assigned_reviewer,
                require_assignment_for_reviewer=True,
            )
            self._check_version(case, expected_version)

            # Allow controlled reopen from terminal exception statuses; otherwise enforce E7 map!
            is_reopen = target_status is ExceptionStatus.OPEN and exc_state.status in {
                ExceptionStatus.RESOLVED,
                ExceptionStatus.WAIVED,
                ExceptionStatus.REJECTED,
            }
            if not is_reopen and target_status not in ALLOWED_EXCEPTION_TRANSITIONS[exc_state.status]:  # noqa: E501
                raise ProcessingError(
                    f"Illegal exception transition: {exc_state.status.value} -> "
                    f"{target_status.value}",
                    code=ErrorCode.INVALID_STATE_TRANSITION,
                )

            if (
                target_status is ExceptionStatus.RESOLVED
                and related_correction_id is not None
                and case.pending_revalidation
            ):
                raise ProcessingError(
                    "Cannot mark exception RESOLVED while correction revalidation is pending.",
                    code=ErrorCode.INVALID_STATE_TRANSITION,
                )

            entry = ExceptionResolutionEntry(
                exception_id=exception_id,
                previous_status=exc_state.status,
                new_status=target_status,
                actor_id=actor.actor_id,
                reason=reason.strip(),
                related_correction_id=related_correction_id,
                supporting_evidence=supporting_evidence,
            )
            new_exc_states = dict(case.exception_states)
            new_exc_states[exception_id] = replace(
                exc_state, status=target_status, history=(*exc_state.history, entry)
            )
            sec_req = case.second_review_required
            sec_reasons = list(case.second_review_reasons)
            if (
                is_critical
                and target_status is ExceptionStatus.WAIVED
                and self._config.second_review_on_critical_waiver
            ):
                sec_req = True
                sec_reasons.append(f"Critical exception '{exception_id}' waived.")

            audit_map = {
                ExceptionStatus.ACKNOWLEDGED: AuditAction.EXCEPTION_ACKNOWLEDGED,
                ExceptionStatus.RESOLVED: AuditAction.EXCEPTION_RESOLVED,
                ExceptionStatus.WAIVED: AuditAction.EXCEPTION_WAIVED,
                ExceptionStatus.REJECTED: AuditAction.EXCEPTION_REJECTED,
                ExceptionStatus.OPEN: AuditAction.EXCEPTION_REOPENED,
            }
            updated = replace(
                case,
                exception_states=new_exc_states,
                second_review_required=sec_req,
                second_review_reasons=tuple(dict.fromkeys(sec_reasons)),
                version=case.version + 1,
                updated_at=utc_now(),
            )
            cp = self._audit.checkpoint_index()
            self._audit.append(
                actor_id=actor.actor_id,
                tenant_id=case.tenant_id,
                action=audit_map.get(target_status, AuditAction.EXCEPTION_ACKNOWLEDGED),
                entity_type="EXCEPTION",
                entity_id=exception_id,
                previous_state_ref=exc_state.status.value,
                new_state_ref=target_status.value,
                reason=reason.strip(),
                related_id=related_correction_id,
                correlation_id=correlation_id,
                job_id=case.job_id,
                document_id=case.source_document_id,
                case_id=case_id,
            )
            return self._commit_locked(updated, cp)

    def run_revalidation(
        self,
        case_id: str,
        *,
        actor: AuthenticatedReviewer,
        reference_today: date | None = None,
        correlation_id: str = "corr_default",
    ) -> tuple[ReviewCase, DocumentValidationReport]:
        """Run fresh DEX-6 validation over derived record while preserving prior runs."""
        with self._lock:
            case = self._get_case_locked(case_id)
            require_permission(
                actor,
                ReviewPermission.SUBMIT_CORRECTION,
                case_tenant_id=case.tenant_id,
                assigned_reviewer=case.assigned_reviewer,
                require_assignment_for_reviewer=True,
            )
            prev_report = self._validation_history[case_id][-1]
            derived_rec, new_report, link = revalidate_after_corrections(
                self._original_records[case_id],
                prev_report,
                case.corrections,
                dex6_cfg=self._config.default_dex6_config,
                reference_today=reference_today,
            )
            # Reconcile exception states non-destructively (keep resolved/waived history!).
            new_exc_states = dict(case.exception_states)
            for eid in link.resolved_exception_ids:
                if eid in new_exc_states and new_exc_states[eid].status not in {
                    ExceptionStatus.RESOLVED,
                    ExceptionStatus.WAIVED,
                }:
                    es = new_exc_states[eid]
                    entry = ExceptionResolutionEntry(
                        exception_id=eid,
                        previous_status=es.status,
                        new_status=ExceptionStatus.RESOLVED,
                        actor_id=actor.actor_id,
                        reason=(
                            f"Resolved by DEX-6 revalidation run {new_report.validation_run_id}."
                        ),
                    )
                    new_exc_states[eid] = replace(
                        es, status=ExceptionStatus.RESOLVED, history=(*es.history, entry)
                    )
            for e in new_report.exceptions:
                if e.exception_id not in new_exc_states:
                    new_exc_states[e.exception_id] = ExceptionCaseState(
                        exception_id=e.exception_id,
                        severity=e.severity.value,
                        category=e.category.value,
                        field_or_line_ref=e.field_or_line_ref,
                        status=e.status,
                    )
            updated = replace(
                case,
                validation_run_id=new_report.validation_run_id,
                exception_states=new_exc_states,
                pending_revalidation=False,
                revalidation_history=(*case.revalidation_history, link),
                latest_validation_status=new_report.final_status,
                version=case.version + 1,
                updated_at=utc_now(),
            )
            cp = self._audit.checkpoint_index()
            self._audit.append(
                actor_id=actor.actor_id,
                tenant_id=case.tenant_id,
                action=AuditAction.REVALIDATION_COMPLETED,
                entity_type="VALIDATION_RUN",
                entity_id=new_report.validation_run_id,
                previous_state_ref=prev_report.validation_run_id,
                new_state_ref=new_report.final_status.value,
                reason=(
                    f"Revalidated {len(case.corrections)} correction(s); "
                    f"resolved={len(link.resolved_exception_ids)}, "
                    f"new={len(link.new_exception_ids)}."
                ),
                correlation_id=correlation_id,
                job_id=case.job_id,
                document_id=case.source_document_id,
                case_id=case_id,
            )
            saved = self._commit_locked(updated, cp)
            self._derived_records[case_id] = derived_rec
            self._validation_history[case_id].append(new_report)
            return saved, new_report

    def submit_decision(
        self,
        case_id: str,
        decision: ReviewDecisionKind,
        *,
        actor: AuthenticatedReviewer,
        reason: str,
        idempotency_key: str,
        expected_version: int | None = None,
        correlation_id: str = "corr_default",
    ) -> ReviewCase:
        if not reason.strip() or not idempotency_key.strip():
            raise ProcessingError(
                "Decision requires non-empty reason and idempotency_key.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        with self._lock:
            case = self._get_case_locked(case_id)
            idem_tuple = (case_id, f"dec:{idempotency_key}")
            if idem_tuple in self._idem_results:
                return case

            is_second = case.status is ReviewCaseStatus.PENDING_SECOND_REVIEW
            req_perm = (
                ReviewPermission.SECOND_REVIEW if is_second else ReviewPermission.SUBMIT_DECISION
            )
            require_permission(
                actor,
                req_perm,
                case_tenant_id=case.tenant_id,
                assigned_reviewer=case.assigned_reviewer,
                require_assignment_for_reviewer=not is_second,
            )
            self._check_version(case, expected_version)

            if is_second and not self._config.allow_self_second_review:
                if case.decision_history and case.decision_history[-1].actor_id == actor.actor_id:
                    raise SecurityError(
                        "Second review must be performed by a different authorised reviewer.",
                        code=ErrorCode.ACCESS_VIOLATION,
                    )

            unresolved_critical = [
                es.exception_id
                for es in case.exception_states.values()
                if es.severity == ValidationSeverity.CRITICAL.value
                and es.status
                not in {
                    ExceptionStatus.RESOLVED,
                    ExceptionStatus.WAIVED,
                    ExceptionStatus.REJECTED,
                }
            ]
            has_warnings = any(
                es.status not in {ExceptionStatus.RESOLVED, ExceptionStatus.REJECTED}
                for es in case.exception_states.values()
            )
            now = utc_now()
            dec_rec = ReviewDecisionRecord(
                decision_id=_det_decision_id(case_id, decision, idempotency_key),
                decision=decision,
                actor_id=actor.actor_id,
                reason=reason.strip(),
                is_second_review=is_second,
                case_version_at_decision=case.version,
            )

            if decision is ReviewDecisionKind.APPROVE:
                if case.pending_revalidation:
                    raise ProcessingError(
                        "Cannot approve while corrections await DEX-6 revalidation.",
                        code=ErrorCode.INVALID_STATE_TRANSITION,
                    )
                if unresolved_critical:
                    raise ProcessingError(
                        f"Approval blocked by {len(unresolved_critical)} unresolved CRITICAL "
                        "exception(s).",
                        code=ErrorCode.INVALID_STATE_TRANSITION,
                    )
                if case.second_review_required and not is_second:
                    target_status = ReviewCaseStatus.PENDING_SECOND_REVIEW
                    outcome = ReviewCompletionOutcome.REVIEW_INCOMPLETE
                    rel_elig = ReleaseEligibilityStatus.NOT_ELIGIBLE
                    rel_reasons = ("Second review required before approval.",)
                    action = AuditAction.SECOND_REVIEW_REQUESTED
                else:
                    target_status = ReviewCaseStatus.APPROVED
                    outcome = (
                        ReviewCompletionOutcome.REVIEW_COMPLETED_WITH_WARNINGS
                        if has_warnings
                        else ReviewCompletionOutcome.REVIEW_COMPLETED_APPROVED
                    )
                    # Approval NEVER implies automatic customer delivery!
                    if case.latest_validation_status in {
                        ValidationOverallStatus.PASS,
                        ValidationOverallStatus.PASS_WITH_WARNINGS,
                    } or not unresolved_critical:
                        rel_elig = ReleaseEligibilityStatus.ELIGIBLE_FOR_RELEASE_GATE
                        rel_reasons = (
                            "Approved & cleared release gate; separate delivery step still required.",  # noqa: E501
                        )
                    else:
                        rel_elig = ReleaseEligibilityStatus.NOT_ELIGIBLE
                        rel_reasons = ("Validation gate not satisfied.",)
                    action = AuditAction.REVIEW_APPROVED
            elif decision is ReviewDecisionKind.REQUEST_SECOND_REVIEW:
                target_status = ReviewCaseStatus.PENDING_SECOND_REVIEW
                outcome = ReviewCompletionOutcome.REVIEW_INCOMPLETE
                rel_elig = ReleaseEligibilityStatus.NOT_ELIGIBLE
                rel_reasons = ("Awaiting second review.",)
                action = AuditAction.SECOND_REVIEW_REQUESTED
            elif decision is ReviewDecisionKind.RETURN_FOR_CORRECTION:
                target_status = ReviewCaseStatus.RETURNED_FOR_CORRECTION
                outcome = ReviewCompletionOutcome.REVIEW_INCOMPLETE
                rel_elig = ReleaseEligibilityStatus.NOT_ELIGIBLE
                rel_reasons = ("Returned for further correction.",)
                action = AuditAction.RETURNED_FOR_CORRECTION
            else:  # REJECT or MARK_UNUSABLE
                target_status = ReviewCaseStatus.REJECTED
                outcome = (
                    ReviewCompletionOutcome.REVIEW_BLOCKED
                    if decision is ReviewDecisionKind.MARK_UNUSABLE
                    else ReviewCompletionOutcome.REVIEW_REJECTED
                )
                rel_elig = ReleaseEligibilityStatus.NOT_ELIGIBLE
                rel_reasons = (f"Document decision: {decision.value}.",)
                action = AuditAction.REVIEW_REJECTED

            self._check_transition(case.status, target_status)
            completed_at = (
                now
                if target_status in {ReviewCaseStatus.APPROVED, ReviewCaseStatus.REJECTED}
                else None
            )
            updated = replace(
                case,
                status=target_status,
                decision_history=(*case.decision_history, dec_rec),
                completion_outcome=outcome,
                release_eligibility=rel_elig,
                release_reasons=rel_reasons,
                completed_at=completed_at,
                version=case.version + 1,
                updated_at=now,
            )
            cp = self._audit.checkpoint_index()
            self._audit.append(
                actor_id=actor.actor_id,
                tenant_id=case.tenant_id,
                action=action,
                entity_type="REVIEW_CASE",
                entity_id=case_id,
                previous_state_ref=f"{case.status.value}@v{case.version}",
                new_state_ref=f"{target_status.value}@v{updated.version}",
                reason=reason.strip(),
                related_id=dec_rec.decision_id,
                correlation_id=correlation_id,
                job_id=case.job_id,
                document_id=case.source_document_id,
                case_id=case_id,
            )
            saved = self._commit_locked(updated, cp)
            self._idem_results[idem_tuple] = dec_rec.decision_id
            return saved

    def reopen_case(
        self,
        case_id: str,
        *,
        actor: AuthenticatedReviewer,
        reason: str,
        expected_version: int | None = None,
        correlation_id: str = "corr_default",
    ) -> ReviewCase:
        with self._lock:
            case = self._get_case_locked(case_id)
            require_permission(actor, ReviewPermission.REOPEN_CASE, case_tenant_id=case.tenant_id)
            self._check_version(case, expected_version)
            self._check_transition(case.status, ReviewCaseStatus.IN_PROGRESS)
            updated = replace(
                case,
                status=ReviewCaseStatus.IN_PROGRESS,
                completion_outcome=ReviewCompletionOutcome.REVIEW_INCOMPLETE,
                release_eligibility=ReleaseEligibilityStatus.NOT_ELIGIBLE,
                release_reasons=("Case reopened for review.",),
                completed_at=None,
                version=case.version + 1,
                updated_at=utc_now(),
            )
            cp = self._audit.checkpoint_index()
            self._audit.append(
                actor_id=actor.actor_id,
                tenant_id=case.tenant_id,
                action=AuditAction.CASE_REOPENED,
                entity_type="REVIEW_CASE",
                entity_id=case_id,
                previous_state_ref=f"{case.status.value}@v{case.version}",
                new_state_ref=f"{updated.status.value}@v{updated.version}",
                reason=reason,
                correlation_id=correlation_id,
                job_id=case.job_id,
                document_id=case.source_document_id,
                case_id=case_id,
            )
            return self._commit_locked(updated, cp)

    def close_case(
        self,
        case_id: str,
        *,
        actor: AuthenticatedReviewer,
        reason: str,
        expected_version: int | None = None,
        correlation_id: str = "corr_default",
    ) -> ReviewCase:
        with self._lock:
            case = self._get_case_locked(case_id)
            require_permission(actor, ReviewPermission.ASSIGN_CASE, case_tenant_id=case.tenant_id)
            self._check_version(case, expected_version)
            self._check_transition(case.status, ReviewCaseStatus.CLOSED)
            updated = replace(
                case,
                status=ReviewCaseStatus.CLOSED,
                version=case.version + 1,
                updated_at=utc_now(),
            )
            cp = self._audit.checkpoint_index()
            self._audit.append(
                actor_id=actor.actor_id,
                tenant_id=case.tenant_id,
                action=AuditAction.CASE_CLOSED,
                entity_type="REVIEW_CASE",
                entity_id=case_id,
                previous_state_ref=f"{case.status.value}@v{case.version}",
                new_state_ref=f"{updated.status.value}@v{updated.version}",
                reason=reason,
                correlation_id=correlation_id,
                job_id=case.job_id,
                document_id=case.source_document_id,
                case_id=case_id,
            )
            return self._commit_locked(updated, cp)

    def get_audit_history(
        self,
        *,
        actor: AuthenticatedReviewer,
        case_id: str | None = None,
        document_id: str | None = None,
        job_id: str | None = None,
        actor_id: str | None = None,
    ) -> tuple[AuditEventRecord, ...]:
        require_permission(actor, ReviewPermission.VIEW_AUDIT)
        tenant_scope = None if actor.role is ReviewRole.ADMINISTRATOR else actor.tenant_id
        return self._audit.query(
            tenant_id=tenant_scope,
            case_id=case_id,
            document_id=document_id,
            job_id=job_id,
            actor_id=actor_id,
        )

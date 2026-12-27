"""Duplicate indicators, exception builder, quality scoring & review advisor (DEX-6).

Duplicate detection is strictly limited to the available batch / explicit reference scope
(`scope="BATCH_ONLY"`). Never claims global historical customer deduplication and never
deletes, merges, or rejects documents automatically.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from decimal import Decimal

from workora_engine.exceptions.models import ExceptionStatus
from workora_engine.services.document_extraction.dex5_models import CanonicalInvoiceRecord
from workora_engine.services.document_extraction.dex6_models import (
    Dex6Config,
    Dex6ExceptionCategory,
    DocumentQualityAssessment,
    DuplicateIndicator,
    DuplicateIndicatorKind,
    FieldValidationResult,
    LineItemValidationResult,
    ReviewRecommendation,
    ValidationCheckResult,
    ValidationDimensionResult,
    ValidationExceptionRecord,
    ValidationFieldStatus,
    ValidationOverallStatus,
    ValidationSeverity,
)


def _norm_txt(val: str | None) -> str:
    return " ".join((val or "").strip().lower().split())


def _det_exc_id(doc_id: str, rule_id: str, ref: str, actual: str | None) -> str:
    seed = f"{doc_id}:{rule_id}:{ref}:{actual or ''}"
    return f"exc_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]}"


def _line_sig(rec: CanonicalInvoiceRecord) -> tuple[str, ...]:
    return tuple(
        sorted(
            f"{_norm_txt(li.description)}|{li.line_total or ''}"
            for li in rec.line_items
            if li.description or li.line_total is not None
        )
    )


def detect_duplicate_indicators(
    target: CanonicalInvoiceRecord,
    peers: Sequence[CanonicalInvoiceRecord],
    cfg: Dex6Config,
) -> tuple[DuplicateIndicator, ...]:
    """Compare `target` against `peers` inside available batch scope (`BATCH_ONLY`)."""
    if not cfg.enable_duplicate_detection:
        return ()

    indicators: list[DuplicateIndicator] = []
    t_vendor = _norm_txt(target.vendor_info.vendor_name.value)
    t_inv_no = _norm_txt(target.references.invoice_number.value)
    t_total = target.financials.total_amount.value
    t_date = target.dates.invoice_date.value
    t_cur = _norm_txt(target.financials.currency.value)
    t_lines = _line_sig(target)

    for peer in peers:
        if (
            peer.document_info.derived_document_id == target.document_info.derived_document_id
            and peer.document_info.extraction_id == target.document_info.extraction_id
        ):
            continue

        p_vendor = _norm_txt(peer.vendor_info.vendor_name.value)
        p_inv_no = _norm_txt(peer.references.invoice_number.value)
        p_total = peer.financials.total_amount.value
        p_date = peer.dates.invoice_date.value
        p_cur = _norm_txt(peer.financials.currency.value)
        p_lines = _line_sig(peer)

        same_sha = (
            bool(target.source_sha256)
            and target.source_sha256 == peer.source_sha256
            and target.document_info.document_id != peer.document_info.document_id
        )
        if same_sha:
            indicators.append(
                DuplicateIndicator(
                    indicator_kind=DuplicateIndicatorKind.EXACT_DUPLICATE_DOCUMENT,
                    matched_document_id=peer.document_info.document_id,
                    matched_derived_document_id=peer.document_info.derived_document_id,
                    matched_extraction_id=peer.document_info.extraction_id,
                    evidence="Identical source file SHA-256 content hash within batch.",
                    matching_fields=("source_sha256",),
                    scope="BATCH_ONLY",
                )
            )
            continue

        if t_vendor and t_inv_no and t_vendor == p_vendor and t_inv_no == p_inv_no:
            indicators.append(
                DuplicateIndicator(
                    indicator_kind=DuplicateIndicatorKind.DUPLICATE_REFERENCE,
                    matched_document_id=peer.document_info.document_id,
                    matched_derived_document_id=peer.document_info.derived_document_id,
                    matched_extraction_id=peer.document_info.extraction_id,
                    evidence=(
                        "Same vendor and invoice number "
                        f"('{target.references.invoice_number.value}') within batch scope."
                    ),
                    matching_fields=("vendor_name", "invoice_number"),
                    scope="BATCH_ONLY",
                )
            )
            continue

        if t_inv_no and p_inv_no and t_inv_no == p_inv_no:
            if not t_vendor or not p_vendor:
                indicators.append(
                    DuplicateIndicator(
                        indicator_kind=DuplicateIndicatorKind.AMBIGUOUS_DUPLICATE,
                        matched_document_id=peer.document_info.document_id,
                        matched_derived_document_id=peer.document_info.derived_document_id,
                        matched_extraction_id=peer.document_info.extraction_id,
                        evidence=(
                            "Matching invoice number with missing vendor on one or both records."
                        ),
                        matching_fields=("invoice_number",),
                        scope="BATCH_ONLY",
                    )
                )
            # Same invoice number from DIFFERENT vendors is NOT automatically duplicate!
            continue

        same_amt = (
            isinstance(t_total, Decimal)
            and isinstance(p_total, Decimal)
            and abs(t_total - p_total) <= cfg.duplicate_amount_tolerance
        )
        same_cur = bool(t_cur and p_cur and t_cur == p_cur)
        same_date = t_date is not None and p_date is not None and t_date == p_date
        same_lines = bool(t_lines and p_lines and t_lines == p_lines)

        if t_vendor and p_vendor and t_vendor == p_vendor and same_amt and same_cur and same_date:
            indicators.append(
                DuplicateIndicator(
                    indicator_kind=DuplicateIndicatorKind.POSSIBLE_DUPLICATE_DOCUMENT,
                    matched_document_id=peer.document_info.document_id,
                    matched_derived_document_id=peer.document_info.derived_document_id,
                    matched_extraction_id=peer.document_info.extraction_id,
                    evidence=(
                        "Same vendor, total amount (within tolerance), currency, and invoice date "
                        "with different invoice numbers."
                    ),
                    matching_fields=("vendor_name", "total_amount", "currency", "invoice_date"),
                    scope="BATCH_ONLY",
                )
            )
        elif (
            t_vendor
            and p_vendor
            and t_vendor == p_vendor
            and ((same_amt and same_cur) or same_lines)
        ):
            mf = ["vendor_name"]
            if same_amt and same_cur:
                mf.extend(["total_amount", "currency"])
            if same_lines:
                mf.append("line_items")
            indicators.append(
                DuplicateIndicator(
                    indicator_kind=DuplicateIndicatorKind.SIMILAR_DOCUMENT,
                    matched_document_id=peer.document_info.document_id,
                    matched_derived_document_id=peer.document_info.derived_document_id,
                    matched_extraction_id=peer.document_info.extraction_id,
                    evidence="Similar vendor invoice metadata or repeated line-item pattern.",
                    matching_fields=tuple(mf),
                    scope="BATCH_ONLY",
                )
            )

    if not indicators:
        indicators.append(
            DuplicateIndicator(
                indicator_kind=DuplicateIndicatorKind.NOT_DUPLICATE,
                matched_document_id=None,
                matched_derived_document_id=None,
                matched_extraction_id=None,
                evidence="No duplicate indicators detected within available batch scope.",
                scope="BATCH_ONLY",
            )
        )
    return tuple(indicators)


def build_exceptions(
    rec: CanonicalInvoiceRecord,
    field_results: Sequence[FieldValidationResult],
    all_checks: Sequence[ValidationCheckResult],
    line_results: Sequence[LineItemValidationResult],
    dup_indicators: Sequence[DuplicateIndicator],
) -> tuple[ValidationExceptionRecord, ...]:
    """Build deterministic structured exception records (never marked RESOLVED automatically)."""
    doc_id = rec.document_info.document_id
    ddoc_id = rec.document_info.derived_document_id
    excs: list[ValidationExceptionRecord] = []

    for fr in field_results:
        if fr.status in {
            ValidationFieldStatus.VALID,
            ValidationFieldStatus.NOT_APPLICABLE,
            ValidationFieldStatus.NOT_ASSESSED,
        }:
            continue
        if fr.status is ValidationFieldStatus.VALID_WITH_WARNING and (
            fr.severity is ValidationSeverity.INFO
        ):
            continue
        cat_map = {
            ValidationFieldStatus.MISSING: Dex6ExceptionCategory.REQUIRED_FIELD_MISSING,
            ValidationFieldStatus.AMBIGUOUS: Dex6ExceptionCategory.AMBIGUOUS_EXTRACTION,
            ValidationFieldStatus.INVALID: Dex6ExceptionCategory.INVALID_FIELD,
            ValidationFieldStatus.REVIEW_REQUIRED: Dex6ExceptionCategory.AMBIGUOUS_EXTRACTION,
            ValidationFieldStatus.VALID_WITH_WARNING: (
                Dex6ExceptionCategory.SOURCE_EVIDENCE_MISSING
                if not fr.has_source_evidence
                else Dex6ExceptionCategory.AMBIGUOUS_EXTRACTION
            ),
        }
        exc_status = (
            ExceptionStatus.REVIEW_REQUIRED
            if fr.status in {
                ValidationFieldStatus.AMBIGUOUS,
                ValidationFieldStatus.REVIEW_REQUIRED,
                ValidationFieldStatus.MISSING,
                ValidationFieldStatus.INVALID,
            }
            else ExceptionStatus.OPEN
        )
        excs.append(
            ValidationExceptionRecord(
                exception_id=_det_exc_id(ddoc_id, fr.rule_id, fr.field_name, fr.normalised_value),
                document_id=doc_id,
                derived_document_id=ddoc_id,
                field_or_line_ref=fr.field_name,
                category=cat_map[fr.status],
                severity=fr.severity,
                description=fr.message,
                rule_id=fr.rule_id,
                recommended_action=f"Review '{fr.field_name}' against source document.",
                actual_value=fr.normalised_value or fr.raw_value,
                source_evidence=fr.evidence_snippet,
                status=exc_status,
                is_sensitive=fr.is_sensitive,
            )
        )

    all_check_seq: list[tuple[str, ValidationCheckResult]] = [
        (c.check_id, c) for c in all_checks
    ] + [
        (f"{li.line_item_id}:{c.check_id}", c)
        for li in line_results
        for c in li.checks
    ]
    for ref, chk in all_check_seq:
        if chk.status in {
            ValidationFieldStatus.VALID,
            ValidationFieldStatus.NOT_APPLICABLE,
            ValidationFieldStatus.NOT_ASSESSED,
        }:
            continue
        if chk.status is ValidationFieldStatus.VALID_WITH_WARNING and (
            chk.severity is ValidationSeverity.INFO
        ):
            continue
        cat = chk.category or Dex6ExceptionCategory.VALIDATION_NOT_POSSIBLE
        exc_status = (
            ExceptionStatus.REVIEW_REQUIRED
            if chk.severity in {ValidationSeverity.CRITICAL, ValidationSeverity.HIGH}
            or chk.status is ValidationFieldStatus.REVIEW_REQUIRED
            else ExceptionStatus.OPEN
        )
        excs.append(
            ValidationExceptionRecord(
                exception_id=_det_exc_id(ddoc_id, chk.rule_id, ref, chk.actual_value),
                document_id=doc_id,
                derived_document_id=ddoc_id,
                field_or_line_ref=ref,
                category=cat,
                severity=chk.severity,
                description=chk.message,
                rule_id=chk.rule_id,
                recommended_action=chk.recommended_action or "Inspect source evidence manually.",
                expected_value=chk.expected_value,
                actual_value=chk.actual_value,
                difference=chk.difference,
                source_evidence=", ".join(r for r in chk.source_refs if r) or None,
                status=exc_status,
            )
        )

    for dup in dup_indicators:
        if dup.indicator_kind is DuplicateIndicatorKind.NOT_DUPLICATE:
            continue
        sev = (
            ValidationSeverity.HIGH
            if dup.indicator_kind in {
                DuplicateIndicatorKind.EXACT_DUPLICATE_DOCUMENT,
                DuplicateIndicatorKind.DUPLICATE_REFERENCE,
            }
            else ValidationSeverity.MEDIUM
        )
        excs.append(
            ValidationExceptionRecord(
                exception_id=_det_exc_id(
                    ddoc_id, "duplicate_indicator", dup.indicator_kind.value,
                    dup.matched_derived_document_id,
                ),
                document_id=doc_id,
                derived_document_id=ddoc_id,
                field_or_line_ref=dup.matched_derived_document_id or "document",
                category=Dex6ExceptionCategory.DUPLICATE_INDICATOR,
                severity=sev,
                description=dup.evidence,
                rule_id=f"dup_{dup.indicator_kind.value.lower()}",
                recommended_action="Confirm whether document is a duplicate before downstream use.",
                actual_value=dup.matched_document_id,
                source_evidence=", ".join(dup.matching_fields),
                status=ExceptionStatus.REVIEW_REQUIRED,
            )
        )

    return tuple(excs)


def _count_status(statuses: Sequence[ValidationFieldStatus]) -> tuple[int, int, int]:
    """Return `(assessed, passed, failed)` excluding `NOT_ASSESSED`/`NOT_APPLICABLE`."""
    assessed = 0
    passed = 0
    failed = 0
    for st in statuses:
        if st in {ValidationFieldStatus.NOT_ASSESSED, ValidationFieldStatus.NOT_APPLICABLE}:
            continue
        assessed += 1
        if st in {ValidationFieldStatus.VALID, ValidationFieldStatus.VALID_WITH_WARNING}:
            passed += 1
        else:
            failed += 1
    return assessed, passed, failed


def assess_quality_and_review(
    rec: CanonicalInvoiceRecord,
    field_results: Sequence[FieldValidationResult],
    financial_checks: Sequence[ValidationCheckResult],
    tax_checks: Sequence[ValidationCheckResult],
    line_results: Sequence[LineItemValidationResult],
    date_ref_checks: Sequence[ValidationCheckResult],
    currency_sign_checks: Sequence[ValidationCheckResult],
    cross_checks: Sequence[ValidationCheckResult],
    dup_indicators: Sequence[DuplicateIndicator],
    exceptions: Sequence[ValidationExceptionRecord],
    cfg: Dex6Config,
) -> tuple[DocumentQualityAssessment, ReviewRecommendation, tuple[str, ...]]:
    """Compute transparent 7-dimension quality assessment and advisory review recommendation."""
    del rec
    req_field_statuses = [
        f.status for f in field_results
        if f.status is not ValidationFieldStatus.NOT_ASSESSED
        and f.status is not ValidationFieldStatus.NOT_APPLICABLE
    ]
    extracted_with_ev = [
        ValidationFieldStatus.VALID if f.has_source_evidence else ValidationFieldStatus.INVALID
        for f in field_results
        if f.raw_value is not None or f.normalised_value is not None
    ]
    dup_statuses = [
        ValidationFieldStatus.VALID
        if d.indicator_kind is DuplicateIndicatorKind.NOT_DUPLICATE
        else ValidationFieldStatus.REVIEW_REQUIRED
        for d in dup_indicators
    ]
    integrity_statuses = dup_statuses + [c.status for c in cross_checks]
    rel_statuses = [
        f.status
        for f in field_results
        if f.status in {
            ValidationFieldStatus.VALID,
            ValidationFieldStatus.VALID_WITH_WARNING,
            ValidationFieldStatus.AMBIGUOUS,
            ValidationFieldStatus.INVALID,
            ValidationFieldStatus.REVIEW_REQUIRED,
        }
    ]
    fin_all = list(financial_checks) + list(currency_sign_checks) + list(date_ref_checks)
    li_statuses = [li.status for li in line_results]

    dim_counts: dict[str, tuple[int, int, int]] = {
        "field_completeness": _count_status(req_field_statuses),
        "extraction_reliability": _count_status(rel_statuses),
        "financial_consistency": _count_status([c.status for c in fin_all]),
        "tax_consistency": _count_status([c.status for c in tax_checks]),
        "line_item_completeness": _count_status(li_statuses),
        "document_integrity": _count_status(integrity_statuses),
        "source_evidence_coverage": _count_status(extracted_with_ev),
    }

    crit_cnt = sum(1 for e in exceptions if e.severity is ValidationSeverity.CRITICAL)
    high_cnt = sum(1 for e in exceptions if e.severity is ValidationSeverity.HIGH)
    med_cnt = sum(1 for e in exceptions if e.severity is ValidationSeverity.MEDIUM)
    warn_cnt = sum(
        1 for e in exceptions
        if e.severity in {ValidationSeverity.LOW, ValidationSeverity.MEDIUM}
    )

    dim_results: list[ValidationDimensionResult] = []
    unassessed: list[str] = []
    weighted_sum = 0.0
    active_weight = 0.0
    weights_used: dict[str, float] = {}

    for dim_name, (assessed, passed, failed) in dim_counts.items():
        w = float(cfg.dimension_weights.get(dim_name, 0.0))
        if assessed == 0:
            applicable = False
            sufficient = False
            score: float | None = None
            unassessed.append(dim_name)
            note = "No checks assessed; excluded from weighted score (NOT_ASSESSED != VALID)."
        elif assessed < cfg.min_coverage_checks:
            applicable = True
            sufficient = False
            score = None
            unassessed.append(dim_name)
            note = (
                f"Insufficient coverage ({assessed} < min_coverage_checks="
                f"{cfg.min_coverage_checks}); excluded from overall score."
            )
        else:
            applicable = True
            sufficient = True
            score = (passed / assessed) * 100.0
            note = f"{passed}/{assessed} checks passed."
            if w > 0.0:
                weighted_sum += score * w
                active_weight += w
                weights_used[dim_name] = w

        dim_results.append(
            ValidationDimensionResult(
                dimension=dim_name,
                applicable=applicable,
                sufficient_coverage=sufficient,
                assessed_checks=assessed,
                passed_checks=passed,
                failed_checks=failed,
                score=score,
                weight=w,
                critical_failures=crit_cnt if dim_name == "financial_consistency" else 0,
                notes=note,
            )
        )

    if active_weight > 0.0:
        overall_score: float | None = weighted_sum / active_weight
        weights_norm = {k: v / active_weight for k, v in weights_used.items()}
    else:
        overall_score = None
        weights_norm = {}

    if crit_cnt > 0:
        overall_status = ValidationOverallStatus.FAILED
    elif overall_score is None:
        overall_status = ValidationOverallStatus.NOT_ASSESSED
    elif high_cnt > 0 or overall_score < cfg.warning_score_threshold:
        overall_status = ValidationOverallStatus.REVIEW_REQUIRED
    elif warn_cnt > 0 or overall_score < cfg.pass_score_threshold:
        overall_status = ValidationOverallStatus.PASS_WITH_WARNINGS
    else:
        overall_status = ValidationOverallStatus.PASS

    reasons: list[str] = []
    has_unusable = any(
        e.category is Dex6ExceptionCategory.DOCUMENT_STRUCTURE_ERROR
        and e.severity is ValidationSeverity.CRITICAL
        for e in exceptions
    )
    if has_unusable:
        review_rec = ReviewRecommendation.DOCUMENT_UNUSABLE
        reasons.append("Critical document structure failure makes automated processing unusable.")
    elif crit_cnt > 0 or high_cnt > 0 or overall_status is ValidationOverallStatus.REVIEW_REQUIRED:
        review_rec = ReviewRecommendation.REVIEW_REQUIRED
        if crit_cnt > 0:
            reasons.append(f"{crit_cnt} critical validation exception(s) detected.")
        if high_cnt > 0:
            reasons.append(f"{high_cnt} high-severity validation exception(s) detected.")
        if overall_score is not None and overall_score < cfg.warning_score_threshold:
            reasons.append(f"Overall score ({overall_score:.1f}) below warning threshold.")
    elif med_cnt > 0 or any(
        e.severity is ValidationSeverity.LOW for e in exceptions
    ) or overall_status is ValidationOverallStatus.PASS_WITH_WARNINGS:
        review_rec = ReviewRecommendation.REVIEW_RECOMMENDED
        reasons.append(
            "Non-critical warnings or ambiguous indicators warrant reviewer confirmation."
        )
    elif overall_status is ValidationOverallStatus.NOT_ASSESSED:
        review_rec = ReviewRecommendation.REVIEW_REQUIRED
        reasons.append("Insufficient assessed checks; document cannot auto-pass.")
    else:
        review_rec = ReviewRecommendation.NO_REVIEW_REQUIRED

    formula = (
        "dimension_score = (passed / assessed) * 100 when assessed >= min_coverage_checks; "
        "overall_score = sum(dim_score * norm_weight) over sufficiently covered dimensions; "
        "CRITICAL exception always forces FAILED regardless of overall_score."
    )
    quality = DocumentQualityAssessment(
        overall_status=overall_status,
        overall_score=overall_score,
        formula=formula,
        weights_normalised=weights_norm,
        dimensions=tuple(dim_results),
        unassessed_dimensions=tuple(unassessed),
        critical_exception_count=crit_cnt,
        high_exception_count=high_cnt,
    )
    return quality, review_rec, tuple(reasons)

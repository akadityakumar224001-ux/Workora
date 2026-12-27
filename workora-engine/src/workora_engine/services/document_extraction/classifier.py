"""Evidence-based, versioned business document classifier (DEX-4).

Deterministic rules run first and never fabricate probability/confidence scores (`None`).
Optional local ML classifiers are strictly replaceable and disabled by default.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final, Protocol

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.services.document_extraction.dex4_models import (
    ClassificationEvidence,
    ClassificationResult,
    ClassificationRule,
    ClassificationStatus,
    Dex4Config,
    DocumentCategory,
    LayoutElement,
)

CLASSIFIER_NAME: Final[str] = "workora_deterministic_rule_classifier"
CLASSIFIER_VERSION: Final[str] = "1.0.0"

DEFAULT_CLASSIFICATION_RULES: Final[tuple[ClassificationRule, ...]] = (
    # CREDIT_NOTE (higher title weight than generic invoice mentions)
    ClassificationRule(
        "cn_title", DocumentCategory.CREDIT_NOTE, r"\bcredit\s+(?:note|memo(?:randum)?)\b",
        "TITLE", 5.0, is_strong=True, requires_top_band=True,
    ),
    ClassificationRule(
        "cn_term", DocumentCategory.CREDIT_NOTE, r"\bcredit\s+note\s*(?:no|#|number)?\b",
        "TERMINOLOGY", 3.0, is_strong=True,
    ),
    ClassificationRule(
        "cn_orig_inv", DocumentCategory.CREDIT_NOTE, r"\b(?:original|credited)\s+invoice\b",
        "LABEL", 2.0,
    ),
    # DEBIT_NOTE
    ClassificationRule(
        "dn_title", DocumentCategory.DEBIT_NOTE, r"\bdebit\s+(?:note|memo(?:randum)?)\b",
        "TITLE", 5.0, is_strong=True, requires_top_band=True,
    ),
    ClassificationRule(
        "dn_term", DocumentCategory.DEBIT_NOTE, r"\bdebit\s+note\s*(?:no|#|number)?\b",
        "TERMINOLOGY", 3.0, is_strong=True,
    ),
    ClassificationRule(
        "dn_reason", DocumentCategory.DEBIT_NOTE, r"\b(?:adjustment|debit)\s+reason\b",
        "LABEL", 1.5,
    ),
    # INVOICE
    ClassificationRule(
        "inv_title",
        DocumentCategory.INVOICE,
        r"\b(?:tax\s+)?invoice\b(?!\s*(?:no|number|#|ref|id|date|to|total)\b)",
        "TITLE",
        4.0,
        is_strong=True,
        requires_top_band=True,
    ),
    ClassificationRule(
        "inv_num", DocumentCategory.INVOICE, r"\binvoice\s*(?:no|number|#|ref|id)\b",
        "LABEL", 2.5, is_strong=True,
    ),
    ClassificationRule(
        "inv_date", DocumentCategory.INVOICE, r"\binvoice\s+date\b", "LABEL", 1.5,
    ),
    ClassificationRule(
        "inv_due", DocumentCategory.INVOICE, r"\bdue\s+date\b", "LABEL", 1.0,
    ),
    ClassificationRule(
        "inv_bill_to", DocumentCategory.INVOICE, r"\bbill\s+to\b", "HEADING", 1.0,
    ),
    ClassificationRule(
        "inv_balance", DocumentCategory.INVOICE, r"\b(?:amount|balance)\s+due\b", "LABEL", 1.2,
    ),
    ClassificationRule(
        "inv_subtotal_tax", DocumentCategory.INVOICE, r"\b(?:subtotal|sub-total)\b",
        "STRUCTURAL", 0.8,
    ),
    # PURCHASE_ORDER
    ClassificationRule(
        "po_title", DocumentCategory.PURCHASE_ORDER, r"\bpurchase\s+order\b",
        "TITLE", 4.5, is_strong=True, requires_top_band=True,
    ),
    ClassificationRule(
        "po_num", DocumentCategory.PURCHASE_ORDER, r"\b(?:p\.?o\.?|purchase\s+order)\s*(?:no|number|#)\b",  # noqa: E501
        "LABEL", 2.5, is_strong=True,
    ),
    ClassificationRule(
        "po_ship_to", DocumentCategory.PURCHASE_ORDER, r"\bship\s+to\b", "HEADING", 1.0,
    ),
    ClassificationRule(
        "po_delivery_date", DocumentCategory.PURCHASE_ORDER, r"\b(?:expected|requested)\s+delivery\b",  # noqa: E501
        "LABEL", 1.5,
    ),
    # DELIVERY_NOTE
    ClassificationRule(
        "dlv_title", DocumentCategory.DELIVERY_NOTE,
        r"\b(?:delivery\s+note|packing\s+slip|goods\s+dispatch|delivery\s+challan)\b",
        "TITLE", 4.5, is_strong=True, requires_top_band=True,
    ),
    ClassificationRule(
        "dlv_qty", DocumentCategory.DELIVERY_NOTE, r"\bqty\s+(?:delivered|shipped|dispatched)\b",
        "LABEL", 2.2, is_strong=True,
    ),
    ClassificationRule(
        "dlv_received", DocumentCategory.DELIVERY_NOTE, r"\breceived\s+by\b", "LABEL", 1.2,
    ),
    # RECEIPT
    ClassificationRule(
        "rcpt_title", DocumentCategory.RECEIPT, r"\b(?:payment\s+)?receipt\b",
        "TITLE", 4.2, is_strong=True, requires_top_band=True,
    ),
    ClassificationRule(
        "rcpt_paid", DocumentCategory.RECEIPT, r"\b(?:amount\s+paid|paid\s+in\s+full|tendered|change\s+due)\b",  # noqa: E501
        "LABEL", 2.0, is_strong=True,
    ),
    ClassificationRule(
        "rcpt_method", DocumentCategory.RECEIPT, r"\b(?:cash|visa|mastercard|card\s+ending|upi|pos\s+ref)\b",  # noqa: E501
        "TERMINOLOGY", 1.5,
    ),
    # VENDOR_STATEMENT
    ClassificationRule(
        "stmt_title", DocumentCategory.VENDOR_STATEMENT,
        r"\b(?:statement\s+of\s+account|vendor\s+statement|account\s+statement)\b",
        "TITLE", 4.8, is_strong=True, requires_top_band=True,
    ),
    ClassificationRule(
        "stmt_bal", DocumentCategory.VENDOR_STATEMENT,
        r"\b(?:opening\s+balance|closing\s+balance|aging\s+summary|current\s+30\s+60\s+90)\b",
        "LABEL", 2.2, is_strong=True,
    ),
    ClassificationRule(
        "stmt_period", DocumentCategory.VENDOR_STATEMENT, r"\bstatement\s+(?:period|date)\b",
        "LABEL", 1.5,
    ),
    # OTHER_BUSINESS_DOCUMENT
    ClassificationRule(
        "other_title", DocumentCategory.OTHER_BUSINESS_DOCUMENT,
        r"\b(?:quotation|quote|proforma|remittance\s+advice|proposal|agreement|contract)\b",
        "TITLE", 3.5, is_strong=True, requires_top_band=True,
    ),
    ClassificationRule(
        "other_terms", DocumentCategory.OTHER_BUSINESS_DOCUMENT,
        r"\b(?:terms\s+and\s+conditions|appendix|attachment|confidential\s+notice)\b",
        "HEADING", 2.0, is_strong=True,
    ),
)


class LocalMlClassifier(Protocol):
    """Optional local-only ML classifier protocol (never sends data externally)."""

    @property
    def model_name(self) -> str: ...

    @property
    def model_version(self) -> str: ...

    def classify(
        self, elements: Sequence[LayoutElement], *, page_numbers: tuple[int, ...]
    ) -> ClassificationResult: ...


def _redact_match(text: str) -> str:
    clean = " ".join(text.split())
    return clean[:48]


def _rule_matches(
    rule: ClassificationRule,
    elements: Sequence[LayoutElement],
    page_heights: dict[int, float],
    top_band_ratio: float,
) -> list[ClassificationEvidence]:
    flags = 0 if rule.case_sensitive else re.IGNORECASE
    compiled = re.compile(rule.pattern, flags)
    hits: list[ClassificationEvidence] = []
    for elem in elements:
        if rule.requires_top_band:
            ph = page_heights.get(elem.page_number, 792.0)
            if elem.bbox.y0 > ph * max(0.30, top_band_ratio * 2.0):
                continue
        match = compiled.search(elem.text)
        if match:
            hits.append(
                ClassificationEvidence(
                    rule_id=rule.rule_id,
                    category=rule.category,
                    signal_type=rule.signal_type,
                    matched_term=_redact_match(match.group(0)),
                    weight=rule.weight,
                    page_number=elem.page_number,
                    bbox=elem.bbox,
                )
            )
            # Count each rule at most once per page/set to prevent repeated-word inflation.
            break
    return hits


def classify_elements(
    elements: Sequence[LayoutElement],
    *,
    page_heights: dict[int, float],
    config: Dex4Config,
    ml_classifier: LocalMlClassifier | None = None,
) -> ClassificationResult:
    """Classify elements using deterministic rules first (ML disabled unless opted in)."""
    if config.enable_ml_classifier and ml_classifier is None:
        raise ProcessingError(
            "enable_ml_classifier=True requires an explicit local ml_classifier instance.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    if not elements:
        return ClassificationResult(
            document_type=DocumentCategory.UNKNOWN,
            status=ClassificationStatus.UNKNOWN,
            classifier_name=CLASSIFIER_NAME,
            classifier_version=CLASSIFIER_VERSION,
            rules_version=config.rules_version,
            evidence=(),
            category_scores={},
            confidence=None,
            ml_enabled=False,
            review_reasons=("No extractable text elements available for classification.",),
        )

    rules = (*DEFAULT_CLASSIFICATION_RULES, *config.custom_rules)
    evidence: list[ClassificationEvidence] = []
    scores: dict[str, float] = {}
    strong_counts: dict[str, int] = {}

    for rule in rules:
        hits = _rule_matches(rule, elements, page_heights, config.header_band_ratio)
        for ev in hits:
            evidence.append(ev)
            key = ev.category.value
            scores[key] = scores.get(key, 0.0) + ev.weight
            if rule.is_strong:
                strong_counts[key] = strong_counts.get(key, 0) + 1

    if not scores:
        if config.enable_ml_classifier and ml_classifier is not None:
            pnums = tuple(sorted({e.page_number for e in elements}))
            return ml_classifier.classify(elements, page_numbers=pnums)
        return ClassificationResult(
            document_type=DocumentCategory.UNKNOWN,
            status=ClassificationStatus.UNKNOWN,
            classifier_name=CLASSIFIER_NAME,
            classifier_version=CLASSIFIER_VERSION,
            rules_version=config.rules_version,
            evidence=(),
            category_scores={},
            confidence=None,
            ml_enabled=False,
            review_reasons=("No configured classification rules matched.",),
        )

    # Credit/Debit notes explicitly suppress generic INVOICE label spillover when their title hit.
    top_cn = any(e.rule_id == "cn_title" for e in evidence)
    top_dn = any(e.rule_id == "dn_title" for e in evidence)
    inv_top = any(e.rule_id == "inv_title" for e in evidence)
    if (top_cn or top_dn) and not inv_top and DocumentCategory.INVOICE.value in scores:
        scores[DocumentCategory.INVOICE.value] = min(
            scores[DocumentCategory.INVOICE.value], 1.5
        )

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    best_cat_name, best_score = ranked[0]
    best_strong = strong_counts.get(best_cat_name, 0)
    review_reasons: list[str] = []
    conflicts: list[str] = []

    if len(ranked) >= 2:
        runner_name, runner_score = ranked[1]
        if (
            runner_score >= config.min_classification_score
            and best_score - runner_score <= config.conflict_margin
            and strong_counts.get(runner_name, 0) >= 1
        ):
            conflicts.extend([best_cat_name, runner_name])
            review_reasons.append(
                f"Conflicting strong signals between {best_cat_name} "
                f"({best_score:.1f}) and {runner_name} ({runner_score:.1f})."
            )

    if conflicts:
        return ClassificationResult(
            document_type=DocumentCategory.UNKNOWN,
            status=ClassificationStatus.REVIEW_REQUIRED,
            classifier_name=CLASSIFIER_NAME,
            classifier_version=CLASSIFIER_VERSION,
            rules_version=config.rules_version,
            evidence=tuple(evidence),
            category_scores=scores,
            confidence=None,
            conflicting_categories=tuple(conflicts),
            ml_enabled=False,
            review_reasons=tuple(review_reasons),
        )

    if best_score < config.min_classification_score or best_strong < config.min_strong_signals:
        if config.enable_ml_classifier and ml_classifier is not None:
            pnums = tuple(sorted({e.page_number for e in elements}))
            return ml_classifier.classify(elements, page_numbers=pnums)
        return ClassificationResult(
            document_type=DocumentCategory.UNKNOWN,
            status=ClassificationStatus.UNKNOWN,
            classifier_name=CLASSIFIER_NAME,
            classifier_version=CLASSIFIER_VERSION,
            rules_version=config.rules_version,
            evidence=tuple(evidence),
            category_scores=scores,
            confidence=None,
            ml_enabled=False,
            review_reasons=(
                f"Best rule signal ({best_cat_name}={best_score:.1f}, strong={best_strong}) "
                "below required threshold; refusing forced guess.",
            ),
        )

    # Require multiple evidence items for clean CLASSIFIED; single strong hit -> WITH_WARNINGS.
    cat_evidence_count = sum(1 for e in evidence if e.category.value == best_cat_name)
    status = (
        ClassificationStatus.CLASSIFIED
        if cat_evidence_count >= 2
        else ClassificationStatus.CLASSIFIED_WITH_WARNINGS
    )
    if cat_evidence_count < 2:
        review_reasons.append(
            "Classification supported by a single strong signal only; verify if needed."
        )

    return ClassificationResult(
        document_type=DocumentCategory(best_cat_name),
        status=status,
        classifier_name=CLASSIFIER_NAME,
        classifier_version=CLASSIFIER_VERSION,
        rules_version=config.rules_version,
        evidence=tuple(evidence),
        category_scores=scores,
        confidence=None,  # Never fabricate calibrated probability from heuristic rule sums.
        conflicting_categories=(),
        ml_enabled=False,
        review_reasons=tuple(review_reasons),
    )

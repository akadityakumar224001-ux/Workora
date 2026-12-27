"""Versioned immutable models and strict configuration for DEX-6 validation (`dex6.v1`).

Follows Workora's pure-stdlib `@dataclass(frozen=True, slots=True)` + `StrEnum` convention
(zero external runtime dependencies; reuses `ExceptionStatus` from `workora_engine.exceptions`).
All monetary tolerances and values use exact `Decimal` — never binary `float`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Decimal,
    InvalidOperation,
)
from enum import StrEnum
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import utc_now
from workora_engine.exceptions.models import ExceptionStatus
from workora_engine.services.document_extraction.dex4_models import DocumentCategory
from workora_engine.services.document_extraction.extraction_models import PageExtractionError

DEX6_VALIDATION_VERSION: Final[str] = "dex6.v1"
DEX6_CONFIG_VERSION: Final[str] = "dex6.config.v1"

ALLOWED_ROUNDING_METHODS: Final[dict[str, str]] = {
    "ROUND_HALF_UP": ROUND_HALF_UP,
    "ROUND_HALF_EVEN": ROUND_HALF_EVEN,
    "ROUND_DOWN": ROUND_DOWN,
}

DEFAULT_SUPPORTED_CURRENCIES: Final[frozenset[str]] = frozenset(
    {
        "USD", "EUR", "GBP", "INR", "JPY", "CNY", "CAD", "AUD", "CHF", "SGD",
        "AED", "SAR", "NZD", "ZAR", "SEK", "NOK", "DKK", "MXN", "BRL", "HKD",
        "BHD", "KWD", "OMR", "JOD",
    }
)

DEFAULT_CURRENCY_DECIMALS: Final[dict[str, int]] = {
    "JPY": 0,
    "BHD": 3,
    "KWD": 3,
    "OMR": 3,
    "JOD": 3,
}

DEFAULT_REQUIRED_FIELDS_BY_TYPE: Final[dict[str, tuple[str, ...]]] = {
    DocumentCategory.INVOICE.value: (
        "vendor_name",
        "invoice_number",
        "invoice_date",
        "currency",
        "total_amount",
    ),
    DocumentCategory.CREDIT_NOTE.value: (
        "vendor_name",
        "invoice_number",
        "invoice_date",
        "currency",
        "total_amount",
    ),
    DocumentCategory.DEBIT_NOTE.value: (
        "vendor_name",
        "invoice_number",
        "invoice_date",
        "currency",
        "total_amount",
    ),
}

DEFAULT_DIMENSION_WEIGHTS: Final[dict[str, float]] = {
    "field_completeness": 0.20,
    "extraction_reliability": 0.15,
    "financial_consistency": 0.25,
    "tax_consistency": 0.10,
    "line_item_completeness": 0.10,
    "document_integrity": 0.10,
    "source_evidence_coverage": 0.10,
}


class ValidationFieldStatus(StrEnum):
    """Per-field validation outcome (distinct from DEX-5 extraction status)."""

    VALID = "VALID"
    VALID_WITH_WARNING = "VALID_WITH_WARNING"
    INVALID = "INVALID"
    MISSING = "MISSING"
    AMBIGUOUS = "AMBIGUOUS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    NOT_ASSESSED = "NOT_ASSESSED"


class ValidationSeverity(StrEnum):
    """Exception severity levels for DEX-6 findings."""

    INFO = "INFO"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class Dex6ExceptionCategory(StrEnum):
    """Structured exception categories per DEX-6 §13."""

    REQUIRED_FIELD_MISSING = "REQUIRED_FIELD_MISSING"
    INVALID_FIELD = "INVALID_FIELD"
    AMBIGUOUS_EXTRACTION = "AMBIGUOUS_EXTRACTION"
    FINANCIAL_MISMATCH = "FINANCIAL_MISMATCH"
    TAX_MISMATCH = "TAX_MISMATCH"
    LINE_ITEM_MISMATCH = "LINE_ITEM_MISMATCH"
    CURRENCY_CONFLICT = "CURRENCY_CONFLICT"
    DATE_CONFLICT = "DATE_CONFLICT"
    REFERENCE_CONFLICT = "REFERENCE_CONFLICT"
    DUPLICATE_INDICATOR = "DUPLICATE_INDICATOR"
    SOURCE_EVIDENCE_MISSING = "SOURCE_EVIDENCE_MISSING"
    DOCUMENT_STRUCTURE_ERROR = "DOCUMENT_STRUCTURE_ERROR"
    CLASSIFICATION_CONFLICT = "CLASSIFICATION_CONFLICT"
    VALIDATION_NOT_POSSIBLE = "VALIDATION_NOT_POSSIBLE"


class ReviewRecommendation(StrEnum):
    """Advisory human-review recommendation (never approves commercial actions)."""

    NO_REVIEW_REQUIRED = "NO_REVIEW_REQUIRED"
    REVIEW_RECOMMENDED = "REVIEW_RECOMMENDED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    DOCUMENT_UNUSABLE = "DOCUMENT_UNUSABLE"


class ValidationOverallStatus(StrEnum):
    """Document-level overall validation status."""

    PASS = "PASS"
    PASS_WITH_WARNINGS = "PASS_WITH_WARNINGS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    FAILED = "FAILED"
    NOT_ASSESSED = "NOT_ASSESSED"


class DuplicateIndicatorKind(StrEnum):
    """Batch/scope-limited duplicate indicator classification."""

    EXACT_DUPLICATE_DOCUMENT = "EXACT_DUPLICATE_DOCUMENT"
    POSSIBLE_DUPLICATE_DOCUMENT = "POSSIBLE_DUPLICATE_DOCUMENT"
    DUPLICATE_REFERENCE = "DUPLICATE_REFERENCE"
    SIMILAR_DOCUMENT = "SIMILAR_DOCUMENT"
    AMBIGUOUS_DUPLICATE = "AMBIGUOUS_DUPLICATE"
    NOT_DUPLICATE = "NOT_DUPLICATE"


class TaxPricingMode(StrEnum):
    """Invoice tax pricing convention."""

    AUTO = "AUTO"
    TAX_EXCLUSIVE = "TAX_EXCLUSIVE"
    TAX_INCLUSIVE = "TAX_INCLUSIVE"


class DiscountMode(StrEnum):
    """Invoice discount application convention relative to tax."""

    BEFORE_TAX = "BEFORE_TAX"
    AFTER_TAX = "AFTER_TAX"


class CreditSignConvention(StrEnum):
    """Allowed sign representation for credit notes."""

    AUTO = "AUTO"
    NEGATIVE_ALLOWED = "NEGATIVE_ALLOWED"
    POSITIVE_BY_TYPE = "POSITIVE_BY_TYPE"


def mask_sensitive_value(value: str | None) -> str | None:
    """Mask sensitive bank/IBAN/account text, retaining at most last 4 alphanumeric chars."""
    if value is None:
        return None
    alnum = "".join(ch for ch in value if ch.isalnum())
    if len(alnum) <= 4:
        return "****"
    return ("*" * (len(alnum) - 4)) + alnum[-4:]


def _fmt_dec(val: Decimal | None) -> str | None:
    return str(val) if val is not None else None


@dataclass(frozen=True, slots=True)
class RoundingPolicy:
    """Configurable exact-Decimal rounding and tolerance policy (no universal hardcode)."""

    rounding_method: str = "ROUND_HALF_UP"
    default_currency_decimals: int = 2
    currency_decimals: dict[str, int] = field(
        default_factory=lambda: dict(DEFAULT_CURRENCY_DECIMALS)
    )
    line_tolerance: Decimal = Decimal("0.01")
    invoice_tolerance: Decimal = Decimal("0.02")
    tax_tolerance: Decimal = Decimal("0.02")

    def __post_init__(self) -> None:
        if self.rounding_method not in ALLOWED_ROUNDING_METHODS:
            raise ProcessingError(
                f"Unsupported rounding_method: {self.rounding_method!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not 0 <= self.default_currency_decimals <= 6:
            raise ProcessingError(
                "default_currency_decimals must be between 0 and 6.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        for cur, decs in self.currency_decimals.items():
            if not 0 <= decs <= 6:
                raise ProcessingError(
                    f"currency_decimals[{cur!r}] must be between 0 and 6.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
        for name, tol in (
            ("line_tolerance", self.line_tolerance),
            ("invoice_tolerance", self.invoice_tolerance),
            ("tax_tolerance", self.tax_tolerance),
        ):
            if not isinstance(tol, Decimal) or tol.is_nan() or tol.is_infinite() or tol < 0:
                raise ProcessingError(
                    f"{name} must be a finite non-negative Decimal.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )

    def decimals_for(self, currency: str | None) -> int:
        if currency and currency.upper() in self.currency_decimals:
            return self.currency_decimals[currency.upper()]
        return self.default_currency_decimals

    def rounding_constant(self) -> str:
        return ALLOWED_ROUNDING_METHODS[self.rounding_method]

    def effective_tolerance(self, base: Decimal, currency: str | None) -> Decimal:
        """Return max(configured tolerance, 1 minor unit for currency when decimals == 0)."""
        decs = self.decimals_for(currency)
        minor = Decimal(10) ** (-decs)
        if decs == 0 and base < Decimal("1"):
            return minor
        return base

    def to_dict(self) -> dict[str, Any]:
        return {
            "rounding_method": self.rounding_method,
            "default_currency_decimals": self.default_currency_decimals,
            "currency_decimals": dict(sorted(self.currency_decimals.items())),
            "line_tolerance": str(self.line_tolerance),
            "invoice_tolerance": str(self.invoice_tolerance),
            "tax_tolerance": str(self.tax_tolerance),
        }


@dataclass(frozen=True, slots=True)
class FinancialCalculationProfile:
    """Configurable calculation conventions for invoice totals and line items."""

    profile_id: str = "default_standard_v1"
    tax_pricing_mode: TaxPricingMode = TaxPricingMode.AUTO
    discount_mode: DiscountMode = DiscountMode.BEFORE_TAX
    credit_sign_convention: CreditSignConvention = CreditSignConvention.AUTO
    allow_missing_quantity_for_services: bool = True
    withholding_deducts_from_total: bool = False
    include_shipping_in_total: bool = True
    include_other_charges_in_total: bool = True
    include_rounding_in_total: bool = True

    def __post_init__(self) -> None:
        if not self.profile_id.strip():
            raise ProcessingError(
                "FinancialCalculationProfile.profile_id must be non-empty.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "tax_pricing_mode": self.tax_pricing_mode.value,
            "discount_mode": self.discount_mode.value,
            "credit_sign_convention": self.credit_sign_convention.value,
            "allow_missing_quantity_for_services": self.allow_missing_quantity_for_services,
            "withholding_deducts_from_total": self.withholding_deducts_from_total,
            "include_shipping_in_total": self.include_shipping_in_total,
            "include_other_charges_in_total": self.include_other_charges_in_total,
            "include_rounding_in_total": self.include_rounding_in_total,
        }


@dataclass(frozen=True, slots=True)
class Dex6Config:
    """Versioned, schema-validated DEX-6 configuration (zero arbitrary code eval)."""

    validation_version: str = DEX6_VALIDATION_VERSION
    config_version: str = DEX6_CONFIG_VERSION
    required_fields_by_doc_type: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: dict(DEFAULT_REQUIRED_FIELDS_BY_TYPE)
    )
    require_po_for_invoice: bool = False
    require_original_ref_for_credit_note: bool = False
    require_tax_amount_when_subtotal_and_total_differ: bool = True
    calculation_profile: FinancialCalculationProfile = field(
        default_factory=FinancialCalculationProfile
    )
    rounding_policy: RoundingPolicy = field(default_factory=RoundingPolicy)
    supported_currencies: frozenset[str] = field(
        default_factory=lambda: frozenset(DEFAULT_SUPPORTED_CURRENCIES)
    )
    tax_profile_configured: bool = False
    configured_tax_rates: frozenset[Decimal] = field(default_factory=frozenset)
    dimension_weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_DIMENSION_WEIGHTS)
    )
    min_coverage_checks: int = 1
    pass_score_threshold: float = 95.0
    warning_score_threshold: float = 80.0
    allow_due_before_invoice_date: bool = False
    max_future_invoice_days: int = 30
    max_invoice_age_days: int = 3650
    duplicate_amount_tolerance: Decimal = Decimal("0.01")
    enable_duplicate_detection: bool = True
    max_concurrency: int = 4
    validation_timeout_seconds: float | None = None
    mask_sensitive_in_outputs: bool = True

    def __post_init__(self) -> None:
        if self.min_coverage_checks < 1:
            raise ProcessingError(
                "min_coverage_checks must be >= 1.", code=ErrorCode.CONFIGURATION_ERROR
            )
        if not (0.0 <= self.warning_score_threshold <= self.pass_score_threshold <= 100.0):
            raise ProcessingError(
                "Score thresholds must satisfy 0 <= warning <= pass <= 100.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if any(w < 0.0 for w in self.dimension_weights.values()):
            raise ProcessingError(
                "dimension_weights cannot contain negative values.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_concurrency < 1 or self.max_concurrency > 16:
            raise ProcessingError(
                "max_concurrency must be between 1 and 16.", code=ErrorCode.CONFIGURATION_ERROR
            )
        if self.validation_timeout_seconds is not None and self.validation_timeout_seconds <= 0.0:
            raise ProcessingError(
                "validation_timeout_seconds must be > 0 when specified.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if (
            self.max_future_invoice_days < 0
            or self.max_invoice_age_days < 0
            or self.duplicate_amount_tolerance < 0
        ):
            raise ProcessingError(
                "Date bounds and duplicate_amount_tolerance must be non-negative.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "validation_version": self.validation_version,
            "config_version": self.config_version,
            "required_fields_by_doc_type": {
                k: list(v) for k, v in sorted(self.required_fields_by_doc_type.items())
            },
            "require_po_for_invoice": self.require_po_for_invoice,
            "require_original_ref_for_credit_note": self.require_original_ref_for_credit_note,
            "require_tax_amount_when_subtotal_and_total_differ": (
                self.require_tax_amount_when_subtotal_and_total_differ
            ),
            "calculation_profile": self.calculation_profile.to_dict(),
            "rounding_policy": self.rounding_policy.to_dict(),
            "supported_currencies": sorted(self.supported_currencies),
            "tax_profile_configured": self.tax_profile_configured,
            "configured_tax_rates": [str(r) for r in sorted(self.configured_tax_rates)],
            "dimension_weights": dict(sorted(self.dimension_weights.items())),
            "min_coverage_checks": self.min_coverage_checks,
            "pass_score_threshold": self.pass_score_threshold,
            "warning_score_threshold": self.warning_score_threshold,
            "allow_due_before_invoice_date": self.allow_due_before_invoice_date,
            "max_future_invoice_days": self.max_future_invoice_days,
            "max_invoice_age_days": self.max_invoice_age_days,
            "duplicate_amount_tolerance": str(self.duplicate_amount_tolerance),
            "enable_duplicate_detection": self.enable_duplicate_detection,
            "max_concurrency": self.max_concurrency,
            "validation_timeout_seconds": self.validation_timeout_seconds,
            "mask_sensitive_in_outputs": self.mask_sensitive_in_outputs,
        }


def parse_config_decimal(raw: Any, field_name: str) -> Decimal:
    """Safely convert JSON string/int (never untyped float silently) to finite `Decimal`."""
    if isinstance(raw, bool):
        raise ProcessingError(
            f"Invalid boolean for Decimal field '{field_name}'.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise ProcessingError(
            f"Invalid Decimal value for '{field_name}': {raw!r}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if dec.is_nan() or dec.is_infinite():
        raise ProcessingError(
            f"Non-finite Decimal value for '{field_name}'.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return dec


@dataclass(frozen=True, slots=True)
class FieldValidationResult:
    """Independent validation result for one extracted field."""

    field_name: str
    raw_value: str | None
    normalised_value: str | None
    extraction_status: str
    status: ValidationFieldStatus
    rule_id: str
    severity: ValidationSeverity
    message: str
    source_page: int | None = None
    source_element_id: str | None = None
    evidence_snippet: str | None = None
    has_source_evidence: bool = False
    is_sensitive: bool = False

    def to_dict(self, *, mask_sensitive: bool = True) -> dict[str, Any]:
        raw_out = (
            mask_sensitive_value(self.raw_value)
            if self.is_sensitive and mask_sensitive
            else self.raw_value
        )
        norm_out = (
            mask_sensitive_value(self.normalised_value)
            if self.is_sensitive and mask_sensitive
            else self.normalised_value
        )
        ev_out = (
            "[REDACTED_SENSITIVE_PAYMENT]"
            if self.is_sensitive and mask_sensitive and self.evidence_snippet is not None
            else (self.evidence_snippet[:160] if self.evidence_snippet is not None else None)
        )
        return {
            "field_name": self.field_name,
            "raw_value": raw_out,
            "normalised_value": norm_out,
            "extraction_status": self.extraction_status,
            "status": self.status.value,
            "rule_id": self.rule_id,
            "severity": self.severity.value,
            "message": self.message,
            "source_page": self.source_page,
            "source_element_id": self.source_element_id,
            "evidence_snippet": ev_out,
            "has_source_evidence": self.has_source_evidence,
            "is_sensitive": self.is_sensitive,
        }


@dataclass(frozen=True, slots=True)
class ValidationCheckResult:
    """Generic deterministic check result (financial, tax, date, currency, cross-field)."""

    check_id: str
    rule_id: str
    check_group: str
    status: ValidationFieldStatus
    severity: ValidationSeverity
    message: str
    expected_value: str | None = None
    actual_value: str | None = None
    difference: Decimal | None = None
    tolerance: Decimal | None = None
    currency: str | None = None
    source_refs: tuple[str, ...] = ()
    category: Dex6ExceptionCategory | None = None
    recommended_action: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "rule_id": self.rule_id,
            "check_group": self.check_group,
            "status": self.status.value,
            "severity": self.severity.value,
            "message": self.message,
            "expected_value": self.expected_value,
            "actual_value": self.actual_value,
            "difference": _fmt_dec(self.difference),
            "tolerance": _fmt_dec(self.tolerance),
            "currency": self.currency,
            "source_refs": list(self.source_refs),
            "category": self.category.value if self.category is not None else None,
            "recommended_action": self.recommended_action,
        }


@dataclass(frozen=True, slots=True)
class LineItemValidationResult:
    """Independent validation result for one extracted line item."""

    line_item_id: str
    source_line_number: int
    status: ValidationFieldStatus
    checks: tuple[ValidationCheckResult, ...]
    issues: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_item_id": self.line_item_id,
            "source_line_number": self.source_line_number,
            "status": self.status.value,
            "checks": [c.to_dict() for c in self.checks],
            "issues": list(self.issues),
        }


@dataclass(frozen=True, slots=True)
class DuplicateIndicator:
    """Batch/scope-limited duplicate indicator (never claims global history coverage)."""

    indicator_kind: DuplicateIndicatorKind
    matched_document_id: str | None
    matched_derived_document_id: str | None
    matched_extraction_id: str | None
    evidence: str
    matching_fields: tuple[str, ...] = ()
    scope: str = "BATCH_ONLY"

    def to_dict(self) -> dict[str, Any]:
        return {
            "indicator_kind": self.indicator_kind.value,
            "matched_document_id": self.matched_document_id,
            "matched_derived_document_id": self.matched_derived_document_id,
            "matched_extraction_id": self.matched_extraction_id,
            "evidence": self.evidence,
            "matching_fields": list(self.matching_fields),
            "scope": self.scope,
        }


@dataclass(frozen=True, slots=True)
class ValidationExceptionRecord:
    """Structured exception emitted by DEX-6 (reuses shared `ExceptionStatus`)."""

    exception_id: str
    document_id: str
    derived_document_id: str
    field_or_line_ref: str
    category: Dex6ExceptionCategory
    severity: ValidationSeverity
    description: str
    rule_id: str
    recommended_action: str
    expected_value: str | None = None
    actual_value: str | None = None
    difference: Decimal | None = None
    source_evidence: str | None = None
    status: ExceptionStatus = ExceptionStatus.OPEN
    is_sensitive: bool = False

    def to_dict(self, *, mask_sensitive: bool = True) -> dict[str, Any]:
        act = (
            mask_sensitive_value(self.actual_value)
            if self.is_sensitive and mask_sensitive
            else self.actual_value
        )
        ev = (
            "[REDACTED_SENSITIVE_PAYMENT]"
            if self.is_sensitive and mask_sensitive and self.source_evidence is not None
            else (self.source_evidence[:180] if self.source_evidence is not None else None)
        )
        return {
            "exception_id": self.exception_id,
            "document_id": self.document_id,
            "derived_document_id": self.derived_document_id,
            "field_or_line_ref": self.field_or_line_ref,
            "category": self.category.value,
            "severity": self.severity.value,
            "description": self.description,
            "expected_value": self.expected_value,
            "actual_value": act,
            "difference": _fmt_dec(self.difference),
            "source_evidence": ev,
            "rule_id": self.rule_id,
            "recommended_action": self.recommended_action,
            "status": self.status.value,
        }


@dataclass(frozen=True, slots=True)
class ValidationDimensionResult:
    """Per-dimension score and coverage transparency record."""

    dimension: str
    applicable: bool
    sufficient_coverage: bool
    assessed_checks: int
    passed_checks: int
    failed_checks: int
    score: float | None
    weight: float
    critical_failures: int
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension,
            "applicable": self.applicable,
            "sufficient_coverage": self.sufficient_coverage,
            "assessed_checks": self.assessed_checks,
            "passed_checks": self.passed_checks,
            "failed_checks": self.failed_checks,
            "score": None if self.score is None else round(self.score, 2),
            "weight": round(self.weight, 4),
            "critical_failures": self.critical_failures,
            "notes": self.notes,
        }


@dataclass(frozen=True, slots=True)
class DocumentQualityAssessment:
    """Transparent, reproducible document quality assessment."""

    overall_status: ValidationOverallStatus
    overall_score: float | None
    formula: str
    weights_normalised: dict[str, float]
    dimensions: tuple[ValidationDimensionResult, ...]
    unassessed_dimensions: tuple[str, ...]
    critical_exception_count: int
    high_exception_count: int
    disclaimer: str = (
        "Quality scores reflect internal deterministic validation checks only and do not "
        "constitute a legal, tax compliance, accounting, or commercial accuracy guarantee."
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status.value,
            "overall_score": None if self.overall_score is None else round(self.overall_score, 2),
            "formula": self.formula,
            "weights_normalised": {k: round(v, 4) for k, v in self.weights_normalised.items()},
            "dimensions": [d.to_dict() for d in self.dimensions],
            "unassessed_dimensions": list(self.unassessed_dimensions),
            "critical_exception_count": self.critical_exception_count,
            "high_exception_count": self.high_exception_count,
            "disclaimer": self.disclaimer,
        }


@dataclass(frozen=True, slots=True)
class DocumentValidationReport:
    """Versioned DEX-6 validation output for one DEX-5 `CanonicalInvoiceRecord`."""

    document_id: str
    derived_document_id: str
    extraction_id: str
    validation_run_id: str
    validation_version: str
    config_version: str
    calculation_profile_id: str
    document_type: str
    field_results: tuple[FieldValidationResult, ...]
    financial_checks: tuple[ValidationCheckResult, ...]
    tax_checks: tuple[ValidationCheckResult, ...]
    line_item_results: tuple[LineItemValidationResult, ...]
    cross_field_checks: tuple[ValidationCheckResult, ...]
    date_reference_checks: tuple[ValidationCheckResult, ...]
    currency_sign_checks: tuple[ValidationCheckResult, ...]
    duplicate_indicators: tuple[DuplicateIndicator, ...]
    exceptions: tuple[ValidationExceptionRecord, ...]
    quality_assessment: DocumentQualityAssessment
    review_recommendation: ReviewRecommendation
    review_reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    system_errors: tuple[PageExtractionError, ...]
    final_status: ValidationOverallStatus
    duration_ms: int
    peak_traced_memory_bytes: int | None = None
    generated_at: datetime = field(default_factory=utc_now)

    def to_dict(self, *, mask_sensitive: bool = False) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "derived_document_id": self.derived_document_id,
            "extraction_id": self.extraction_id,
            "validation_run_id": self.validation_run_id,
            "validation_version": self.validation_version,
            "config_version": self.config_version,
            "calculation_profile_id": self.calculation_profile_id,
            "document_type": self.document_type,
            "field_results": [f.to_dict(mask_sensitive=mask_sensitive) for f in self.field_results],
            "financial_checks": [c.to_dict() for c in self.financial_checks],
            "tax_checks": [c.to_dict() for c in self.tax_checks],
            "line_item_results": [li.to_dict() for li in self.line_item_results],
            "cross_field_checks": [c.to_dict() for c in self.cross_field_checks],
            "date_reference_checks": [c.to_dict() for c in self.date_reference_checks],
            "currency_sign_checks": [c.to_dict() for c in self.currency_sign_checks],
            "duplicate_indicators": [d.to_dict() for d in self.duplicate_indicators],
            "exceptions": [e.to_dict(mask_sensitive=mask_sensitive) for e in self.exceptions],
            "quality_assessment": self.quality_assessment.to_dict(),
            "review_recommendation": self.review_recommendation.value,
            "review_reasons": list(self.review_reasons),
            "warnings": list(self.warnings),
            "system_errors": [e.to_dict() for e in self.system_errors],
            "final_status": self.final_status.value,
            "duration_ms": self.duration_ms,
            "peak_traced_memory_bytes": self.peak_traced_memory_bytes,
            "generated_at": self.generated_at.isoformat(),
        }

    def to_public_dict(self) -> dict[str, Any]:
        payload = self.to_dict(mask_sensitive=True)
        payload["system_errors"] = [e.to_public_dict() for e in self.system_errors]
        return payload


@dataclass(frozen=True, slots=True)
class Dex6BatchValidationResult:
    """Batch output over a DEX-5 `Dex5BatchExtractionResult` (immutable & traceable)."""

    batch_run_id: str
    validation_version: str
    config_version: str
    duplicate_scope: str
    reports: tuple[DocumentValidationReport, ...]
    batch_warnings: tuple[str, ...]
    system_errors: tuple[PageExtractionError, ...]
    duration_ms: int
    peak_traced_memory_bytes: int | None = None
    generated_at: datetime = field(default_factory=utc_now)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "batch_run_id": self.batch_run_id,
            "validation_version": self.validation_version,
            "config_version": self.config_version,
            "duplicate_scope": self.duplicate_scope,
            "report_count": len(self.reports),
            "reports": [r.to_public_dict() for r in self.reports],
            "batch_warnings": list(self.batch_warnings),
            "system_errors": [e.to_public_dict() for e in self.system_errors],
            "duration_ms": self.duration_ms,
            "peak_traced_memory_bytes": self.peak_traced_memory_bytes,
            "generated_at": self.generated_at.isoformat(),
        }

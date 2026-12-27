"""Versioned canonical invoice extraction models and DEX-6 contract (DEX-5)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final, Generic, TypeVar

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import utc_now
from workora_engine.services.document_extraction.dex4_models import DocumentCategory
from workora_engine.services.document_extraction.extraction_models import (
    BoundingBox,
    PageExtractionError,
)

DEX5_SCHEMA_VERSION: Final[str] = "dex5.v1"
DEX5_RULES_VERSION: Final[str] = "dex5.rules.v1"
SUPPORTED_INVOICE_CATEGORIES: Final[frozenset[DocumentCategory]] = frozenset(
    {DocumentCategory.INVOICE, DocumentCategory.CREDIT_NOTE, DocumentCategory.DEBIT_NOTE}
)

T = TypeVar("T")


class FieldStatus(StrEnum):
    """Per-field extraction outcome status (distinct from DEX-6 validated status)."""

    EXTRACTED = "EXTRACTED"
    EXTRACTED_WITH_WARNING = "EXTRACTED_WITH_WARNING"
    MISSING = "MISSING"
    AMBIGUOUS = "AMBIGUOUS"
    INVALID = "INVALID"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class ExtractionStatus(StrEnum):
    """Document-level structured extraction status."""

    EXTRACTED = "EXTRACTED"
    EXTRACTED_WITH_WARNINGS = "EXTRACTED_WITH_WARNINGS"
    PARTIAL = "PARTIAL"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    FAILED = "FAILED"


def _serialize_value(value: Any, *, sensitive: bool, mask_enabled: bool) -> Any:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if sensitive and mask_enabled and isinstance(value, str):
        alnum = "".join(ch for ch in value if ch.isalnum())
        if len(alnum) <= 4:
            return "****"
        return ("*" * (len(alnum) - 4)) + alnum[-4:]
    return value


@dataclass(frozen=True, slots=True)
class FieldCandidate:
    """Alternative candidate retained when ambiguity or multiple matches occur."""

    raw_value: str
    normalised_value: str | None
    source_text: str
    page_number: int | None
    bbox: BoundingBox | None
    region_type: str | None
    source_element_id: str | None
    rule_id: str
    selection_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_value": self.raw_value,
            "normalised_value": self.normalised_value,
            "source_text": self.source_text[:160],
            "page_number": self.page_number,
            "bbox": self.bbox.to_dict() if self.bbox is not None else None,
            "region_type": self.region_type,
            "source_element_id": self.source_element_id,
            "rule_id": self.rule_id,
            "selection_note": self.selection_note,
        }


@dataclass(frozen=True, slots=True)
class ExtractedField(Generic[T]):
    """Field-level extraction envelope preserving raw value, provenance, and uncertainty."""

    field_name: str
    raw_value: str | None = None
    value: T | None = None
    source_text: str | None = None
    source_page: int | None = None
    source_bbox: BoundingBox | None = None
    source_region: str | None = None
    source_element_id: str | None = None
    extraction_method: str = "NONE"
    rule_version: str = DEX5_RULES_VERSION
    confidence: float | None = None  # Never fabricated for deterministic rule matches.
    status: FieldStatus = FieldStatus.MISSING
    review_required: bool = False
    uncertainty_reason: str | None = None
    alternative_candidates: tuple[FieldCandidate, ...] = ()
    is_sensitive: bool = False

    def to_dict(self, *, mask_sensitive: bool = True) -> dict[str, Any]:
        raw_out = (
            _serialize_value(self.raw_value, sensitive=True, mask_enabled=True)
            if self.is_sensitive and mask_sensitive
            else self.raw_value
        )
        src_out = (
            "[REDACTED_SENSITIVE_PAYMENT]"
            if self.is_sensitive and mask_sensitive and self.source_text is not None
            else (self.source_text[:200] if self.source_text is not None else None)
        )
        return {
            "field_name": self.field_name,
            "raw_value": raw_out,
            "value": _serialize_value(
                self.value, sensitive=self.is_sensitive, mask_enabled=mask_sensitive
            ),
            "source_text": src_out,
            "source_page": self.source_page,
            "source_bbox": self.source_bbox.to_dict() if self.source_bbox is not None else None,
            "source_region": self.source_region,
            "source_element_id": self.source_element_id,
            "extraction_method": self.extraction_method,
            "rule_version": self.rule_version,
            "confidence": round(self.confidence, 4) if self.confidence is not None else None,
            "status": self.status.value,
            "review_required": self.review_required,
            "uncertainty_reason": self.uncertainty_reason,
            "alternative_candidates": (
                []
                if self.is_sensitive and mask_sensitive
                else [c.to_dict() for c in self.alternative_candidates]
            ),
            "is_sensitive": self.is_sensitive,
        }


def missing_field(field_name: str, *, rule_version: str = DEX5_RULES_VERSION) -> ExtractedField[Any]:  # noqa: E501
    return ExtractedField(
        field_name=field_name,
        extraction_method="NONE",
        rule_version=rule_version,
        status=FieldStatus.MISSING,
    )


@dataclass(frozen=True, slots=True)
class DocumentInfoSection:
    document_id: str
    source_file_id: str
    derived_document_id: str
    document_type: DocumentCategory
    document_reference: str | None
    extraction_id: str
    extraction_version: str
    schema_version: str
    source_page_count: int
    processing_timestamp: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "source_file_id": self.source_file_id,
            "derived_document_id": self.derived_document_id,
            "document_type": self.document_type.value,
            "document_reference": self.document_reference,
            "extraction_id": self.extraction_id,
            "extraction_version": self.extraction_version,
            "schema_version": self.schema_version,
            "source_page_count": self.source_page_count,
            "processing_timestamp": self.processing_timestamp.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class VendorInfoSection:
    vendor_name: ExtractedField[str]
    vendor_legal_name: ExtractedField[str]
    vendor_tax_id: ExtractedField[str]
    vendor_registration_number: ExtractedField[str]
    vendor_address: ExtractedField[str]
    vendor_email: ExtractedField[str]
    vendor_phone: ExtractedField[str]
    vendor_country: ExtractedField[str]
    vendor_bank_details: ExtractedField[str]

    def to_dict(self, *, mask_sensitive: bool = True) -> dict[str, Any]:
        return {
            "vendor_name": self.vendor_name.to_dict(mask_sensitive=mask_sensitive),
            "vendor_legal_name": self.vendor_legal_name.to_dict(mask_sensitive=mask_sensitive),
            "vendor_tax_id": self.vendor_tax_id.to_dict(mask_sensitive=mask_sensitive),
            "vendor_registration_number": self.vendor_registration_number.to_dict(
                mask_sensitive=mask_sensitive
            ),
            "vendor_address": self.vendor_address.to_dict(mask_sensitive=mask_sensitive),
            "vendor_email": self.vendor_email.to_dict(mask_sensitive=mask_sensitive),
            "vendor_phone": self.vendor_phone.to_dict(mask_sensitive=mask_sensitive),
            "vendor_country": self.vendor_country.to_dict(mask_sensitive=mask_sensitive),
            "vendor_bank_details": self.vendor_bank_details.to_dict(mask_sensitive=mask_sensitive),
        }


@dataclass(frozen=True, slots=True)
class BuyerInfoSection:
    buyer_name: ExtractedField[str]
    buyer_legal_name: ExtractedField[str]
    buyer_tax_id: ExtractedField[str]
    buyer_address: ExtractedField[str]
    billing_address: ExtractedField[str]
    shipping_address: ExtractedField[str]

    def to_dict(self, *, mask_sensitive: bool = True) -> dict[str, Any]:
        return {
            "buyer_name": self.buyer_name.to_dict(mask_sensitive=mask_sensitive),
            "buyer_legal_name": self.buyer_legal_name.to_dict(mask_sensitive=mask_sensitive),
            "buyer_tax_id": self.buyer_tax_id.to_dict(mask_sensitive=mask_sensitive),
            "buyer_address": self.buyer_address.to_dict(mask_sensitive=mask_sensitive),
            "billing_address": self.billing_address.to_dict(mask_sensitive=mask_sensitive),
            "shipping_address": self.shipping_address.to_dict(mask_sensitive=mask_sensitive),
        }


@dataclass(frozen=True, slots=True)
class InvoiceReferencesSection:
    invoice_number: ExtractedField[str]
    purchase_order_number: ExtractedField[str]
    delivery_note_reference: ExtractedField[str]
    vendor_reference: ExtractedField[str]
    customer_reference: ExtractedField[str]
    contract_reference: ExtractedField[str]
    other_document_references: tuple[ExtractedField[str], ...] = ()

    def to_dict(self, *, mask_sensitive: bool = True) -> dict[str, Any]:
        return {
            "invoice_number": self.invoice_number.to_dict(mask_sensitive=mask_sensitive),
            "purchase_order_number": self.purchase_order_number.to_dict(
                mask_sensitive=mask_sensitive
            ),
            "delivery_note_reference": self.delivery_note_reference.to_dict(
                mask_sensitive=mask_sensitive
            ),
            "vendor_reference": self.vendor_reference.to_dict(mask_sensitive=mask_sensitive),
            "customer_reference": self.customer_reference.to_dict(mask_sensitive=mask_sensitive),
            "contract_reference": self.contract_reference.to_dict(mask_sensitive=mask_sensitive),
            "other_document_references": [
                r.to_dict(mask_sensitive=mask_sensitive) for r in self.other_document_references
            ],
        }


@dataclass(frozen=True, slots=True)
class InvoiceDatesSection:
    invoice_date: ExtractedField[date]
    due_date: ExtractedField[date]
    service_date: ExtractedField[date]
    delivery_date: ExtractedField[date]
    order_date: ExtractedField[date]
    tax_point_date: ExtractedField[date]

    def to_dict(self, *, mask_sensitive: bool = True) -> dict[str, Any]:
        return {
            "invoice_date": self.invoice_date.to_dict(mask_sensitive=mask_sensitive),
            "due_date": self.due_date.to_dict(mask_sensitive=mask_sensitive),
            "service_date": self.service_date.to_dict(mask_sensitive=mask_sensitive),
            "delivery_date": self.delivery_date.to_dict(mask_sensitive=mask_sensitive),
            "order_date": self.order_date.to_dict(mask_sensitive=mask_sensitive),
            "tax_point_date": self.tax_point_date.to_dict(mask_sensitive=mask_sensitive),
        }


@dataclass(frozen=True, slots=True)
class FinancialAmountsSection:
    currency: ExtractedField[str]
    subtotal: ExtractedField[Decimal]
    discount_amount: ExtractedField[Decimal]
    taxable_amount: ExtractedField[Decimal]
    tax_amount: ExtractedField[Decimal]
    shipping_amount: ExtractedField[Decimal]
    other_charges: ExtractedField[Decimal]
    withholding_amount: ExtractedField[Decimal]
    rounding_amount: ExtractedField[Decimal]
    total_amount: ExtractedField[Decimal]
    amount_paid: ExtractedField[Decimal]
    balance_due: ExtractedField[Decimal]
    tax_inclusive_indicator: str | None = None
    sign_context: str = "STANDARD"  # "STANDARD", "CREDIT", "DEBIT"

    def to_dict(self, *, mask_sensitive: bool = True) -> dict[str, Any]:
        return {
            "currency": self.currency.to_dict(mask_sensitive=mask_sensitive),
            "subtotal": self.subtotal.to_dict(mask_sensitive=mask_sensitive),
            "discount_amount": self.discount_amount.to_dict(mask_sensitive=mask_sensitive),
            "taxable_amount": self.taxable_amount.to_dict(mask_sensitive=mask_sensitive),
            "tax_amount": self.tax_amount.to_dict(mask_sensitive=mask_sensitive),
            "shipping_amount": self.shipping_amount.to_dict(mask_sensitive=mask_sensitive),
            "other_charges": self.other_charges.to_dict(mask_sensitive=mask_sensitive),
            "withholding_amount": self.withholding_amount.to_dict(mask_sensitive=mask_sensitive),
            "rounding_amount": self.rounding_amount.to_dict(mask_sensitive=mask_sensitive),
            "total_amount": self.total_amount.to_dict(mask_sensitive=mask_sensitive),
            "amount_paid": self.amount_paid.to_dict(mask_sensitive=mask_sensitive),
            "balance_due": self.balance_due.to_dict(mask_sensitive=mask_sensitive),
            "tax_inclusive_indicator": self.tax_inclusive_indicator,
            "sign_context": self.sign_context,
        }


@dataclass(frozen=True, slots=True)
class TaxEntry:
    """Single extracted tax line (multi-jurisdiction; no calculation performed in DEX-5)."""

    tax_type: str | None
    tax_rate: Decimal | None
    taxable_base: Decimal | None
    tax_amount: Decimal | None
    tax_jurisdiction: str | None
    tax_registration_reference: str | None
    source_page: int
    source_element_id: str | None
    raw_text: str
    status: FieldStatus

    def to_dict(self) -> dict[str, Any]:
        return {
            "tax_type": self.tax_type,
            "tax_rate": str(self.tax_rate) if self.tax_rate is not None else None,
            "taxable_base": str(self.taxable_base) if self.taxable_base is not None else None,
            "tax_amount": str(self.tax_amount) if self.tax_amount is not None else None,
            "tax_jurisdiction": self.tax_jurisdiction,
            "tax_registration_reference": self.tax_registration_reference,
            "source_page": self.source_page,
            "source_element_id": self.source_element_id,
            "raw_text": self.raw_text[:200],
            "status": self.status.value,
        }


@dataclass(frozen=True, slots=True)
class PaymentInfoSection:
    payment_terms: ExtractedField[str]
    payment_method: ExtractedField[str]
    payment_reference: ExtractedField[str]
    bank_account_name: ExtractedField[str]
    bank_account_number: ExtractedField[str]
    bank_identifier: ExtractedField[str]
    remittance_information: ExtractedField[str]

    def to_dict(self, *, mask_sensitive: bool = True) -> dict[str, Any]:
        return {
            "payment_terms": self.payment_terms.to_dict(mask_sensitive=mask_sensitive),
            "payment_method": self.payment_method.to_dict(mask_sensitive=mask_sensitive),
            "payment_reference": self.payment_reference.to_dict(mask_sensitive=mask_sensitive),
            "bank_account_name": self.bank_account_name.to_dict(mask_sensitive=mask_sensitive),
            "bank_account_number": self.bank_account_number.to_dict(mask_sensitive=mask_sensitive),
            "bank_identifier": self.bank_identifier.to_dict(mask_sensitive=mask_sensitive),
            "remittance_information": self.remittance_information.to_dict(
                mask_sensitive=mask_sensitive
            ),
        }


@dataclass(frozen=True, slots=True)
class LineItemRecord:
    """Extracted line item using exact `Decimal` (no arithmetic validation in DEX-5)."""

    line_item_id: str
    source_line_number: int
    description: str | None
    product_code: str | None
    sku: str | None
    service_code: str | None
    quantity: Decimal | None
    unit_of_measure: str | None
    unit_price: Decimal | None
    discount_rate: Decimal | None
    discount_amount: Decimal | None
    tax_rate: Decimal | None
    tax_amount: Decimal | None
    line_subtotal: Decimal | None
    line_total: Decimal | None
    currency: str | None
    source_page: int
    source_table_id: str
    source_row_id: str
    raw_row_text: str
    status: FieldStatus
    review_required: bool = False
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        def _dec(val: Decimal | None) -> str | None:
            return str(val) if val is not None else None

        return {
            "line_item_id": self.line_item_id,
            "source_line_number": self.source_line_number,
            "description": self.description,
            "product_code": self.product_code,
            "sku": self.sku,
            "service_code": self.service_code,
            "quantity": _dec(self.quantity),
            "unit_of_measure": self.unit_of_measure,
            "unit_price": _dec(self.unit_price),
            "discount_rate": _dec(self.discount_rate),
            "discount_amount": _dec(self.discount_amount),
            "tax_rate": _dec(self.tax_rate),
            "tax_amount": _dec(self.tax_amount),
            "line_subtotal": _dec(self.line_subtotal),
            "line_total": _dec(self.line_total),
            "currency": self.currency,
            "source_page": self.source_page,
            "source_table_id": self.source_table_id,
            "source_row_id": self.source_row_id,
            "raw_row_text": self.raw_row_text[:300],
            "status": self.status.value,
            "review_required": self.review_required,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class CanonicalInvoiceRecord:
    """Canonical structured invoice / credit note / debit note output for DEX-6."""

    document_info: DocumentInfoSection
    vendor_info: VendorInfoSection
    buyer_info: BuyerInfoSection
    references: InvoiceReferencesSection
    dates: InvoiceDatesSection
    financials: FinancialAmountsSection
    tax_entries: tuple[TaxEntry, ...]
    payment_info: PaymentInfoSection
    line_items: tuple[LineItemRecord, ...]
    extraction_status: ExtractionStatus
    review_required: bool
    review_reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    errors: tuple[PageExtractionError, ...]
    vendor_template_id: str | None = None
    source_sha256: str = ""
    page_numbers: tuple[int, ...] = ()

    def to_dict(self, *, mask_sensitive: bool = False) -> dict[str, Any]:
        return {
            "document_info": self.document_info.to_dict(),
            "vendor_info": self.vendor_info.to_dict(mask_sensitive=mask_sensitive),
            "buyer_info": self.buyer_info.to_dict(mask_sensitive=mask_sensitive),
            "references": self.references.to_dict(mask_sensitive=mask_sensitive),
            "dates": self.dates.to_dict(mask_sensitive=mask_sensitive),
            "financials": self.financials.to_dict(mask_sensitive=mask_sensitive),
            "tax_entries": [t.to_dict() for t in self.tax_entries],
            "payment_info": self.payment_info.to_dict(mask_sensitive=mask_sensitive),
            "line_items": [li.to_dict() for li in self.line_items],
            "extraction_status": self.extraction_status.value,
            "review_required": self.review_required,
            "review_reasons": list(self.review_reasons),
            "warnings": list(self.warnings),
            "errors": [e.to_dict() for e in self.errors],
            "vendor_template_id": self.vendor_template_id,
            "source_sha256": self.source_sha256,
            "page_numbers": list(self.page_numbers),
        }

    def to_public_dict(self) -> dict[str, Any]:
        payload = self.to_dict(mask_sensitive=True)
        payload["errors"] = [e.to_public_dict() for e in self.errors]
        return payload


@dataclass(frozen=True, slots=True)
class VendorTemplate:
    """Scoped vendor-specific extraction rule override (never affects unrelated vendors)."""

    template_id: str
    vendor_match_pattern: str
    version: str = "1.0.0"
    date_order: str | None = None  # "DMY", "MDY", "YMD"
    number_locale: str | None = None  # "DOT_DECIMAL", "COMMA_DECIMAL"
    default_currency: str | None = None
    column_aliases: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.template_id.strip() or not self.vendor_match_pattern.strip():
            raise ProcessingError(
                "VendorTemplate requires non-empty template_id and vendor_match_pattern.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "vendor_match_pattern": self.vendor_match_pattern,
            "version": self.version,
            "date_order": self.date_order,
            "number_locale": self.number_locale,
            "default_currency": self.default_currency,
            "column_aliases": {k: list(v) for k, v in sorted(self.column_aliases.items())},
        }


DEFAULT_COLUMN_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "description": ("description", "item description", "particulars", "item", "service", "details"),  # noqa: E501
    "product_code": ("product code", "item code", "part no", "part number", "code"),
    "sku": ("sku",),
    "service_code": ("service code", "hsn", "sac", "hsn/sac"),
    "quantity": ("qty", "quantity", "units", "hours", "hrs"),
    "unit_of_measure": ("uom", "unit", "measure"),
    "unit_price": ("unit price", "rate", "price", "unit cost", "unit rate"),
    "discount_rate": ("disc %", "discount %", "discount rate", "disc rate"),
    "discount_amount": ("discount", "disc", "discount amount", "disc amt"),
    "tax_rate": ("tax %", "vat %", "gst %", "tax rate", "vat rate", "gst rate"),
    "tax_amount": ("tax amount", "tax amt", "vat amount", "gst amount", "tax", "vat", "gst"),
    "line_subtotal": ("subtotal", "net", "net amount", "taxable", "line subtotal"),
    "line_total": ("line total", "total", "amount", "line amount", "gross", "ext price"),
}


@dataclass(frozen=True, slots=True)
class Dex5Config:
    """Centralised versioned configuration for DEX-5 extraction."""

    schema_version: str = DEX5_SCHEMA_VERSION
    rules_version: str = DEX5_RULES_VERSION
    date_order: str = "AUTO_UNAMBIGUOUS"  # "AUTO_UNAMBIGUOUS", "DMY", "MDY", "YMD"
    number_locale: str = "AUTO_UNAMBIGUOUS"  # "AUTO_UNAMBIGUOUS", "DOT_DECIMAL", "COMMA_DECIMAL"
    configured_currency: str | None = None
    mask_sensitive_payment_fields: bool = True
    enable_ml_extractor: bool = False
    max_line_items: int = 2_000
    max_concurrency: int = 4
    vendor_templates: tuple[VendorTemplate, ...] = ()
    column_aliases: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: dict(DEFAULT_COLUMN_ALIASES)
    )

    def __post_init__(self) -> None:
        if self.date_order not in {"AUTO_UNAMBIGUOUS", "DMY", "MDY", "YMD"}:
            raise ProcessingError(
                f"Unsupported date_order: {self.date_order!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.number_locale not in {"AUTO_UNAMBIGUOUS", "DOT_DECIMAL", "COMMA_DECIMAL"}:
            raise ProcessingError(
                f"Unsupported number_locale: {self.number_locale!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_line_items <= 0 or self.max_concurrency <= 0 or self.max_concurrency > 16:
            raise ProcessingError(
                "max_line_items must be > 0 and max_concurrency in 1..16.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "rules_version": self.rules_version,
            "date_order": self.date_order,
            "number_locale": self.number_locale,
            "configured_currency": self.configured_currency,
            "mask_sensitive_payment_fields": self.mask_sensitive_payment_fields,
            "enable_ml_extractor": self.enable_ml_extractor,
            "max_line_items": self.max_line_items,
            "max_concurrency": self.max_concurrency,
            "vendor_templates": [t.to_dict() for t in self.vendor_templates],
            "column_aliases": {k: list(v) for k, v in sorted(self.column_aliases.items())},
        }


@dataclass(frozen=True, slots=True)
class Dex5ExtractionManifest:
    extraction_id: str
    source_file_id: str
    source_document_id: str
    source_sha256: str
    derived_document_count: int
    extracted_invoice_count: int
    skipped_non_invoice_count: int
    failed_count: int
    rules_version: str
    schema_version: str
    duration_ms: int
    peak_traced_memory_bytes: int | None
    generated_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "extraction_id": self.extraction_id,
            "source_file_id": self.source_file_id,
            "source_document_id": self.source_document_id,
            "source_sha256": self.source_sha256,
            "derived_document_count": self.derived_document_count,
            "extracted_invoice_count": self.extracted_invoice_count,
            "skipped_non_invoice_count": self.skipped_non_invoice_count,
            "failed_count": self.failed_count,
            "rules_version": self.rules_version,
            "schema_version": self.schema_version,
            "duration_ms": self.duration_ms,
            "peak_traced_memory_bytes": self.peak_traced_memory_bytes,
            "generated_at": self.generated_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class Dex5BatchExtractionResult:
    """Complete output of DEX-5 over one DEX-4 `SourceDocumentAnalysis`."""

    manifest: Dex5ExtractionManifest
    records: tuple[CanonicalInvoiceRecord, ...]
    non_invoice_summaries: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...]
    errors: tuple[PageExtractionError, ...]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "manifest": self.manifest.to_dict(),
            "records": [r.to_public_dict() for r in self.records],
            "non_invoice_summaries": list(self.non_invoice_summaries),
            "warnings": list(self.warnings),
            "errors": [e.to_public_dict() for e in self.errors],
        }

# DEX-5 — Canonical Invoice Schema & DEX-6 Contract (`dex5.v1`)

**Schema Version:** `dex5.v1`
**Rules Version:** `dex5.rules.v1`
**Supported Categories:** `INVOICE`, `CREDIT_NOTE`, `DEBIT_NOTE` (`SUPPORTED_INVOICE_CATEGORIES`)

---

## 1. Status Distinction (Mandatory Contract Rule)

DEX-5 **never** conflates extraction with validation or real-world correctness:

| Concept | Owner | DEX-5 Representation |
|---|---|---|
| Raw extracted text | DEX-5 | `ExtractedField.raw_value` and `source_text` |
| Parsed / normalised value | DEX-5 | `ExtractedField.value` (`str`, `date`, or exact `Decimal`) |
| Uncertain / conflicting value | DEX-5 | `FieldStatus.AMBIGUOUS` / `REVIEW_REQUIRED` + `alternative_candidates` |
| Unparseable value | DEX-5 | `FieldStatus.INVALID` + `raw_value` retained + `value=None` |
| Missing value | DEX-5 | `FieldStatus.MISSING` + `value=None` (never defaulted to `0`, `""`, or today's date) |
| Confidence score | DEX-5 | `confidence=None` for deterministic rules (never fabricated probabilities) |
| Arithmetic / tax / business validation | **DEX-6** | **Not performed in DEX-5** |
| Human approval / review lifecycle | **DEX-7** | Only `review_required: bool` and `review_reasons: tuple[str, ...]` emitted |

---

## 2. Top-Level `Dex5BatchExtractionResult`

Returned by `extract_documents_dex5(analysis, config=..., ml_extractor=...)`:

| Field | Type | Description |
|---|---|---|
| `manifest` | `Dex5ExtractionManifest` | Deterministic batch `extraction_id`, `source_file_id`, `source_document_id`, `source_sha256`, counts (`derived_document_count`, `extracted_invoice_count`, `skipped_non_invoice_count`, `failed_count`), `rules_version`, `schema_version`, `duration_ms`, `peak_traced_memory_bytes`, `generated_at` |
| `records` | `tuple[CanonicalInvoiceRecord, ...]` | One record per extracted `INVOICE`, `CREDIT_NOTE`, or `DEBIT_NOTE` derived document |
| `non_invoice_summaries` | `tuple[dict[str, Any], ...]` | Pass-through summaries for non-invoice categories (never forced into invoice records) |
| `warnings` | `tuple[str, ...]` | Batch-level warnings |
| `errors` | `tuple[PageExtractionError, ...]` | Per-document isolated failures (do not abort sibling derived documents) |

Use `to_public_dict()` for customer-facing or logged payloads so sensitive payment fields and internal error diagnostics are masked/redacted.

---

## 3. `CanonicalInvoiceRecord` Sections

### A. `document_info: DocumentInfoSection`
- `document_id`, `source_file_id`, `derived_document_id`
- `document_type: DocumentCategory` (`INVOICE` | `CREDIT_NOTE` | `DEBIT_NOTE`)
- `document_reference: str | None` (mirrors `references.invoice_number.value`)
- `extraction_id` (deterministic `ext_<sha256[:24]>`), `extraction_version`, `schema_version`
- `source_page_count: int`, `processing_timestamp: datetime`

### B. `vendor_info: VendorInfoSection`
`ExtractedField[str]` members:
- `vendor_name`, `vendor_legal_name`, `vendor_tax_id`, `vendor_registration_number`, `vendor_address`, `vendor_email`, `vendor_phone`, `vendor_country`, `vendor_bank_details` (`is_sensitive=True`)

### C. `buyer_info: BuyerInfoSection`
`ExtractedField[str]` members:
- `buyer_name`, `buyer_legal_name`, `buyer_tax_id`, `buyer_address`, `billing_address`, `shipping_address`

### D. `references: InvoiceReferencesSection`
`ExtractedField[str]` members:
- `invoice_number`, `purchase_order_number`, `delivery_note_reference`, `vendor_reference`, `customer_reference`, `contract_reference`, plus `other_document_references: tuple[ExtractedField[str], ...]`

### E. `dates: InvoiceDatesSection`
`ExtractedField[date]` members (serialized as ISO `YYYY-MM-DD`):
- `invoice_date`, `due_date`, `service_date`, `delivery_date`, `order_date`, `tax_point_date`

### F. `financials: FinancialAmountsSection`
- `currency: ExtractedField[str]` (ISO code when unambiguous or configured default with warning; never silently assumed)
- Exact `ExtractedField[Decimal]` members (serialized as strings to preserve exact precision — never JSON floats):
  - `subtotal`, `discount_amount`, `taxable_amount`, `tax_amount`, `shipping_amount`, `other_charges`, `withholding_amount`, `rounding_amount`, `total_amount`, `amount_paid`, `balance_due`
- `tax_inclusive_indicator: str | None` (`"TAX_INCLUSIVE"`, `"TAX_EXCLUSIVE"`, or `None`)
- `sign_context: str` (`"STANDARD"`, `"CREDIT"`, `"DEBIT"`)

### G. `tax_entries: tuple[TaxEntry, ...]`
Each `TaxEntry` stores `tax_type`, `tax_rate: Decimal | None`, `taxable_base: Decimal | None`, `tax_amount: Decimal | None`, `tax_jurisdiction`, `tax_registration_reference`, `source_page`, `source_element_id`, `raw_text`, `status`. Multi-rate and multi-jurisdiction invoices emit multiple entries without computing or checking totals.

### H. `payment_info: PaymentInfoSection`
`ExtractedField[str]` members:
- `payment_terms`, `payment_method`, `payment_reference`, `remittance_information`
- Sensitive masked fields (`is_sensitive=True`): `bank_account_name`, `bank_account_number`, `bank_identifier`

When `to_dict(mask_sensitive=True)` or `to_public_dict()` is called:
- `raw_value` and `value` retain only the last 4 alphanumeric characters (all leading characters become `*`; values of length <= 4 become `"****"`).
- `source_text` becomes `"[REDACTED_SENSITIVE_PAYMENT]"`.
- `alternative_candidates` is emptied (`[]`).

### I. `line_items: tuple[LineItemRecord, ...]`
- Deterministic `line_item_id` (`li_<sha256[:24]>`) from `(derived_document_id, table_id, page_number, row_index)`
- `source_line_number` (1-indexed sequence across merged/continued tables)
- Text fields: `description`, `product_code`, `sku`, `service_code`, `unit_of_measure`, `currency`
- Exact `Decimal | None` fields: `quantity`, `unit_price`, `discount_rate`, `discount_amount`, `tax_rate`, `tax_amount`, `line_subtotal`, `line_total`
- Provenance: `source_page`, `source_table_id`, `source_row_id`, `raw_row_text`
- Flags: `status: FieldStatus`, `review_required: bool`, `warnings: tuple[str, ...]`

### J. Record-Level Status & Lineage
- `extraction_status: ExtractionStatus`
- `review_required: bool`, `review_reasons: tuple[str, ...]`
- `warnings: tuple[str, ...]`, `errors: tuple[PageExtractionError, ...]`
- `vendor_template_id: str | None`, `source_sha256: str`, `page_numbers: tuple[int, ...]`

---

## 4. `ExtractedField[T]` Envelope

```text
field_name             str
raw_value              str | None
value                  T | None  (str | date | Decimal)
source_text            str | None
source_page            int | None
source_bbox            BoundingBox | None
source_region          str | None
source_element_id      str | None
extraction_method      str  ("RULE_PATTERN" | "REGION_HEURISTIC" | "VENDOR_TEMPLATE" | "CONFIG_DEFAULT" | "NONE")
rule_version           str  ("dex5.rules.v1")
confidence             float | None  (None for deterministic rules)
status                 FieldStatus
review_required        bool
uncertainty_reason     str | None
alternative_candidates tuple[FieldCandidate, ...]
is_sensitive           bool
```

---

## 5. DEX-6 Consumption Guidance

1. Check `doc.document_info.schema_version == "dex5.v1"` before applying validation rules.
2. Treat `Decimal` values serialized as strings using `Decimal(str_val)` — never `float(...)`.
3. Never coerce `MISSING`, `AMBIGUOUS`, or `INVALID` monetary fields to `Decimal("0")`.
4. Respect `financials.sign_context` (`CREDIT` vs `DEBIT` vs `STANDARD`) and `financials.tax_inclusive_indicator`.
5. Keep DEX-5's `raw_value`, `source_*` provenance, and `extraction_status` immutable; record DEX-6 validation outcomes in DEX-6's own validation envelope.
6. Check `line_items[i].review_required` before using a malformed or unmapped row in subtotal reconciliation.

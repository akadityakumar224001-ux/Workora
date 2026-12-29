"""End-to-end DEX-1..DEX-5 integration tests for headers, parties, bundles, and privacy."""

from __future__ import annotations

import io
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from tests.fixtures.pdf_extraction_builders import (
    PdfPageSpec,
    build_rich_pdf,
    hline_cmd,
    text_cmd,
    vline_cmd,
)
from workora_engine.core.logging import configure_logging
from workora_engine.core.models import JobId
from workora_engine.services.document_extraction import (
    Dex5Config,
    DocumentCategory,
    DocumentMetadataStore,
    ExtractionStatus,
    FieldStatus,
    VendorTemplate,
    analyze_document_dex4,
    extract_documents_dex5,
    extract_pdf_document,
    ingest_document_stream,
)
from workora_engine.storage.local import LocalStorageBackend

from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _run_dex1_to_dex5(
    tmp_path: Path, pdf_bytes: bytes, *, cfg: Dex5Config | None = None
):
    storage = LocalStorageBackend(tmp_path / "storage")
    ing = ingest_document_stream(
        io.BytesIO(pdf_bytes),
        original_filename="inv_bundle.pdf",
        job_id=JobId.generate(),
        storage=storage,
        metadata_store=DocumentMetadataStore(context=_P181_CTX),
    )
    dex2 = extract_pdf_document(ing, storage=storage)
    dex4 = analyze_document_dex4(dex2)
    dex5 = extract_documents_dex5(dex4, config=cfg or Dex5Config(), measure_memory=True)
    return dex5, dex4


def test_full_invoice_extraction_decimal_masking_and_zero_sensitive_logs(tmp_path: Path) -> None:
    secret_iban = "GB29NWBK60161331926819"
    secret_acct = "1234567890"
    log_buf = io.StringIO()
    configure_logging(level="INFO", component="test", stream=log_buf)

    p1 = (
        text_cmd(50, 750, "TAX INVOICE")
        + text_cmd(50, 725, "Vendor: Alpha Tech Solutions Ltd")
        + text_cmd(50, 705, "VAT No: GB999888777")
        + text_cmd(50, 685, "Bill To: Beta Manufacturing LLC")
        + text_cmd(50, 665, "Ship To: Beta Warehouse North")
        + text_cmd(50, 645, "Invoice No: INV-2026-042")
        + text_cmd(50, 625, "PO Number: PO-8812")
        + text_cmd(50, 605, "Invoice Date: 2026-02-14")
        + text_cmd(50, 585, "Due Date: 2026-03-16")
        + text_cmd(50, 565, "Payment Terms: Net 30")
        + hline_cmd(40, 520, 540)
        + text_cmd(50, 500, "Description")
        + text_cmd(240, 500, "Qty")
        + text_cmd(320, 500, "Unit Price")
        + text_cmd(430, 500, "Total")
        + text_cmd(50, 478, "Cloud Hosting")
        + text_cmd(240, 478, "2")
        + text_cmd(320, 478, "125.50")
        + text_cmd(430, 478, "251.00")
        + hline_cmd(40, 465, 540)
        + vline_cmd(40, 465, 520)
        + text_cmd(50, 380, "Subtotal: GBP 251.00")
        + text_cmd(50, 360, "VAT @ 20%: GBP 50.20")
        + text_cmd(50, 340, "Grand Total: GBP 301.20")
        + text_cmd(50, 290, f"Bank Details IBAN: {secret_iban}")
        + text_cmd(50, 270, f"Account Number: {secret_acct}")
        + text_cmd(50, 40, "Page 1 of 1")
    )
    res, _dex4 = _run_dex1_to_dex5(tmp_path, build_rich_pdf([PdfPageSpec(p1)]))
    assert res.manifest.extracted_invoice_count == 1
    assert res.manifest.skipped_non_invoice_count == 0
    rec = res.records[0]

    assert rec.document_info.document_type is DocumentCategory.INVOICE
    assert rec.vendor_info.vendor_name.value == "Alpha Tech Solutions Ltd"
    assert rec.vendor_info.vendor_tax_id.value == "GB999888777"
    assert rec.buyer_info.buyer_name.value == "Beta Manufacturing LLC"
    assert rec.buyer_info.shipping_address.value == "Beta Warehouse North"
    assert rec.references.invoice_number.value == "INV-2026-042"
    assert rec.references.purchase_order_number.value == "PO-8812"
    assert rec.dates.invoice_date.value == date(2026, 2, 14)
    assert rec.dates.due_date.value == date(2026, 3, 16)
    assert rec.financials.currency.value == "GBP"
    assert rec.financials.subtotal.value == Decimal("251.00")
    assert rec.financials.tax_amount.value == Decimal("50.20")
    assert rec.financials.total_amount.value == Decimal("301.20")
    assert rec.payment_info.payment_terms.value == "Net 30"
    assert len(rec.line_items) == 1
    assert rec.line_items[0].quantity == Decimal("2")
    assert rec.line_items[0].unit_price == Decimal("125.50")
    assert rec.line_items[0].line_total == Decimal("251.00")
    # Confidence never fabricated!
    assert rec.financials.total_amount.confidence is None
    # Sensitive payment details masked in public dict!
    pub_json = json.dumps(rec.to_public_dict())
    assert secret_iban not in pub_json
    assert secret_acct not in pub_json
    assert "6819" in pub_json  # Last 4 retained
    assert "7890" in pub_json
    # Zero sensitive data in logs!
    logs = log_buf.getvalue()
    assert secret_iban not in logs
    assert secret_acct not in logs
    assert "301.20" not in logs
    # Repeatability: identical extraction_id and line_item_id.
    res2, _ = _run_dex1_to_dex5(tmp_path / "r2", build_rich_pdf([PdfPageSpec(p1)]))
    assert res.records[0].document_info.extraction_id == res2.records[0].document_info.extraction_id  # noqa: E501
    assert res.records[0].line_items[0].line_item_id == res2.records[0].line_items[0].line_item_id


def test_mixed_bundle_credit_note_non_invoice_and_vendor_template_isolation(
    tmp_path: Path,
) -> None:
    # Doc 1: Credit Note from ACME GMBH matching scoped vendor template (DMY + EUR).
    p1 = (
        text_cmd(50, 740, "CREDIT NOTE")
        + text_cmd(50, 715, "Supplier: ACME GMBH")
        + text_cmd(50, 690, "Credit Note No: CN-100")
        + text_cmd(50, 665, "Invoice Date: 03/04/2026")
        + text_cmd(50, 640, "Grand Total: -100,50")
        + text_cmd(50, 40, "Page 1 of 1")
    )
    # Doc 2: Purchase Order -> MUST be skipped from invoice records!
    p2 = (
        text_cmd(50, 740, "PURCHASE ORDER")
        + text_cmd(50, 715, "Supplier: OTHER CORP")
        + text_cmd(50, 690, "PO Number: PO-999")
        + text_cmd(50, 40, "Page 1 of 1")
    )
    # Doc 3: Invoice from unrelated vendor with ambiguous date & missing currency!
    p3 = (
        text_cmd(50, 740, "TAX INVOICE")
        + text_cmd(50, 715, "Vendor: Unrelated Co")
        + text_cmd(50, 690, "Invoice No: INV-77")
        + text_cmd(50, 665, "Invoice Date: 03/04/2026")
        + text_cmd(50, 640, "Grand Total: 500.00")
        + text_cmd(50, 615, "Grand Total: 600.00")  # Conflicting total candidates!
        + text_cmd(50, 40, "Page 1 of 1")
    )
    cfg = Dex5Config(
        vendor_templates=(
            VendorTemplate(
                template_id="tpl_acme_de",
                vendor_match_pattern=r"ACME GMBH",
                date_order="DMY",
                number_locale="COMMA_DECIMAL",
                default_currency="EUR",
            ),
        )
    )
    res, _ = _run_dex1_to_dex5(
        tmp_path, build_rich_pdf([PdfPageSpec(p1), PdfPageSpec(p2), PdfPageSpec(p3)]), cfg=cfg
    )
    assert res.manifest.extracted_invoice_count == 2
    assert res.manifest.skipped_non_invoice_count == 1
    assert res.non_invoice_summaries[0]["document_type"] == "PURCHASE_ORDER"

    cn, inv_ambig = res.records
    assert cn.document_info.document_type is DocumentCategory.CREDIT_NOTE
    assert cn.vendor_template_id == "tpl_acme_de"
    assert cn.financials.sign_context == "CREDIT"
    assert cn.dates.invoice_date.value == date(2026, 4, 3)  # DMY template applied ONLY to ACME!
    assert cn.financials.currency.value == "EUR"
    assert cn.financials.total_amount.value == Decimal("-100.50")

    # Template must NOT leak to Unrelated Co!
    assert inv_ambig.vendor_template_id is None
    assert inv_ambig.dates.invoice_date.status is FieldStatus.AMBIGUOUS
    assert inv_ambig.dates.invoice_date.value is None
    assert inv_ambig.financials.currency.status is FieldStatus.MISSING
    assert inv_ambig.financials.total_amount.status is FieldStatus.AMBIGUOUS
    assert len(inv_ambig.financials.total_amount.alternative_candidates) == 2
    assert inv_ambig.extraction_status is ExtractionStatus.REVIEW_REQUIRED

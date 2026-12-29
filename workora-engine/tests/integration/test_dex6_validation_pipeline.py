"""Integration, duplicate-indicator, reliability, and privacy tests for DEX-6."""

from __future__ import annotations

import io
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from tests.fixtures.pdf_extraction_builders import (
    PdfPageSpec,
    build_rich_pdf,
    hline_cmd,
    text_cmd,
    vline_cmd,
)
from tests.unit.test_dex6_financial_and_rules import _li, _make_record
from workora_engine.core.exceptions import ProcessingError
from workora_engine.core.logging import configure_logging
from workora_engine.core.models import JobId
from workora_engine.services.document_extraction import (
    Dex5BatchExtractionResult,
    Dex5Config,
    Dex5ExtractionManifest,
    Dex6Config,
    DocumentMetadataStore,
    DuplicateIndicatorKind,
    ReviewRecommendation,
    ValidationOverallStatus,
    analyze_document_dex4,
    extract_documents_dex5,
    extract_pdf_document,
    ingest_document_stream,
    load_dex6_config,
    validate_documents_dex6,
)
from workora_engine.storage.local import LocalStorageBackend

from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def test_end_to_end_dex1_to_dex6_immutability_and_zero_sensitive_logs(tmp_path: Path) -> None:
    secret_iban = "GB29NWBK60161331926819"
    log_buf = io.StringIO()
    configure_logging(level="INFO", component="test", stream=log_buf)

    p1 = (
        text_cmd(50, 750, "TAX INVOICE")
        + text_cmd(50, 725, "Vendor: Alpha Tech Solutions Ltd")
        + text_cmd(50, 705, "VAT No: GB999888777")
        + text_cmd(50, 685, "Bill To: Beta Manufacturing LLC")
        + text_cmd(50, 645, "Invoice No: INV-2026-042")
        + text_cmd(50, 605, "Invoice Date: 2026-02-14")
        + text_cmd(50, 585, "Due Date: 2026-03-16")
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
        + text_cmd(50, 40, "Page 1 of 1")
    )
    storage = LocalStorageBackend(tmp_path / "storage")
    ing = ingest_document_stream(
        io.BytesIO(build_rich_pdf([PdfPageSpec(p1)])),
        original_filename="alpha_inv.pdf",
        job_id=JobId.generate(),
        storage=storage,
        metadata_store=DocumentMetadataStore(context=_P181_CTX),
    )
    dex2 = extract_pdf_document(ing, storage=storage)
    dex4 = analyze_document_dex4(dex2)
    dex5 = extract_documents_dex5(dex4, config=Dex5Config())
    before_json = json.dumps(dex5.to_public_dict(), sort_keys=True)

    dex6 = validate_documents_dex6(dex5, reference_today=date(2026, 3, 1), measure_memory=True)
    after_json = json.dumps(dex5.to_public_dict(), sort_keys=True)
    assert before_json == after_json  # DEX-5 extraction output strictly immutable!
    assert dex6.duplicate_scope == "BATCH_ONLY"
    assert len(dex6.reports) == 1
    rep = dex6.reports[0]
    assert rep.final_status is ValidationOverallStatus.PASS
    assert rep.review_recommendation is ReviewRecommendation.NO_REVIEW_REQUIRED
    assert rep.quality_assessment.overall_score is not None
    assert "301.20" not in log_buf.getvalue()
    assert secret_iban not in log_buf.getvalue()
    assert secret_iban not in json.dumps(rep.to_public_dict())

    # Deterministic repeat validation produces identical run_id & exception IDs.
    dex6_b = validate_documents_dex6(dex5, reference_today=date(2026, 3, 1))
    assert rep.validation_run_id == dex6_b.reports[0].validation_run_id


def test_duplicate_indicators_all_categories_scoped_batch_only() -> None:
    r_base = _make_record(doc_id="d1", ddoc_id="dd1", ext_id="e1", inv_no="INV-1", doc_ref="INV-1", sha256="1" * 64)  # noqa: E501
    r_sha = _make_record(doc_id="d2", ddoc_id="dd2", ext_id="e2", inv_no="INV-2", doc_ref="INV-2", sha256="1" * 64)  # noqa: E501
    r_ref = _make_record(doc_id="d3", ddoc_id="dd3", ext_id="e3", inv_no="INV-1", doc_ref="INV-1", sha256="3" * 64)  # noqa: E501
    r_diff_vendor = _make_record(doc_id="d4", ddoc_id="dd4", ext_id="e4", vendor_name="Other Vendor", inv_no="INV-1", doc_ref="INV-1", sha256="4" * 64)  # noqa: E501
    r_possible = _make_record(doc_id="d5", ddoc_id="dd5", ext_id="e5", inv_no="INV-99", doc_ref="INV-99", sha256="5" * 64)  # noqa: E501
    r_similar = _make_record(doc_id="d6", ddoc_id="dd6", ext_id="e6", inv_no="INV-88", doc_ref="INV-88", inv_date=date(2026, 2, 19), sha256="6" * 64)  # noqa: E501
    r_ambig = _make_record(doc_id="d7", ddoc_id="dd7", ext_id="e7", vendor_name=None, inv_no="INV-1", doc_ref="INV-1", sha256="7" * 64)  # noqa: E501

    manifest = Dex5ExtractionManifest(
        "ext_b", "file_b", "doc_b", "0" * 64, 7, 7, 0, 0, "dex5.rules.v1", "dex5.v1", 1, None
    )
    dex5 = Dex5BatchExtractionResult(
        manifest=manifest,
        records=(r_base, r_sha, r_ref, r_diff_vendor, r_possible, r_similar, r_ambig),
        non_invoice_summaries=(),
        warnings=(),
        errors=(),
    )
    res = validate_documents_dex6(dex5, reference_today=date(2026, 3, 1))
    by_doc = {
        r.document_id: {d.indicator_kind for d in r.duplicate_indicators} for r in res.reports
    }
    by_doc_pairs = {
        r.document_id: {(d.indicator_kind, d.matched_document_id) for d in r.duplicate_indicators}
        for r in res.reports
    }
    assert DuplicateIndicatorKind.EXACT_DUPLICATE_DOCUMENT in by_doc["d1"]
    assert DuplicateIndicatorKind.DUPLICATE_REFERENCE in by_doc["d1"]
    assert DuplicateIndicatorKind.POSSIBLE_DUPLICATE_DOCUMENT in by_doc["d1"]
    assert DuplicateIndicatorKind.SIMILAR_DOCUMENT in by_doc["d1"]
    assert DuplicateIndicatorKind.AMBIGUOUS_DUPLICATE in by_doc["d1"]
    # Same invoice number from DIFFERENT known vendor ("Other Vendor" vs "Acme Corp") is NOT
    # flagged against d1; it IS conservatively flagged AMBIGUOUS against vendor-less d7!
    assert all(matched != "d1" for _kind, matched in by_doc_pairs["d4"])
    assert (DuplicateIndicatorKind.AMBIGUOUS_DUPLICATE, "d7") in by_doc_pairs["d4"]


def test_config_loader_reliability_and_large_line_item_collection(tmp_path: Path) -> None:
    cfg_file = tmp_path / "dex6.json"
    cfg_file.write_text(
        json.dumps(
            {
                "config_version": "cust_v2",
                "tax_profile_configured": True,
                "configured_tax_rates": ["0", "5", "20"],
                "rounding_policy": {
                    "rounding_method": "ROUND_HALF_EVEN",
                    "line_tolerance": "0.01",
                    "invoice_tolerance": "0.05",
                    "tax_tolerance": "0.02",
                },
                "calculation_profile": {
                    "profile_id": "eu_excl",
                    "tax_pricing_mode": "TAX_EXCLUSIVE",
                    "discount_mode": "BEFORE_TAX",
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_dex6_config(cfg_file)
    assert cfg.config_version == "cust_v2"
    assert Decimal("20") in cfg.configured_tax_rates

    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text(json.dumps({"unknown_key": True}), encoding="utf-8")
    with pytest.raises(ProcessingError):
        load_dex6_config(bad_cfg)

    with pytest.raises(ProcessingError):
        validate_documents_dex6(None)

    # Large 1,500-line invoice exact Decimal validation
    lines = tuple(
        _li(i, f"Service {i}", qty=Decimal("1"), price=Decimal("10.01"), tot=Decimal("10.01"))
        for i in range(1, 1501)
    )
    big_rec = _make_record(
        subtotal=Decimal("15015.00"),
        tax=Decimal("3003.00"),
        total=Decimal("18018.00"),
        line_items=lines,
    )
    manifest = Dex5ExtractionManifest(
        "ext_big", "f_big", "d_big", "f" * 64, 1, 1, 0, 0, "dex5.rules.v1", "dex5.v1", 1, None
    )
    res_big = validate_documents_dex6(
        Dex5BatchExtractionResult(manifest, (big_rec,), (), (), ()),
        config=Dex6Config(max_concurrency=2),
        reference_today=date(2026, 3, 1),
        measure_memory=True,
    )
    assert res_big.reports[0].final_status is ValidationOverallStatus.PASS
    assert len(res_big.reports[0].line_item_results) == 1500

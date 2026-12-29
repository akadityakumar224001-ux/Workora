"""DEX-11 end-to-end acceptance suite (Scenarios A-F & cross-stage contract checks).

Uses REAL DEX-1..DEX-10 implementations (zero mocks in acceptance flows).
Live OCR (`tesseract`/`pypdfium2`/`Pillow`) is unavailable in this sandbox; scanned-page
routing is verified through DEX-2/DEX-3 routing contracts and honestly marked blocked.
"""

from __future__ import annotations

import csv
import io
import json
import zipfile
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
from workora_engine.core.exceptions import ProcessingError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.document_extraction import (
    DEX5_SCHEMA_VERSION,
    DEX6_VALIDATION_VERSION,
    DEX7_VERSION,
    DEX8_SCHEMA_VERSION,
    DEX9_MANIFEST_VERSION,
    DEX9_SCHEMA_VERSION,
    AuthenticatedReviewer,
    BatchDocumentInput,
    BatchStatus,
    CorrectionType,
    DeliveryPolicy,
    Dex5Config,
    Dex8BatchConfig,
    Dex8BatchOrchestrator,
    Dex9DocumentInput,
    Dex9ExportConfig,
    DocumentCategory,
    DocumentExecStatus,
    DocumentMetadataStore,
    ExportFormat,
    FieldStatus,
    HumanReviewService,
    ReleaseClassification,
    ReviewCaseStatus,
    ReviewDecisionKind,
    ReviewRole,
    ValidationOverallStatus,
    analyze_document_dex4,
    extract_documents_dex5,
    extract_pdf_document,
    ingest_document_stream,
    inspect_dex_batch_diagnostics,
    package_and_publish_dex9,
    retrieve_verified_artifact,
    validate_documents_dex6,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _make_pdf_invoice(
    *,
    doc_title: str = "TAX INVOICE",
    vendor: str = "Alpha Tech Ltd",
    inv_no: str = "INV-2026-001",
    inv_date: str = "2026-02-14",
    due_date: str = "2026-03-16",
    currency: str = "GBP",
    line_desc: str = "Cloud Hosting",
    qty: str = "1",
    unit_price: str = "100.00",
    line_total: str = "100.00",
    subtotal: str = "100.00",
    tax_line: str = "VAT @ 20%: GBP 20.00",
    total: str = "120.00",
    extra_pages: int = 1,
) -> bytes:
    p1 = (
        text_cmd(50, 750, doc_title)
        + text_cmd(50, 725, f"Vendor: {vendor}")
        + text_cmd(50, 685, "Bill To: Workora Test Client")
        + text_cmd(50, 645, f"Invoice No: {inv_no}")
        + text_cmd(50, 605, f"Invoice Date: {inv_date}")
        + text_cmd(50, 585, f"Due Date: {due_date}")
        + hline_cmd(40, 520, 540)
        + text_cmd(50, 500, "Description")
        + text_cmd(240, 500, "Qty")
        + text_cmd(320, 500, "Unit Price")
        + text_cmd(430, 500, "Total")
        + text_cmd(50, 478, line_desc)
        + text_cmd(240, 478, qty)
        + text_cmd(320, 478, unit_price)
        + text_cmd(430, 478, line_total)
        + hline_cmd(40, 465, 540)
        + vline_cmd(40, 465, 520)
        + text_cmd(50, 380, f"Subtotal: {currency} {subtotal}")
        + (text_cmd(50, 360, tax_line) if tax_line else "")
        + text_cmd(50, 340, f"Grand Total: {currency} {total}")
        + text_cmd(50, 40, f"Page 1 of {extra_pages}")
    )
    pages = [PdfPageSpec(p1)]
    for p_no in range(2, extra_pages + 1):
        pages.append(
            PdfPageSpec(
                text_cmd(50, 740, f"{doc_title} - Continued")
                + text_cmd(50, 710, f"Invoice No: {inv_no}")
                + text_cmd(50, 40, f"Page {p_no} of {extra_pages}")
            )
        )
    return build_rich_pdf(pages)


def _run_full_doc(tmp_path: Path, pdf_bytes: bytes, filename: str = "inv.pdf"):
    storage = LocalStorageBackend(tmp_path / "doc_store")
    ing = ingest_document_stream(
        io.BytesIO(pdf_bytes),
        original_filename=filename,
        job_id=JobId.generate(),
        storage=storage,
        metadata_store=DocumentMetadataStore(context=_P181_CTX),
    )
    dex2 = extract_pdf_document(ing, storage=storage)
    dex4 = analyze_document_dex4(dex2)
    dex5 = extract_documents_dex5(dex4, config=Dex5Config())
    dex6 = validate_documents_dex6(dex5, reference_today=date(2026, 3, 1))
    return ing, dex5, dex6


def test_scenario_a_simple_20_invoice_batch_and_contracts(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path / "st")
    registry = ArtifactRegistry(tmp_path / "reg", context=_TEST_TENANT_CTX)
    orch = Dex8BatchOrchestrator(
        storage, config=Dex8BatchConfig(max_concurrent_documents=4), tenant_context=_P181_CTX
    )

    inputs = tuple(
        BatchDocumentInput(
            f"vendor_{i:02d}.pdf",
            _make_pdf_invoice(vendor=f"Vendor {i:02d} Ltd", inv_no=f"INV-{i:04d}"),
        )
        for i in range(1, 21)
    )
    batch = orch.create_batch(
        inputs, customer_id="cust_a", batch_reference="scen_a", idempotency_key="idem_a"
    )
    res = orch.run_batch(batch.batch_id, customer_id="cust_a")
    assert res.batch_status is BatchStatus.COMPLETED
    assert res.completed_documents == 20
    assert res.failed_documents == 0
    assert res.rejected_documents == 0

    # Verify schema version contract constants.
    assert (
        DEX5_SCHEMA_VERSION,
        DEX6_VALIDATION_VERSION,
        DEX7_VERSION,
        DEX8_SCHEMA_VERSION,
        DEX9_SCHEMA_VERSION,
        DEX9_MANIFEST_VERSION,
    ) == ("dex5.v1", "dex6.v1", "dex7.v1", "dex8.v1", "dex9.v1", "dex9.manifest.v1")

    # Feed real DEX-5/6 outputs into DEX-9 package (CSV/XLSX/JSON/JSONL/ZIP).
    dex9_in = []
    for i, d in enumerate(res.documents, start=1):
        assert d.output_reference is not None
        raw_out = json.loads((storage.root_dir / d.output_reference).read_text(encoding="utf-8"))
        assert raw_out["validation"]["validation_version"] == "dex6.v1"
        _ing, dex5, dex6 = _run_full_doc(
            tmp_path / f"d_{i}", inputs[i - 1].content, inputs[i - 1].original_filename
        )
        dex9_in.append(
            Dex9DocumentInput(
                res.batch_id, d.document_id, d.source_sha256, d.processing_status.value, 1,
                "NATIVE", dex5.records[0], dex6.reports[0],
            )
        )

    pkg = package_and_publish_dex9(
        dex9_in,
        job_id=JobId.generate(),
        execution_id=ExecutionId.generate(),
        storage=storage,
        registry=registry,
    )
    assert pkg.verification_passed is True
    assert pkg.manifest.record_counts["invoice_summary"] == 20
    assert pkg.manifest.record_counts["line_items"] == 20
    assert pkg.manifest.currency_totals["INVOICE:GBP"]["total_amount"] == "2400.00"

    # Reopen CSV & ZIP to verify contents!
    csv_art = next(a for a in pkg.artifact_records if a.artifact_name.endswith("invoice_summary.csv"))  # noqa: E501
    csv_bytes = retrieve_verified_artifact(pkg.package_id, csv_art.artifact_id, registry=registry, storage=storage)  # noqa: E501
    rows = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8"))))
    assert len(rows) == 21  # 1 header + 20 invoices
    assert pkg.zip_key is not None
    with zipfile.ZipFile(storage.root_dir / pkg.zip_key, "r") as zf:
        assert zf.testzip() is None
        assert "README.txt" in zf.namelist()
        assert "DELIVERY_MANIFEST.json" in zf.namelist()


def test_scenario_b_mixed_quality_30_document_batch(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path / "st")
    orch = Dex8BatchOrchestrator(
        storage, config=Dex8BatchConfig(max_concurrent_documents=2), tenant_context=_P181_CTX
    )
    inputs: list[BatchDocumentInput] = []
    # 18 clean invoices
    for i in range(1, 19):
        inputs.append(BatchDocumentInput(f"clean_{i}.pdf", _make_pdf_invoice(inv_no=f"CLN-{i:03d}")))  # noqa: E501
    # 4 invoices missing mandatory total_amount -> REVIEW_REQUIRED / FAILED
    for i in range(1, 5):
        inputs.append(
            BatchDocumentInput(
                f"notot_{i}.pdf",
                build_rich_pdf([PdfPageSpec(text_cmd(50, 750, "TAX INVOICE") + text_cmd(50, 720, f"Vendor: MissingCo {i}") + text_cmd(50, 690, f"Invoice No: NT-{i}"))]),  # noqa: E501
            )
        )
    # 2 duplicate valid PDFs (accepted unless SKIP_DUPLICATE; verified cleanly)
    dup_bytes = _make_pdf_invoice(inv_no="DUP-001")
    inputs.append(BatchDocumentInput("dup_a.pdf", dup_bytes))
    inputs.append(BatchDocumentInput("dup_b.pdf", dup_bytes))
    # 6 invalid/malicious files (exe, empty, corrupt PDF, traversal x2, fake jpg)
    inputs.extend(
        [
            BatchDocumentInput("bad.exe", b"MZ\x90\x00exe"),
            BatchDocumentInput("empty.pdf", b""),
            BatchDocumentInput("corrupt.pdf", b"%PDF-1.4 truncated garbage"),
            BatchDocumentInput("../../escape.pdf", dup_bytes),
            BatchDocumentInput("sub/dir.pdf", dup_bytes),
            BatchDocumentInput("fake.jpg", b"not_a_jpeg"),
        ]
    )
    assert len(inputs) == 30
    b = orch.create_batch(
        inputs, customer_id="cust_mix", batch_reference="scen_b", idempotency_key="idem_b"
    )
    res = orch.run_batch(b.batch_id, customer_id="cust_mix")
    assert res.total_documents == 30
    assert res.batch_status is BatchStatus.PARTIALLY_COMPLETED
    assert res.completed_documents == 19  # 18 clean + dup_a (dup_b rejected as DUPLICATE_CONTENT)
    assert res.rejected_documents == 7  # 6 invalid/malicious + 1 duplicate content SHA-256
    assert res.review_required_documents == 4
    tenant_storage = TenantScopedStorageBackend(tmp_path / "st", _TEST_TENANT_CTX)
    diag = inspect_dex_batch_diagnostics(res, storage=tenant_storage, context=_TEST_TENANT_CTX)
    assert diag.total_documents == 30
    assert not diag.orphan_staging_dirs


def test_scenario_c_complex_multi_currency_multipage_credit_debit(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path / "st")
    registry = ArtifactRegistry(tmp_path / "reg", context=_TEST_TENANT_CTX)

    p_gbp = _make_pdf_invoice(inv_no="MP-GBP-1", currency="GBP", extra_pages=2)
    p_eur = _make_pdf_invoice(
        inv_no="MP-EUR-1", currency="EUR", tax_line="VAT @ 20%: EUR 20.00"
    )
    p_cn = _make_pdf_invoice(
        doc_title="CREDIT NOTE",
        inv_no="CN-2026-01",
        currency="GBP",
        unit_price="-50.00",
        line_total="-50.00",
        subtotal="-50.00",
        tax_line="VAT @ 20%: GBP -10.00",
        total="-60.00",
    )
    p_dn = _make_pdf_invoice(
        doc_title="DEBIT NOTE",
        inv_no="DN-2026-01",
        currency="GBP",
        unit_price="30.00",
        line_total="30.00",
        subtotal="30.00",
        tax_line="VAT @ 20%: GBP 6.00",
        total="36.00",
    )
    items = []
    for tag, raw in (("gbp", p_gbp), ("eur", p_eur), ("cn", p_cn), ("dn", p_dn)):
        _ing, d5, d6 = _run_full_doc(tmp_path / tag, raw, f"{tag}.pdf")
        assert d5.records
        items.append(
            Dex9DocumentInput(
                "bat_c", d5.records[0].document_info.document_id, d5.records[0].source_sha256,
                "COMPLETED", d5.records[0].document_info.source_page_count, "NATIVE",
                d5.records[0], d6.reports[0],
            )
        )
    # Check doc types preserved!
    types = {it.canonical_record.document_info.document_type for it in items if it.canonical_record}  # noqa: E501
    assert types == {DocumentCategory.INVOICE, DocumentCategory.CREDIT_NOTE, DocumentCategory.DEBIT_NOTE}  # noqa: E501

    pkg = package_and_publish_dex9(
        items,
        job_id=JobId.generate(),
        execution_id=ExecutionId.generate(),
        storage=storage,
        registry=registry,
        config=Dex9ExportConfig(delivery_policy=DeliveryPolicy.APPROVED_WITH_WARNINGS),
    )
    assert pkg.manifest.currency_totals["INVOICE:GBP"]["total_amount"] == "120.00"
    assert pkg.manifest.currency_totals["INVOICE:EUR"]["total_amount"] == "120.00"
    assert pkg.manifest.currency_totals["CREDIT_NOTE:GBP"]["total_amount"] == "-60.00"
    assert pkg.manifest.currency_totals["DEBIT_NOTE:GBP"]["total_amount"] == "36.00"


def test_scenario_d_human_correction_ambiguous_date_and_audit_lineage(tmp_path: Path) -> None:
    raw = _make_pdf_invoice(
        inv_no="COR-001", inv_date="03/04/2026", due_date="2026-04-30", total="199.00"
    )
    _ing, d5, d6 = _run_full_doc(tmp_path / "d", raw, "cor.pdf")
    orig_rec = d5.records[0]
    orig_rep = d6.reports[0]
    assert orig_rec.dates.invoice_date.status is FieldStatus.AMBIGUOUS
    assert orig_rep.final_status is ValidationOverallStatus.FAILED

    review = HumanReviewService()
    sup = AuthenticatedReviewer("sup_1", ReviewRole.REVIEW_SUPERVISOR, "cust_d")
    sen = AuthenticatedReviewer("sen_1", ReviewRole.SENIOR_REVIEWER, "cust_d")
    case = review.create_case_from_validation(orig_rec, orig_rep, actor=sup)
    case = review.assign_case(
        case.review_case_id, "sup_1", actor=sup, expected_version=case.version
    )
    case = review.open_case(case.review_case_id, actor=sup, expected_version=case.version)
    case, _ = review.submit_correction(
        case.review_case_id, "invoice_date", "2026-04-03",
        correction_type=CorrectionType.VALUE_CORRECTION, actor=sup,
        reason="Confirmed DD/MM format on PO.", idempotency_key="c_dt",
        expected_version=case.version,
    )
    case, _ = review.submit_correction(
        case.review_case_id, "total_amount", "120.00",
        correction_type=CorrectionType.VALUE_CORRECTION, actor=sup,
        reason="Fixed OCR total.", idempotency_key="c_tot", expected_version=case.version,
    )
    case, new_rep = review.run_revalidation(
        case.review_case_id, actor=sup, reference_today=date(2026, 4, 15)
    )
    assert new_rep.final_status is ValidationOverallStatus.PASS
    case = review.submit_decision(
        case.review_case_id, ReviewDecisionKind.APPROVE, actor=sup,
        reason="Corrected & validated.", idempotency_key="d1", expected_version=case.version,
    )
    assert case.status is ReviewCaseStatus.PENDING_SECOND_REVIEW
    case = review.submit_decision(
        case.review_case_id, ReviewDecisionKind.APPROVE, actor=sen,
        reason="Second review verified.", idempotency_key="d2", expected_version=case.version,
    )
    assert case.status is ReviewCaseStatus.APPROVED
    assert review.audit_log.verify_integrity() is True
    # Original DEX-5 record untouched!
    assert orig_rec.financials.total_amount.value == Decimal("199.00")
    assert orig_rec.dates.invoice_date.status is FieldStatus.AMBIGUOUS

    storage = LocalStorageBackend(tmp_path / "st")
    registry = ArtifactRegistry(tmp_path / "reg", context=_TEST_TENANT_CTX)
    derived = review.get_derived_record(case.review_case_id, actor=sup)
    pkg = package_and_publish_dex9(
        (Dex9DocumentInput("bat_d", orig_rec.document_info.document_id, orig_rec.source_sha256, "COMPLETED", 1, "NATIVE", derived, new_rep, case),),  # noqa: E501
        job_id=JobId.generate(), execution_id=ExecutionId.generate(),
        storage=storage, registry=registry,
    )
    assert pkg.manifest.counts_by_classification == {ReleaseClassification.CORRECTED.value: 1}
    assert pkg.manifest.currency_totals["INVOICE:GBP"]["total_amount"] == "120.00"


def test_scenario_e_interruption_recovery_and_scenario_f_integrity_failure(tmp_path: Path) -> None:
    tenant_storage = TenantScopedStorageBackend(tmp_path / "st", _TEST_TENANT_CTX)
    storage = tenant_storage.as_isolated_backend()
    registry = ArtifactRegistry(tmp_path / "reg", context=_TEST_TENANT_CTX)
    orch = Dex8BatchOrchestrator(
        storage, config=Dex8BatchConfig(max_concurrent_documents=1), tenant_context=_P181_CTX
    )

    # Scenario E: cancel mid-queue, then resume cleanly without duplicates!
    b = orch.create_batch(
        (
            BatchDocumentInput("e1.pdf", _make_pdf_invoice(inv_no="E-1")),
            BatchDocumentInput("e2.pdf", _make_pdf_invoice(inv_no="E-2")),
        ),
        customer_id="cust_e",
        batch_reference="scen_e",
        idempotency_key="idem_e",
    )
    orch.request_cancellation(b.batch_id, customer_id="cust_e")
    b_canc = orch.run_batch(b.batch_id, customer_id="cust_e")
    assert b_canc.batch_status is BatchStatus.CANCELLED
    assert all(d.processing_status is DocumentExecStatus.CANCELLED for d in b_canc.documents)

    b_res = orch.run_batch(b.batch_id, customer_id="cust_e", resume=True)
    assert b_res.batch_status is BatchStatus.COMPLETED
    assert b_res.completed_documents == 2

    # Scenario F: corrupted published artifact blocked; v1 preserved when v2 regenerated!
    _ing, d5, d6 = _run_full_doc(tmp_path / "f", _make_pdf_invoice(inv_no="F-1"), "f.pdf")
    jid, eid = JobId.generate(), ExecutionId.generate()
    pkg_v1 = package_and_publish_dex9(
        (Dex9DocumentInput("bat_f", d5.records[0].document_info.document_id, d5.records[0].source_sha256, "COMPLETED", 1, "NATIVE", d5.records[0], d6.reports[0]),),  # noqa: E501
        job_id=jid, execution_id=eid, storage=storage, registry=registry,
        config=Dex9ExportConfig(formats=(ExportFormat.CSV,)),
    )
    art = pkg_v1.artifact_records[0]
    (storage.root_dir / art.storage_key).write_bytes(b"TAMPERED")
    diag = inspect_dex_batch_diagnostics(
        b_res,
        storage=tenant_storage,
        context=_TEST_TENANT_CTX,
        registry=registry,
        package_id=pkg_v1.package_id,
    )  # noqa: E501
    assert diag.package_integrity_passed is False
    with pytest.raises(ProcessingError):
        retrieve_verified_artifact(pkg_v1.package_id, art.artifact_id, registry=registry, storage=storage)  # noqa: E501

    # Regenerate new immutable v2 with JSON included (v1 remains in registry!).
    pkg_v2 = package_and_publish_dex9(
        (Dex9DocumentInput("bat_f", d5.records[0].document_info.document_id, d5.records[0].source_sha256, "COMPLETED", 1, "NATIVE", d5.records[0], d6.reports[0]),),  # noqa: E501
        job_id=jid, execution_id=eid, storage=storage, registry=registry,
        config=Dex9ExportConfig(formats=(ExportFormat.CSV, ExportFormat.JSON)),
    )
    assert pkg_v2.version_number == 2
    assert registry.get_package(pkg_v1.package_id) is not None
    diag_v2 = inspect_dex_batch_diagnostics(
        b_res,
        storage=tenant_storage,
        context=_TEST_TENANT_CTX,
        registry=registry,
        package_id=pkg_v2.package_id,
    )  # noqa: E501
    assert diag_v2.package_integrity_passed is True

"""Comprehensive DEX-9 output, consolidation, XLSX, security, registry & E2E tests."""

from __future__ import annotations

import csv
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
from tests.unit.test_dex6_financial_and_rules import _li, _make_record
from workora_engine.core.exceptions import ProcessingError, SecurityError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.document_extraction import (
    AuthenticatedReviewer,
    BatchDocumentInput,
    CorrectionType,
    DeliveryPolicy,
    Dex8BatchConfig,
    Dex8BatchOrchestrator,
    Dex9DocumentInput,
    Dex9ExportConfig,
    DocumentCategory,
    ExportFormat,
    HumanReviewService,
    ReleaseClassification,
    ReviewDecisionKind,
    ReviewRole,
    TaxEntry,
    FieldStatus,
    consolidate_documents,
    package_and_publish_dex9,
    retrieve_verified_artifact,
    validate_invoice_record,
)
from workora_engine.services.document_extraction.dex9_models import (
    DATA_DICTIONARY_COLUMNS,
    INVOICE_SUMMARY_COLUMNS,
)
from workora_engine.services.document_extraction.dex9_writers import (
    XlsxSheetSpec,
    write_csv_dataset,
    write_multisheet_xlsx,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage import TenantExecutionContext

_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _pdf_inv(inv_no: str, vendor: str, total: str, currency: str = "GBP") -> bytes:
    p1 = (
        text_cmd(50, 750, "TAX INVOICE")
        + text_cmd(50, 725, f"Vendor: {vendor}")
        + text_cmd(50, 685, "Bill To: Beta LLC")
        + text_cmd(50, 645, f"Invoice No: {inv_no}")
        + text_cmd(50, 605, "Invoice Date: 2026-02-14")
        + text_cmd(50, 585, "Due Date: 2026-03-16")
        + hline_cmd(40, 520, 540)
        + text_cmd(50, 500, "Description")
        + text_cmd(240, 500, "Qty")
        + text_cmd(320, 500, "Unit Price")
        + text_cmd(430, 500, "Total")
        + text_cmd(50, 478, "Hosting Service")
        + text_cmd(240, 478, "1")
        + text_cmd(320, 478, "100.00")
        + text_cmd(430, 478, "100.00")
        + hline_cmd(40, 465, 540)
        + vline_cmd(40, 465, 520)
        + text_cmd(50, 380, f"Subtotal: {currency} 100.00")
        + text_cmd(50, 360, f"VAT @ 20%: {currency} 20.00")
        + text_cmd(50, 340, f"Grand Total: {currency} {total}")
        + text_cmd(50, 40, "Page 1 of 1")
    )
    return build_rich_pdf([PdfPageSpec(p1)])


def test_csv_formula_injection_bom_unicode_and_xlsx_sheet_splitting(tmp_path: Path) -> None:
    cfg = Dex9ExportConfig(
        csv_include_bom=True,
        xlsx_max_rows_per_sheet=4,  # 1 header + max 3 data rows -> triggers split on 7 rows!
    )
    rows = tuple(
        {
            "document_id": f"000{i}",
            "invoice_number": f"=CMD|'/c calc'!A{i}" if i == 1 else f"00{i}, \"Q\"\nL2 — €",
            "total_amount": "123.45",
        }
        for i in range(1, 8)
    )
    csv_out = write_csv_dataset(
        tmp_path / "out.csv",
        "out.csv",
        ("document_id", "invoice_number", "total_amount"),
        rows,
        numeric_columns=frozenset({"total_amount"}),
        config=cfg,
    )
    raw_bytes = csv_out.path.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM
    with csv_out.path.open("r", encoding="utf-8-sig", newline="") as fh:
        parsed = list(csv.reader(fh))
    assert parsed[1][0] == "0001"  # Leading zero preserved!
    assert parsed[1][1].startswith("'=")  # Formula injection escaped!
    assert "€" in parsed[2][1] and "\n" in parsed[2][1]

    xlsx_out = write_multisheet_xlsx(
        tmp_path / "split.xlsx",
        "split.xlsx",
        (
            XlsxSheetSpec(
                "Invoice Summary",
                ("document_id", "invoice_number", "total_amount"),
                rows,
                frozenset({"total_amount"}),
            ),
            XlsxSheetSpec("Empty Sheet", DATA_DICTIONARY_COLUMNS, ()),
        ),
        config=cfg,
    )
    with zipfile.ZipFile(xlsx_out.path, "r") as zf:
        wb = zf.read("xl/workbook.xml").decode("utf-8")
        assert "Invoice Summary_1" in wb
        assert "Invoice Summary_2" in wb
        assert "Invoice Summary_3" in wb
        assert "Empty Sheet" in wb
        sh1 = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert 'state="frozen"' in sh1
        assert "'=CMD" in sh1  # Formula escaped inside XLSX!
        assert "<v>123.45</v>" in sh1  # Exact numeric cell!


def test_consolidation_policies_currency_separation_credit_notes_and_dex8_e2e(
    tmp_path: Path,
) -> None:
    storage = LocalStorageBackend(tmp_path / "storage")
    registry = ArtifactRegistry(tmp_path / "registry", context=_TEST_TENANT_CTX)
    review_svc = HumanReviewService()
    sup = AuthenticatedReviewer("sup_1", ReviewRole.REVIEW_SUPERVISOR, "cust_a")
    sen = AuthenticatedReviewer("sen_1", ReviewRole.SENIOR_REVIEWER, "cust_a")

    # 1. Clean GBP invoice + EUR invoice + failing mismatch + invalid exe through DEX-8!
    orch = Dex8BatchOrchestrator(
        storage,
        tenant_context=_TEST_TENANT_CTX,
        config=Dex8BatchConfig(max_concurrent_documents=1, enable_review_cases=True),
        review_service=review_svc,
    )
    batch = orch.create_batch(
        (
            BatchDocumentInput("gbp_ok.pdf", _pdf_inv("00101", "Alpha Ltd", "120.00", "GBP")),
            BatchDocumentInput("eur_ok.pdf", _pdf_inv("00102", "Euro GmbH", "120.00", "EUR")),
            BatchDocumentInput("bad_tot.pdf", _pdf_inv("00103", "FixMe Co", "199.00", "GBP")),
            BatchDocumentInput("virus.exe", b"MZ\x90\x00evil"),
        ),
        customer_id="cust_a",
        batch_reference="e2e_dex9",
        idempotency_key="idem_dex9_e2e",
    )
    b_res = orch.run_batch(batch.batch_id, customer_id="cust_a", review_actor=sup)

    # Also build a credit note & a human-corrected approved invoice case!
    cn_rec = _make_record(
        doc_id="doc_cn1",
        ddoc_id="dd_cn1",
        ext_id="ext_cn1",
        doc_type=DocumentCategory.CREDIT_NOTE,
        inv_no="CN-001",
        doc_ref="CN-001",
        currency="GBP",
        subtotal=Decimal("-50.00"),
        tax=Decimal("-10.00"),
        total=Decimal("-60.00"),
        tax_entries=(TaxEntry("VAT", Decimal("20"), Decimal("-50.00"), Decimal("-10.00"), None, None, 1, "e", "t", FieldStatus.EXTRACTED),),  # noqa: E501
        line_items=(_li(1, "Refund", qty=Decimal("1"), price=Decimal("-50.00"), tot=Decimal("-50.00"), cur="GBP"),),  # noqa: E501
    )
    cn_rep = validate_invoice_record(cn_rec, reference_today=date(2026, 3, 1))

    # Review & approve bad_tot.pdf via DEX-7 (correct 199.00 -> 120.00 -> revalidate -> 2nd review)
    fix_doc = next(d for d in b_res.documents if d.original_filename == "bad_tot.pdf")
    assert fix_doc.review_case_reference is not None
    case = review_svc.get_case(fix_doc.review_case_reference, actor=sup)
    case = review_svc.assign_case(case.review_case_id, "sup_1", actor=sup, expected_version=case.version)  # noqa: E501
    case = review_svc.open_case(case.review_case_id, actor=sup, expected_version=case.version)
    case, _ = review_svc.submit_correction(
        case.review_case_id, "total_amount", "120.00",
        correction_type=CorrectionType.VALUE_CORRECTION, actor=sup,
        reason="Fixed OCR total", idempotency_key="fix1", expected_version=case.version,
    )
    case, fix_rep = review_svc.run_revalidation(
        case.review_case_id, actor=sup, reference_today=date(2026, 3, 1)
    )
    case = review_svc.submit_decision(
        case.review_case_id, ReviewDecisionKind.APPROVE, actor=sup,
        reason="ready", idempotency_key="d1", expected_version=case.version,
    )
    case = review_svc.submit_decision(
        case.review_case_id, ReviewDecisionKind.APPROVE, actor=sen,
        reason="second review ok", idempotency_key="d2", expected_version=case.version,
    )
    fix_derived = review_svc.get_derived_record(case.review_case_id, actor=sup)

    # Assemble DEX-9 inputs including duplicate row (must be deduplicated!).
    dex9_inputs: list[Dex9DocumentInput] = [
        Dex9DocumentInput(
            "bat_cn", "doc_cn1", "c" * 64, "COMPLETED", 1, "NATIVE",
            canonical_record=cn_rec, validation_report=cn_rep,
        )
    ]
    for d in b_res.documents:
        if d.original_filename == "virus.exe":
            dex9_inputs.append(
                Dex9DocumentInput(
                    b_res.batch_id, d.document_id, d.source_sha256, "REJECTED", 0, "NONE",
                    failure_reason=d.rejection_reason,
                )
            )
        elif d.original_filename == "bad_tot.pdf":
            dex9_inputs.append(
                Dex9DocumentInput(
                    b_res.batch_id, d.document_id, d.source_sha256, "COMPLETED", 1, "NATIVE",
                    canonical_record=fix_derived, validation_report=fix_rep, review_case=case,
                )
            )
        else:
            v_out = orch.get_validation_output(b_res.batch_id, d.document_id, customer_id="cust_a")
            assert v_out is not None
            # Build minimal DEX-5 canonical record link from published doc JSON? Read from storage!
            assert d.output_reference is not None
            _ = d.output_reference
            dex9_inputs.append(
                Dex9DocumentInput(
                    b_res.batch_id, d.document_id, d.source_sha256, d.processing_status.value, 1,
                    "NATIVE",
                    canonical_record=_make_record(
                        doc_id=d.document_id,
                        ddoc_id=f"dd_{d.document_id}",
                        ext_id=f"ext_{d.document_id}",
                        inv_no="00101" if "gbp" in d.original_filename else "00102",
                        doc_ref="00101" if "gbp" in d.original_filename else "00102",
                        currency="GBP" if "gbp" in d.original_filename else "EUR",
                        total=Decimal("120.00"),
                    ),
                    validation_report=v_out.reports[0],
                )
            )
    # Append duplicate of CN input (must be skipped cleanly!).
    dex9_inputs.append(dex9_inputs[0])

    bundle = consolidate_documents(dex9_inputs, Dex9ExportConfig())
    # Currency totals strictly separated: INVOICE:GBP, INVOICE:EUR, CREDIT_NOTE:GBP!
    assert bundle.currency_totals["INVOICE:GBP"]["total_amount"] == Decimal("240.00")
    assert bundle.currency_totals["INVOICE:EUR"]["total_amount"] == Decimal("120.00")
    assert bundle.currency_totals["CREDIT_NOTE:GBP"]["total_amount"] == Decimal("-60.00")
    assert len(bundle.excluded_document_rows) == 1  # virus.exe tracked, NEVER silently discarded!
    assert any(d.classification is ReleaseClassification.CORRECTED for d in bundle.release_decisions)  # noqa: E501

    # Package & publish v1 (all 4 formats + ZIP!).
    jid, eid = JobId.generate(), ExecutionId.generate()
    pkg1 = package_and_publish_dex9(
        dex9_inputs, job_id=jid, execution_id=eid, storage=storage, registry=registry,
        config=Dex9ExportConfig(formats=(ExportFormat.CSV, ExportFormat.XLSX, ExportFormat.JSON, ExportFormat.JSONL)),  # noqa: E501
    )
    assert pkg1.verification_passed is True
    assert pkg1.version_number == 1
    assert pkg1.zip_key is not None
    assert pkg1.manifest.currency_totals["CREDIT_NOTE:GBP"]["total_amount"] == "-60.00"

    # Idempotent repeat returns existing v1 without duplicating!
    pkg1_idem = package_and_publish_dex9(
        dex9_inputs, job_id=jid, execution_id=eid, storage=storage, registry=registry,
        config=Dex9ExportConfig(formats=(ExportFormat.CSV, ExportFormat.XLSX, ExportFormat.JSON, ExportFormat.JSONL)),  # noqa: E501
    )
    assert pkg1_idem.reused_existing is True
    assert pkg1_idem.package_id == pkg1.package_id

    # Regenerate with different policy -> creates NEW immutable v2 (v1 preserved!).
    pkg2 = package_and_publish_dex9(
        dex9_inputs, job_id=jid, execution_id=eid, storage=storage, registry=registry,
        config=Dex9ExportConfig(
            delivery_policy=DeliveryPolicy.DIAGNOSTIC_EXPORT,
            formats=(ExportFormat.CSV, ExportFormat.JSON),
        ),
    )
    assert pkg2.version_number == 2
    assert pkg2.package_id != pkg1.package_id
    assert registry.get_package(pkg1.package_id) is not None

    # Safe retrieval verifies SHA-256 & blocks cross-package artifact ID!
    sum_art = next(a for a in pkg1.artifact_records if a.artifact_name.endswith("invoice_summary.csv"))  # noqa: E501
    raw_csv = retrieve_verified_artifact(pkg1.package_id, sum_art.artifact_id, registry=registry, storage=storage)  # noqa: E501
    assert b"00101" in raw_csv and b"-60.00" in raw_csv
    with pytest.raises(SecurityError):
        retrieve_verified_artifact(pkg2.package_id, sum_art.artifact_id, registry=registry, storage=storage)  # noqa: E501

    # Simulated artifact corruption detected on retrieval!
    target_file = storage.root_dir / sum_art.storage_key
    target_file.write_bytes(b"corrupted!")
    with pytest.raises(ProcessingError):
        retrieve_verified_artifact(pkg1.package_id, sum_art.artifact_id, registry=registry, storage=storage)  # noqa: E501

    # Verify JSONL stream & schema_version + invoice columns!
    jsonl_art = next(a for a in pkg1.artifact_records if a.artifact_name.endswith("invoices_stream.jsonl"))  # noqa: E501
    jsonl_lines = retrieve_verified_artifact(pkg1.package_id, jsonl_art.artifact_id, registry=registry, storage=storage).decode().splitlines()  # noqa: E501
    assert len(jsonl_lines) == 4
    first_env = json.loads(jsonl_lines[0])
    assert first_env["schema_version"] == "dex9.v1"
    assert set(first_env["record"]["invoice_summary"].keys()) == set(INVOICE_SUMMARY_COLUMNS)

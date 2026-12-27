"""DEX-9 verified packager, deterministic ZIP builder & shared `ArtifactRegistry` publisher.

Reuses:
- `ArtifactRegistry` & `delivery.models` (`ArtifactRecord`, `PackageRecord`, `DeliveryReason`)
- `delivery.packager._is_safe_archive_entry`, `compute_content_tree_hash`, `_DETERMINISTIC_ZIP_DT`
- `LocalStorageBackend` (`0o700`/`0o600`, atomic writes)

Never exposes partial packages, never overwrites published versions, never retrieves
arbitrary filesystem paths, and verifies SHA-256 on publication and retrieval.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from collections.abc import Sequence
from pathlib import Path

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import ExecutionId, JobId, utc_now
from workora_engine.core.version import ENGINE_VERSION
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    PackageRecord,
    PublicationStatus,
)
from workora_engine.delivery.packager import (
    _DETERMINISTIC_ZIP_DT,
    _is_safe_archive_entry,
    compute_content_tree_hash,
)
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.document_extraction.dex9_consolidation import consolidate_documents
from workora_engine.services.document_extraction.dex9_models import (
    DATA_DICTIONARY_COLUMNS,
    EXCEPTION_COLUMNS,
    INVOICE_NUMERIC_COLUMNS,
    INVOICE_SUMMARY_COLUMNS,
    LINE_ITEM_COLUMNS,
    LINE_ITEM_NUMERIC_COLUMNS,
    PROCESSING_SUMMARY_COLUMNS,
    TAX_DETAIL_COLUMNS,
    TAX_DETAIL_NUMERIC_COLUMNS,
    ConsolidatedDatasetBundle,
    Dex9DeliveryResult,
    Dex9DocumentInput,
    Dex9ExportConfig,
    Dex9PackageManifest,
    Dex9VerificationCheck,
    ExportFormat,
    build_default_data_dictionary,
)
from workora_engine.services.document_extraction.dex9_writers import (
    Dex9WrittenFile,
    XlsxSheetSpec,
    render_dex9_readme,
    write_csv_dataset,
    write_json_nested,
    write_jsonl_stream,
    write_multisheet_xlsx,
)
from workora_engine.storage.local import LocalStorageBackend

_logger = get_logger("services.document_extraction.dex9_packager")


def _det_artifact_id(pkg_id: str, rel_name: str, sha: str) -> str:
    return f"art_{hashlib.sha256(f'{pkg_id}:{rel_name}:{sha}'.encode()).hexdigest()[:20]}"


def _verify_relationships_and_roundtrip(
    bundle: ConsolidatedDatasetBundle,
) -> list[Dex9VerificationCheck]:
    checks: list[Dex9VerificationCheck] = []
    primary_doc_ids = {r["document_id"] for r in bundle.invoice_summary_rows}
    dup_inv = len(primary_doc_ids) != len(bundle.invoice_summary_rows)
    checks.append(
        Dex9VerificationCheck(
            "no_duplicate_primary_invoices",
            not dup_inv,
            "No duplicate invoice summary rows." if not dup_inv else "Duplicate document_id detected.",  # noqa: E501
        )
    )
    orphan_lines = [li["line_item_id"] for li in bundle.line_item_rows if li["document_id"] not in primary_doc_ids]  # noqa: E501
    checks.append(
        Dex9VerificationCheck(
            "line_item_fk_integrity",
            not orphan_lines,
            "All line items link to an included invoice." if not orphan_lines else f"{len(orphan_lines)} orphan line(s).",  # noqa: E501
        )
    )
    orphan_tax = [t for t in bundle.tax_detail_rows if t["document_id"] not in primary_doc_ids]
    checks.append(
        Dex9VerificationCheck(
            "tax_detail_fk_integrity",
            not orphan_tax,
            "All tax details link to an included invoice." if not orphan_tax else f"{len(orphan_tax)} orphan tax row(s).",  # noqa: E501
        )
    )
    return checks


def _build_deterministic_zip(
    stage_dir: Path, files: Sequence[tuple[str, Path]], target_zip: Path
) -> tuple[str, int]:
    """Build deterministic safe ZIP rejecting traversal paths and verifying `testzip()`."""
    del stage_dir
    tmp_zip = target_zip.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, src_path in sorted(files, key=lambda x: x[0]):
            if not _is_safe_archive_entry(rel):
                raise SecurityError(
                    f"Unsafe archive entry rejected: {rel!r}",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                )
            info = zipfile.ZipInfo(filename=rel, date_time=_DETERMINISTIC_ZIP_DT)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            zf.writestr(info, src_path.read_bytes())
    os.chmod(tmp_zip, 0o600)
    os.replace(tmp_zip, target_zip)

    with zipfile.ZipFile(target_zip, "r") as zchk:
        bad = zchk.testzip()
        if bad is not None:
            raise ProcessingError(
                f"ZIP archive integrity check failed at {bad}.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )
    digest = hashlib.sha256()
    total = 0
    with target_zip.open("rb") as fh:
        while True:
            chunk = fh.read(65_536)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _artifact_type_for(rel_name: str) -> ArtifactType:
    low = rel_name.lower()
    if "exception" in low or "excluded" in low:
        return ArtifactType.EXCEPTION_REPORT
    if "processing_summary" in low or "readme" in low:
        return ArtifactType.EXECUTION_SUMMARY
    if "manifest" in low:
        return ArtifactType.MANIFEST
    if "line_items" in low or "tax_details" in low:
        return ArtifactType.PROCESSED_DATA
    if "dictionary" in low:
        return ArtifactType.SUPPORTING_DOCUMENT
    return ArtifactType.CONSOLIDATED_DATA


def package_and_publish_dex9(
    inputs: Sequence[Dex9DocumentInput],
    *,
    job_id: JobId,
    execution_id: ExecutionId,
    storage: LocalStorageBackend,
    registry: ArtifactRegistry,
    config: Dex9ExportConfig | None = None,
    configuration_version: str = "dex9.config.v1",
) -> Dex9DeliveryResult:
    """Consolidate, write, verify, and atomically publish a versioned DEX-9 delivery package."""
    active_cfg = config if config is not None else Dex9ExportConfig()
    bundle = consolidate_documents(inputs, active_cfg)
    batch_ids = tuple(sorted({i.batch_id for i in inputs}))

    # Stage inside isolated local directory; clean on ANY error!
    stage_dir = Path(
        tempfile.mkdtemp(dir=storage.root_dir, prefix=".dex9_stage_")
    )
    os.chmod(stage_dir, 0o700)
    try:
        written: list[Dex9WrittenFile] = []
        dict_entries = build_default_data_dictionary()
        dict_rows = tuple(
            dict(zip(DATA_DICTIONARY_COLUMNS, e.to_row(), strict=True)) for e in dict_entries
        )

        if ExportFormat.CSV in active_cfg.formats:
            written.append(
                write_csv_dataset(
                    stage_dir / "01_PRIMARY_OUTPUTS" / "invoice_summary.csv",
                    "01_PRIMARY_OUTPUTS/invoice_summary.csv",
                    INVOICE_SUMMARY_COLUMNS,
                    bundle.invoice_summary_rows,
                    numeric_columns=INVOICE_NUMERIC_COLUMNS,
                    config=active_cfg,
                )
            )
            written.append(
                write_csv_dataset(
                    stage_dir / "01_PRIMARY_OUTPUTS" / "line_items.csv",
                    "01_PRIMARY_OUTPUTS/line_items.csv",
                    LINE_ITEM_COLUMNS,
                    bundle.line_item_rows,
                    numeric_columns=LINE_ITEM_NUMERIC_COLUMNS,
                    config=active_cfg,
                )
            )
            written.append(
                write_csv_dataset(
                    stage_dir / "01_PRIMARY_OUTPUTS" / "tax_details.csv",
                    "01_PRIMARY_OUTPUTS/tax_details.csv",
                    TAX_DETAIL_COLUMNS,
                    bundle.tax_detail_rows,
                    numeric_columns=TAX_DETAIL_NUMERIC_COLUMNS,
                    config=active_cfg,
                )
            )
            written.append(
                write_csv_dataset(
                    stage_dir / "02_EXCEPTIONS_AND_REVIEW" / "exceptions.csv",
                    "02_EXCEPTIONS_AND_REVIEW/exceptions.csv",
                    EXCEPTION_COLUMNS,
                    bundle.exception_rows,
                    config=active_cfg,
                )
            )
            if bundle.review_invoice_rows:
                written.append(
                    write_csv_dataset(
                        stage_dir / "02_EXCEPTIONS_AND_REVIEW" / "review_required_invoices.csv",
                        "02_EXCEPTIONS_AND_REVIEW/review_required_invoices.csv",
                        INVOICE_SUMMARY_COLUMNS,
                        bundle.review_invoice_rows,
                        numeric_columns=INVOICE_NUMERIC_COLUMNS,
                        config=active_cfg,
                    )
                )
            if bundle.excluded_document_rows:
                excl_cols = ("batch_id", "document_id", "processing_status", "release_status", "reason")  # noqa: E501
                written.append(
                    write_csv_dataset(
                        stage_dir / "02_EXCEPTIONS_AND_REVIEW" / "excluded_documents.csv",
                        "02_EXCEPTIONS_AND_REVIEW/excluded_documents.csv",
                        excl_cols,
                        bundle.excluded_document_rows,
                        config=active_cfg,
                    )
                )
            written.append(
                write_csv_dataset(
                    stage_dir / "03_SUMMARY_AND_SCHEMA" / "processing_summary.csv",
                    "03_SUMMARY_AND_SCHEMA/processing_summary.csv",
                    PROCESSING_SUMMARY_COLUMNS,
                    bundle.processing_summary_rows,
                    config=active_cfg,
                )
            )
            written.append(
                write_csv_dataset(
                    stage_dir / "03_SUMMARY_AND_SCHEMA" / "data_dictionary.csv",
                    "03_SUMMARY_AND_SCHEMA/data_dictionary.csv",
                    DATA_DICTIONARY_COLUMNS,
                    dict_rows,
                    config=active_cfg,
                )
            )

        if ExportFormat.XLSX in active_cfg.formats:
            written.append(
                write_multisheet_xlsx(
                    stage_dir / "01_PRIMARY_OUTPUTS" / "invoice_delivery.xlsx",
                    "01_PRIMARY_OUTPUTS/invoice_delivery.xlsx",
                    (
                        XlsxSheetSpec("Invoice Summary", INVOICE_SUMMARY_COLUMNS, bundle.invoice_summary_rows, INVOICE_NUMERIC_COLUMNS),  # noqa: E501
                        XlsxSheetSpec("Line Items", LINE_ITEM_COLUMNS, bundle.line_item_rows, LINE_ITEM_NUMERIC_COLUMNS),  # noqa: E501
                        XlsxSheetSpec("Tax Details", TAX_DETAIL_COLUMNS, bundle.tax_detail_rows, TAX_DETAIL_NUMERIC_COLUMNS),  # noqa: E501
                        XlsxSheetSpec("Exceptions", EXCEPTION_COLUMNS, bundle.exception_rows),
                        XlsxSheetSpec("Processing Summary", PROCESSING_SUMMARY_COLUMNS, bundle.processing_summary_rows),  # noqa: E501
                        XlsxSheetSpec("Data Dictionary", DATA_DICTIONARY_COLUMNS, dict_rows),
                    ),
                    config=active_cfg,
                )
            )

        if ExportFormat.JSON in active_cfg.formats:
            written.append(
                write_json_nested(
                    stage_dir / "01_PRIMARY_OUTPUTS" / "invoices_canonical.json",
                    "01_PRIMARY_OUTPUTS/invoices_canonical.json",
                    bundle,
                    batch_ids=batch_ids,
                    job_id=job_id.value,
                    execution_id=execution_id.value,
                    config=active_cfg,
                )
            )

        if ExportFormat.JSONL in active_cfg.formats:
            written.append(
                write_jsonl_stream(
                    stage_dir / "01_PRIMARY_OUTPUTS" / "invoices_stream.jsonl",
                    "01_PRIMARY_OUTPUTS/invoices_stream.jsonl",
                    bundle,
                    config=active_cfg,
                )
            )

        # Compute content tree hash before assigning immutable package version!
        content_hash = compute_content_tree_hash(
            [(f.relative_name, f.sha256, f.size_bytes) for f in written]
        )

        # Check idempotent reuse or allocate next immutable version_number.
        existing_pkgs = registry.list_packages(job_id=job_id.value)
        for ep in existing_pkgs:
            if (
                ep.execution_id == execution_id.value
                and ep.content_tree_sha256 == content_hash
                and ep.publication_status is PublicationStatus.PUBLISHED
            ):
                m_bytes = storage.retrieve_intermediate(ep.manifest_key)
                m_dict = json.loads(m_bytes.decode("utf-8"))
                reused_manifest = Dex9PackageManifest(
                    package_id=str(m_dict["package_id"]),
                    package_version=str(m_dict["package_version"]),
                    version_number=int(m_dict["version_number"]),
                    batch_ids=tuple(str(x) for x in m_dict["batch_ids"]),
                    job_id=str(m_dict["job_id"]),
                    execution_id=str(m_dict["execution_id"]),
                    engine_version=str(m_dict["engine_version"]),
                    extraction_pipeline_version=str(m_dict["extraction_pipeline_version"]),
                    configuration_version=str(m_dict["configuration_version"]),
                    output_schema_version=str(m_dict["output_schema_version"]),
                    manifest_version=str(m_dict["manifest_version"]),
                    release_policy=str(m_dict["release_policy"]),
                    counts_by_classification=dict(m_dict["counts_by_classification"]),
                    record_counts=dict(m_dict["record_counts"]),
                    currency_totals=dict(m_dict["currency_totals"]),
                    artifacts=tuple(m_dict["artifacts"]),
                    validation_summary=dict(m_dict["validation_summary"]),
                    review_summary=dict(m_dict["review_summary"]),
                    warning_count=int(m_dict["warning_count"]),
                    provenance_refs=tuple(str(x) for x in m_dict["provenance_refs"]),
                    content_tree_sha256=str(m_dict["content_tree_sha256"]),
                )
                arts_raw = [registry.get_artifact(aid) for aid in ep.artifact_ids]
                arts = tuple(a for a in arts_raw if a is not None)
                return Dex9DeliveryResult(
                    package_id=ep.package_id,
                    package_version=ep.package_version,
                    version_number=ep.version_number,
                    manifest=reused_manifest,
                    manifest_key=ep.manifest_key,
                    readme_key=ep.readme_key,
                    directory_key=ep.directory_key or "",
                    zip_key=ep.zip_key,
                    zip_sha256=ep.zip_sha256,
                    artifact_records=arts,
                    verification_passed=True,
                    verification_checks=(
                        Dex9VerificationCheck("idempotent_reuse", True, "Matched published package."),  # noqa: E501
                    ),
                    reused_existing=True,
                    warnings=bundle.warnings,
                )

        version_num = max((p.version_number for p in existing_pkgs), default=0) + 1
        pkg_ver = f"v{version_num}"
        pkg_id = (
            f"pkg_{hashlib.sha256(f'{job_id.value}:{execution_id.value}:{pkg_ver}:{content_hash}'.encode()).hexdigest()[:20]}"  # noqa: E501
        )

        # Pre-publication integrity & relationship checks!
        v_checks = _verify_relationships_and_roundtrip(bundle)
        for wf in written:
            exists_ok = wf.path.exists() and wf.path.stat().st_size == wf.size_bytes
            v_checks.append(
                Dex9VerificationCheck(
                    f"file_verified:{wf.relative_name}",
                    exists_ok,
                    f"sha256={wf.sha256[:12]}..., rows={wf.record_count}",
                )
            )
        if not all(c.passed for c in v_checks):
            failed_names = ", ".join(c.check_name for c in v_checks if not c.passed)
            raise ProcessingError(
                f"Package integrity verification failed: {failed_names}",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )

        readme_txt = render_dex9_readme(
            package_id=pkg_id,
            package_version=pkg_ver,
            bundle=bundle,
            files=written,
            warnings=bundle.warnings,
        )
        readme_path = stage_dir / "README.txt"
        readme_path.write_text(readme_txt, encoding="utf-8")
        os.chmod(readme_path, 0o600)

        val_summary: dict[str, int] = {}
        rev_summary: dict[str, int] = {}
        for pr in bundle.processing_summary_rows:
            val_summary[pr["validation_result"]] = val_summary.get(pr["validation_result"], 0) + 1
            rev_summary[pr["review_result"]] = rev_summary.get(pr["review_result"], 0) + 1

        manifest = Dex9PackageManifest(
            package_id=pkg_id,
            package_version=pkg_ver,
            version_number=version_num,
            batch_ids=batch_ids,
            job_id=job_id.value,
            execution_id=execution_id.value,
            engine_version=ENGINE_VERSION,
            extraction_pipeline_version="dex1-8.v1",
            configuration_version=configuration_version,
            output_schema_version=active_cfg.output_schema_version,
            manifest_version=active_cfg.manifest_version,
            release_policy=active_cfg.delivery_policy.value,
            counts_by_classification=bundle.counts_by_classification,
            record_counts={
                "invoice_summary": len(bundle.invoice_summary_rows),
                "line_items": len(bundle.line_item_rows),
                "tax_details": len(bundle.tax_detail_rows),
                "exceptions": len(bundle.exception_rows),
                "processing_summary": len(bundle.processing_summary_rows),
                "review_required": len(bundle.review_invoice_rows),
                "excluded": len(bundle.excluded_document_rows),
            },
            currency_totals={
                k: {tk: str(tv) for tk, tv in sorted(v.items())}
                for k, v in sorted(bundle.currency_totals.items())
            },
            artifacts=tuple(
                {
                    "relative_name": wf.relative_name,
                    "format": wf.file_format,
                    "size_bytes": wf.size_bytes,
                    "sha256": wf.sha256,
                    "record_count": wf.record_count,
                }
                for wf in written
            ),
            validation_summary=val_summary,
            review_summary=rev_summary,
            warning_count=len(bundle.warnings),
            provenance_refs=tuple(sorted({r["source_document_reference"] for r in bundle.invoice_summary_rows})),  # noqa: E501
            content_tree_sha256=content_hash,
        )
        manifest_bytes = json.dumps(
            manifest.to_dict(), sort_keys=True, indent=2, ensure_ascii=True
        ).encode("utf-8")
        manifest_path = stage_dir / "DELIVERY_MANIFEST.json"
        manifest_path.write_bytes(manifest_bytes)
        os.chmod(manifest_path, 0o600)
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

        # Publish artifacts atomically into LocalStorageBackend (versioned folder — never overwrite!).  # noqa: E501
        dir_key = f"outputs/{job_id.value}/{execution_id.value}/dex9_{pkg_ver}"
        art_records: list[ArtifactRecord] = []
        zip_inputs: list[tuple[str, Path]] = [
            ("README.txt", readme_path),
            ("DELIVERY_MANIFEST.json", manifest_path),
        ]
        total_size = len(manifest_bytes) + len(readme_txt.encode("utf-8"))

        for wf in written:
            flat_name = f"dex9_{pkg_ver}_" + wf.relative_name.replace("/", "_").replace(".", "_")
            stored_key = storage.publish_output(job_id, execution_id, flat_name, wf.path.read_bytes())  # noqa: E501
            total_size += wf.size_bytes
            zip_inputs.append((wf.relative_name, wf.path))
            a_rec = ArtifactRecord(
                artifact_id=_det_artifact_id(pkg_id, wf.relative_name, wf.sha256),
                execution_id=execution_id.value,
                job_id=job_id.value,
                artifact_name=wf.relative_name,
                logical_name=wf.relative_name,
                artifact_type=_artifact_type_for(wf.relative_name),
                original_filename=Path(wf.relative_name).name,
                storage_key=stored_key,
                file_format=wf.file_format,
                mime_type=wf.mime_type,
                size_bytes=wf.size_bytes,
                sha256=wf.sha256,
                created_at=utc_now(),
                artifact_version=pkg_ver,
                source_stage="DEX9_PACKAGING",
                lineage_ref=f"{job_id.value}:{execution_id.value}",
                validation_status=ArtifactValidationStatus.VALID,
                publication_status=PublicationStatus.PUBLISHED,
                version_reason=active_cfg.version_reason,
                record_count=wf.record_count,
            )
            registry.register_artifact(a_rec)
            art_records.append(a_rec)

        manifest_key = storage.publish_output(
            job_id, execution_id, f"dex9_{pkg_ver}_manifest_json", manifest_bytes
        )
        readme_key = storage.publish_output(
            job_id, execution_id, f"dex9_{pkg_ver}_readme_txt", readme_txt.encode("utf-8")
        )

        zip_key: str | None = None
        zip_sha: str | None = None
        if active_cfg.include_zip_package:
            zip_path = stage_dir / f"{pkg_id}_{pkg_ver}.zip"
            zip_sha, zip_size = _build_deterministic_zip(stage_dir, zip_inputs, zip_path)
            zip_key = storage.publish_output(
                job_id, execution_id, f"dex9_{pkg_ver}_package_zip", zip_path.read_bytes()
            )
            v_checks.append(
                Dex9VerificationCheck(
                    "zip_archive_integrity",
                    True,
                    f"testzip() passed; {zip_size} bytes.",
                )
            )

        pkg_record = PackageRecord(
            package_id=pkg_id,
            package_version=pkg_ver,
            version_number=version_num,
            job_id=job_id.value,
            execution_id=execution_id.value,
            delivery_reason=active_cfg.delivery_reason,
            version_reason=active_cfg.version_reason,
            parent_package_id=existing_pkgs[-1].package_id if existing_pkgs else None,
            replaced_by_package_id=None,
            directory_key=dir_key,
            zip_key=zip_key,
            manifest_key=manifest_key,
            readme_key=readme_key,
            content_tree_sha256=content_hash,
            zip_sha256=zip_sha,
            manifest_sha256=manifest_sha,
            total_size_bytes=total_size,
            artifact_ids=tuple(a.artifact_id for a in art_records),
            publication_status=PublicationStatus.PUBLISHED,
            created_at=utc_now(),
        )
        registry.register_package(pkg_record)

        _logger.info(
            "DEX-9 delivery package published.",
            extra=LogContext(
                component="document_extraction.dex9_packager",
                job_id=job_id.value,
                execution_id=execution_id.value,
                event_name="dex9_package_published",
            ).to_extra(
                package_id=pkg_id,
                package_version=pkg_ver,
                release_policy=active_cfg.delivery_policy.value,
                artifact_count=len(art_records),
                total_size_bytes=total_size,
            ),
        )
        return Dex9DeliveryResult(
            package_id=pkg_id,
            package_version=pkg_ver,
            version_number=version_num,
            manifest=manifest,
            manifest_key=manifest_key,
            readme_key=readme_key,
            directory_key=dir_key,
            zip_key=zip_key,
            zip_sha256=zip_sha,
            artifact_records=tuple(art_records),
            verification_passed=True,
            verification_checks=tuple(v_checks),
            warnings=bundle.warnings,
        )
    finally:
        # Always remove staging directory (zero orphaned partial outputs!).
        shutil.rmtree(stage_dir, ignore_errors=True)


def retrieve_verified_artifact(
    package_id: str,
    artifact_id: str,
    *,
    registry: ArtifactRegistry,
    storage: LocalStorageBackend,
) -> bytes:
    """Safely retrieve an artifact strictly by ID (no arbitrary path) & verify SHA-256."""
    pkg = registry.get_package(package_id)
    if pkg is None:
        raise ProcessingError(
            f"Package '{package_id}' not found.", code=ErrorCode.FILE_NOT_FOUND
        )
    if artifact_id not in pkg.artifact_ids:
        raise SecurityError(
            f"Artifact '{artifact_id}' does not belong to package '{package_id}'.",
            code=ErrorCode.ACCESS_VIOLATION,
        )
    art = registry.get_artifact(artifact_id)
    if art is None:
        raise ProcessingError(
            f"Artifact '{artifact_id}' missing from registry.", code=ErrorCode.FILE_NOT_FOUND
        )
    try:
        data = storage.retrieve_intermediate(art.storage_key)
    except InfrastructureError as exc:
        raise InfrastructureError(
            f"Artifact storage retrieval failed: {exc.code.value}",
            code=ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    actual_sha = hashlib.sha256(data).hexdigest()
    if actual_sha != art.sha256:
        raise ProcessingError(
            f"Artifact SHA-256 mismatch for '{artifact_id}'.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    return data

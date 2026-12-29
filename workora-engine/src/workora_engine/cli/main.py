"""Minimal CLI entry point for foundation verification."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from workora_engine.core.config import load_app_config, load_engine_config
from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError, WorkoraError
from workora_engine.core.logging import configure_logging
from workora_engine.core.models import canonical_sha256
from workora_engine.core.status import ALLOWED_JOB_TRANSITIONS, TERMINAL_JOB_STATUSES
from workora_engine.core.version import ENGINE_NAME, ENGINE_VERSION, SCHEMA_VERSION
from workora_engine.delivery import (
    ArtifactRegistry,
    DeliveryReason,
    DeliveryService,
    load_delivery_config,
    verify_delivery_package,
)
from workora_engine.exceptions.reports import publish_quality_reports
from workora_engine.operations import (
    cleanup_orphaned_temp_resources,
    create_metadata_backup,
    restore_metadata_backup,
    run_health_diagnostics,
    scan_incomplete_executions,
)
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.ingestion.service import ingest_files
from workora_engine.processing import (
    DataProcessingPipelineInputs,
    load_pipeline_config,
    run_data_processing_pipeline,
)
from workora_engine.schema import (
    discover_schemas_from_ingestion,
    load_mapping_policy,
    load_profiling_config,
    map_schema_columns,
)
from workora_engine.services.data_processing import (
    ConsolidationSource,
    consolidate_datasets,
    deduplicate_records,
    load_consolidation_config,
    load_deduplication_config,
    load_reconciliation_config,
    load_source_records_from_csv,
    publish_deduplication_outputs,
    publish_reconciliation_outputs,
    reconcile_datasets,
)
from workora_engine.storage import (
    LocalMetadataStore,
    TenantExecutionContext,
    TenantScopedStorageBackend,
    require_verified_tenant_context,
)
from workora_engine.validation import assess_data_quality, load_quality_config


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="workora-engine",
        description="Workora modular business-processing engine CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("version", help="Print engine and schema versions as JSON.")

    validate_cmd = subparsers.add_parser(
        "validate-config",
        help="Validate engine and optional limits JSON configuration files.",
    )
    validate_cmd.add_argument(
        "--engine",
        type=Path,
        required=True,
        help="Path to engine JSON configuration file.",
    )
    validate_cmd.add_argument(
        "--limits",
        type=Path,
        default=None,
        help="Optional path to limits JSON configuration file.",
    )

    subparsers.add_parser(
        "statuses",
        help="Print job lifecycle states and allowed transitions as JSON.",
    )

    ingest_cmd = subparsers.add_parser(
        "ingest",
        help="Ingest and validate one or more CSV/XLSX/XLSM files safely.",
    )
    ingest_cmd.add_argument(
        "--engine",
        type=Path,
        required=True,
        help="Path to engine JSON configuration file.",
    )
    ingest_cmd.add_argument(
        "--limits",
        type=Path,
        required=True,
        help="Path to limits JSON configuration file.",
    )
    ingest_cmd.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="Optional persistent workspace directory to retain accepted staged inputs.",
    )
    ingest_cmd.add_argument(
        "files",
        nargs="+",
        type=Path,
        help="Input file paths to inspect and validate.",
    )

    consolidate_cmd = subparsers.add_parser(
        "consolidate",
        help="Ingest, profile, map, standardise, and consolidate datasets into verified outputs.",
    )
    consolidate_cmd.add_argument("--engine", type=Path, required=True)
    consolidate_cmd.add_argument("--limits", type=Path, required=True)
    consolidate_cmd.add_argument("--mapping", type=Path, required=True)
    consolidate_cmd.add_argument("--consolidation", type=Path, required=True)
    consolidate_cmd.add_argument("--profiling", type=Path, default=None)
    consolidate_cmd.add_argument("--workspace", type=Path, required=True)
    consolidate_cmd.add_argument("files", nargs="+", type=Path)

    dedup_cmd = subparsers.add_parser(
        "deduplicate",
        help="Run deterministic duplicate detection and publish auditable E6 reports.",
    )
    dedup_cmd.add_argument("--config", type=Path, required=True)
    dedup_cmd.add_argument("--workspace", type=Path, required=True)
    dedup_cmd.add_argument("input_csv", type=Path)

    recon_cmd = subparsers.add_parser(
        "reconcile",
        help="Reconcile two CSV datasets using Decimal-safe E6 rules.",
    )
    recon_cmd.add_argument("--config", type=Path, required=True)
    recon_cmd.add_argument("--workspace", type=Path, required=True)
    recon_cmd.add_argument("source_a", type=Path)
    recon_cmd.add_argument("source_b", type=Path)

    quality_cmd = subparsers.add_parser(
        "assess-quality",
        help="Assess CSV dataset quality and publish all E7 reports.",
    )
    quality_cmd.add_argument("--config", type=Path, required=True)
    quality_cmd.add_argument("--workspace", type=Path, required=True)
    quality_cmd.add_argument("--dataset-id", type=str, default=None)
    quality_cmd.add_argument("input_csv", type=Path)

    pipe_cmd = subparsers.add_parser(
        "run-pipeline",
        help="Execute the orchestrated 8-stage E1-E7 data processing pipeline.",
    )
    pipe_cmd.add_argument("--engine", type=Path, required=True)
    pipe_cmd.add_argument("--limits", type=Path, required=True)
    pipe_cmd.add_argument("--pipeline", type=Path, required=True)
    pipe_cmd.add_argument("--mapping", type=Path, required=True)
    pipe_cmd.add_argument("--consolidation", type=Path, required=True)
    pipe_cmd.add_argument("--quality", type=Path, required=True)
    pipe_cmd.add_argument("--profiling", type=Path, default=None)
    pipe_cmd.add_argument("--deduplication", type=Path, default=None)
    pipe_cmd.add_argument("--reconciliation", type=Path, default=None)
    pipe_cmd.add_argument("--source-b", type=Path, default=None)
    pipe_cmd.add_argument("--dataset-id", type=str, default="consolidated")
    pipe_cmd.add_argument("--workspace", type=Path, required=True)
    pipe_cmd.add_argument("files", nargs="+", type=Path)

    pkg_cmd = subparsers.add_parser(
        "package-delivery",
        help="Package verified outputs from an E8 pipeline manifest into a delivery bundle.",
    )
    pkg_cmd.add_argument("--workspace", type=Path, required=True)
    pkg_cmd.add_argument("--config", type=Path, required=True)
    pkg_cmd.add_argument("--manifest-key", type=str, required=True)
    pkg_cmd.add_argument("--reason", type=str, default="ORIGINAL_EXECUTION")

    ver_cmd = subparsers.add_parser(
        "verify-package",
        help="Independently verify integrity and safety of a delivery directory or ZIP package.",
    )
    ver_cmd.add_argument("package_path", type=Path)

    diag_cmd = subparsers.add_parser(
        "diagnose",
        help="Run read-only local engine health diagnostics.",
    )
    diag_cmd.add_argument("--workspace", type=Path, required=True)
    diag_cmd.add_argument("--engine", type=Path, default=None)
    diag_cmd.add_argument("--limits", type=Path, default=None)

    rec_cmd = subparsers.add_parser(
        "recover-scan",
        help="Scan workspace read-only for interrupted executions and orphaned temp dirs.",
    )
    rec_cmd.add_argument("--workspace", type=Path, required=True)
    rec_cmd.add_argument("--stale-hours", type=int, default=24)

    cln_cmd = subparsers.add_parser(
        "cleanup-orphans",
        help="Safely clean up orphaned/expired temporary directories (dry-run by default).",
    )
    cln_cmd.add_argument("--workspace", type=Path, required=True)
    cln_cmd.add_argument("--retention-hours", type=int, default=24)
    cln_cmd.add_argument("--apply", action="store_true")

    bkp_cmd = subparsers.add_parser(
        "backup-metadata",
        help="Create and verify a versioned metadata-only backup ZIP.",
    )
    bkp_cmd.add_argument("--workspace", type=Path, required=True)
    bkp_cmd.add_argument("--backup-dir", type=Path, required=True)
    bkp_cmd.add_argument("--label", type=str, default="")

    rst_cmd = subparsers.add_parser(
        "restore-metadata",
        help="Verify and restore a metadata backup into a workspace safely.",
    )
    rst_cmd.add_argument("--backup", type=Path, required=True)
    rst_cmd.add_argument("--workspace", type=Path, required=True)
    rst_cmd.add_argument("--allow-overwrite-newer", action="store_true")
    return parser


def _require_cli_tenant_storage(
    workspace: Path,
    tenant_context: TenantExecutionContext | None,
) -> tuple[TenantScopedStorageBackend, TenantExecutionContext]:
    """Require a verified tenant execution context for every CLI storage/artifact command."""
    if tenant_context is None:
        raise SecurityError(
            "Verified tenant execution context is required for this CLI command.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied: missing verified tenant context.",
        )
    ctx = require_verified_tenant_context(tenant_context)
    return TenantScopedStorageBackend(workspace, ctx), ctx


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    tenant_context: TenantExecutionContext | None = None,
) -> int:
    """Execute the CLI and return a POSIX exit code."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    logger = configure_logging(level="INFO", component="workora-cli", stream=err)

    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 2

    try:
        if args.command == "version":
            payload = {
                "engine": ENGINE_NAME,
                "engine_version": ENGINE_VERSION,
                "schema_version": SCHEMA_VERSION,
            }
            out.write(json.dumps(payload, indent=2) + "\n")
            return 0

        if args.command == "validate-config":
            if args.limits is not None:
                app_config = load_app_config(args.engine, args.limits)
                canonical = app_config.to_canonical_dict()
                fingerprint = canonical_sha256(canonical)
                result = {
                    "valid": True,
                    "config_version": app_config.engine.config_version,
                    "environment": app_config.engine.environment,
                    "limits_validated": True,
                    "config_fingerprint": fingerprint,
                }
            else:
                engine_config = load_engine_config(args.engine)
                fingerprint = canonical_sha256(engine_config.to_canonical_dict())
                result = {
                    "valid": True,
                    "config_version": engine_config.config_version,
                    "environment": engine_config.environment,
                    "limits_validated": False,
                    "config_fingerprint": fingerprint,
                }
            out.write(json.dumps(result, indent=2) + "\n")
            return 0

        if args.command == "statuses":
            statuses_payload = {
                "terminal_statuses": sorted(s.value for s in TERMINAL_JOB_STATUSES),
                "transitions": {
                    status.value: sorted(target.value for target in targets)
                    for status, targets in ALLOWED_JOB_TRANSITIONS.items()
                },
            }
            out.write(json.dumps(statuses_payload, indent=2) + "\n")
            return 0

        if args.command == "ingest":
            app_config = load_app_config(args.engine, args.limits)
            if args.workspace is not None:
                tenant_store, ctx = _require_cli_tenant_storage(args.workspace, tenant_context)
                ingestion_result = ingest_files(
                    args.files,
                    limits=app_config.limits,
                    storage=tenant_store.as_isolated_backend(),
                    tenant_context=ctx,
                )
            else:
                ctx = require_verified_tenant_context(tenant_context)
                ingestion_result = ingest_files(
                    args.files,
                    limits=app_config.limits,
                    tenant_context=ctx,
                )
            summary = ingestion_result.to_summary_dict(include_diagnostics=False)
            out.write(json.dumps(summary, indent=2) + "\n")
            return 0 if ingestion_result.all_files_accepted else 1

        if args.command == "consolidate":
            app_config = load_app_config(args.engine, args.limits)
            mapping_policy = load_mapping_policy(args.mapping)
            consol_cfg = load_consolidation_config(args.consolidation)
            prof_cfg = (
                load_profiling_config(args.profiling) if args.profiling is not None else None
            )
            tenant_store, _ctx = _require_cli_tenant_storage(args.workspace, tenant_context)
            storage = tenant_store.as_isolated_backend()
            ing_res = ingest_files(args.files, limits=app_config.limits, storage=storage)
            if not ing_res.all_files_accepted:
                out.write(
                    json.dumps(
                        {
                            "completed": False,
                            "stage": "ingestion",
                            "ingestion": ing_res.to_summary_dict(include_diagnostics=False),
                        },
                        indent=2,
                    )
                    + "\n"
                )
                return 1

            schemas = discover_schemas_from_ingestion(
                ing_res,
                storage=storage,
                limits=app_config.limits,
                profiling_config=prof_cfg,
            )
            meta_by_id = {m.file_id.value: m for m in ing_res.accepted_files}
            sources = [
                ConsolidationSource(
                    file_metadata=meta_by_id[s.source_file_id.value],
                    schema=s,
                    mapping_report=map_schema_columns(s, mapping_policy),
                    worksheet_name=s.worksheet_name,
                )
                for s in schemas
                if s.source_file_id is not None and s.source_file_id.value in meta_by_id
            ]
            consol_res = consolidate_datasets(
                sources,
                consol_cfg,
                limits=app_config.limits,
                storage=storage,
            )
            out.write(json.dumps(consol_res.to_summary_dict(), indent=2) + "\n")
            return 0

        if args.command == "deduplicate":
            dedup_cfg = load_deduplication_config(args.config)
            tenant_store, _ctx = _require_cli_tenant_storage(args.workspace, tenant_context)
            storage = tenant_store.as_isolated_backend()
            file_sha, _ = compute_sha256_file(args.input_csv)
            records = load_source_records_from_csv(
                args.input_csv,
                source_dataset_id=args.input_csv.stem,
                source_file_id=file_sha[:16],
            )
            d_res = deduplicate_records(records, dedup_cfg)
            published = publish_deduplication_outputs(
                d_res,
                dedup_cfg,
                storage=storage,
                source_file_hashes=(file_sha,),
            )
            out.write(json.dumps(published.to_summary_dict(), indent=2) + "\n")
            return 0

        if args.command == "reconcile":
            recon_cfg = load_reconciliation_config(args.config)
            tenant_store, _ctx = _require_cli_tenant_storage(args.workspace, tenant_context)
            storage = tenant_store.as_isolated_backend()
            sha_a, _ = compute_sha256_file(args.source_a)
            sha_b, _ = compute_sha256_file(args.source_b)
            recs_a = load_source_records_from_csv(
                args.source_a,
                source_dataset_id=recon_cfg.source_a_id,
                source_file_id=sha_a[:16],
                record_id_prefix="srcA",
            )
            recs_b = load_source_records_from_csv(
                args.source_b,
                source_dataset_id=recon_cfg.source_b_id,
                source_file_id=sha_b[:16],
                record_id_prefix="srcB",
            )
            r_res = reconcile_datasets(recs_a, recs_b, recon_cfg)
            published_r = publish_reconciliation_outputs(
                r_res,
                recon_cfg,
                storage=storage,
                source_file_hashes=tuple(sorted({sha_a, sha_b})),
            )
            out.write(json.dumps(published_r.to_summary_dict(), indent=2) + "\n")
            return 0

        if args.command == "assess-quality":
            q_cfg = load_quality_config(args.config)
            tenant_store, _ctx = _require_cli_tenant_storage(args.workspace, tenant_context)
            storage = tenant_store.as_isolated_backend()
            file_sha, _ = compute_sha256_file(args.input_csv)
            ds_id = args.dataset_id if args.dataset_id is not None else args.input_csv.stem
            records = load_source_records_from_csv(
                args.input_csv,
                source_dataset_id=ds_id,
                source_file_id=file_sha[:16],
            )
            q_res = assess_data_quality(records, q_cfg, dataset_id=ds_id)
            published_q = publish_quality_reports(
                q_res,
                q_cfg,
                storage=storage,
                source_file_hashes=(file_sha,),
            )
            out.write(json.dumps(published_q.to_summary_dict(), indent=2) + "\n")
            return 1 if published_q.scorecard.has_critical_errors else 0

        if args.command == "run-pipeline":
            app_config = load_app_config(args.engine, args.limits)
            pipe_cfg = load_pipeline_config(args.pipeline)
            p_inputs = DataProcessingPipelineInputs(
                limits=app_config.limits,
                mapping_policy=load_mapping_policy(args.mapping),
                consolidation_config=load_consolidation_config(args.consolidation),
                quality_config=load_quality_config(args.quality),
                profiling_config=(
                    load_profiling_config(args.profiling) if args.profiling is not None else None
                ),
                deduplication_config=(
                    load_deduplication_config(args.deduplication)
                    if args.deduplication is not None
                    else None
                ),
                reconciliation_config=(
                    load_reconciliation_config(args.reconciliation)
                    if args.reconciliation is not None
                    else None
                ),
                reconciliation_source_b_csv=args.source_b,
                dataset_id=args.dataset_id,
            )
            tenant_store, ctx = _require_cli_tenant_storage(args.workspace, tenant_context)
            storage = tenant_store.as_isolated_backend()
            metadata = LocalMetadataStore(tenant_store.tenant_root_dir / "metadata", context=ctx)
            pipe_res = run_data_processing_pipeline(
                args.files,
                p_inputs,
                pipe_cfg,
                storage=storage,
                metadata_store=metadata,
            )
            out.write(json.dumps(pipe_res.to_summary_dict(), indent=2) + "\n")
            return 0 if pipe_res.job_record.status.value in {
                "COMPLETED",
                "COMPLETED_WITH_WARNINGS",
            } else 1

        if args.command == "package-delivery":
            d_cfg = load_delivery_config(args.config)
            try:
                reason = DeliveryReason(args.reason.upper())
            except ValueError as exc:
                raise ProcessingError(
                    f"Invalid delivery reason: {args.reason!r}",
                    code=ErrorCode.CONFIGURATION_ERROR,
                ) from exc
            tenant_store, ctx = _require_cli_tenant_storage(args.workspace, tenant_context)
            storage = tenant_store.as_isolated_backend()
            registry = ArtifactRegistry(tenant_store.tenant_root_dir / "registry", context=ctx)
            svc = DeliveryService(storage, registry, d_cfg)
            pkg_res = svc.build_and_publish_from_manifest(
                args.manifest_key,
                delivery_reason=reason,
            )
            out.write(json.dumps(pkg_res.to_summary_dict(), indent=2) + "\n")
            return 0 if pkg_res.verification.valid else 1

        if args.command == "verify-package":
            v_res = verify_delivery_package(args.package_path)
            out.write(json.dumps(v_res.to_dict(), indent=2) + "\n")
            return 0 if v_res.valid else 1

        if args.command == "diagnose":
            diag = run_health_diagnostics(
                args.workspace,
                engine_config_path=args.engine,
                limits_config_path=args.limits,
            )
            out.write(json.dumps(diag.to_dict(), indent=2) + "\n")
            return 0 if diag.overall_status.value in {"HEALTHY", "WARNING"} else 1

        if args.command == "recover-scan":
            tenant_store, ctx = _require_cli_tenant_storage(args.workspace, tenant_context)
            storage = tenant_store.as_isolated_backend()
            metadata = LocalMetadataStore(tenant_store.tenant_root_dir / "metadata", context=ctx)
            r_rep = scan_incomplete_executions(
                storage, metadata, stale_temp_hours=args.stale_hours
            )
            out.write(json.dumps(r_rep.to_dict(), indent=2) + "\n")
            return 0

        if args.command == "cleanup-orphans":
            tenant_store, _ctx = _require_cli_tenant_storage(args.workspace, tenant_context)
            storage = tenant_store.as_isolated_backend()
            cln_rep = cleanup_orphaned_temp_resources(
                storage,
                retention_hours=args.retention_hours,
                dry_run=not args.apply,
            )
            out.write(json.dumps(cln_rep.to_dict(), indent=2) + "\n")
            return 0 if cln_rep.total_failed == 0 else 1

        if args.command == "backup-metadata":
            b_res = create_metadata_backup(
                args.workspace,
                args.backup_dir,
                label=args.label,
                tenant_context=tenant_context,
            )
            out.write(json.dumps(b_res.to_dict(), indent=2) + "\n")
            return 0 if b_res.verified else 1

        if args.command == "restore-metadata":
            rst_res = restore_metadata_backup(
                args.backup,
                args.workspace,
                allow_overwrite_newer=args.allow_overwrite_newer,
                tenant_context=tenant_context,
            )
            out.write(json.dumps(rst_res.to_dict(), indent=2) + "\n")
            return 0

        return 2
    except WorkoraError as exc:
        logger.error(
            "CLI command failed",
            extra={"context": exc.to_diagnostic_dict()},
        )
        out.write(json.dumps({"valid": False, "error": exc.to_safe_dict()}, indent=2) + "\n")
        return 1

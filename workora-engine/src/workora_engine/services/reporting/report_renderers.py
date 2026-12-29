"""XLSX and CSV renderers for RBI-8 reusing proven DEX-9 & E5 pure-stdlib writers."""

from __future__ import annotations

import csv
import hashlib
import os
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from workora_engine.core.exceptions import ErrorCode, InfrastructureError, ProcessingError
from workora_engine.core.security import sanitize_filename
from workora_engine.services.data_processing.writers import sanitize_spreadsheet_cell
from workora_engine.services.document_extraction.dex9_models import Dex9ExportConfig
from workora_engine.services.document_extraction.dex9_writers import (
    Dex9WrittenFile,
    XlsxSheetSpec,
    write_csv_dataset,
    write_multisheet_xlsx,
)
from workora_engine.services.reporting.report_models import ReportContent, ReportExportConfig


def _to_dex9_cfg(cfg: ReportExportConfig) -> Dex9ExportConfig:
    return Dex9ExportConfig(
        csv_delimiter=cfg.csv_delimiter,
        csv_include_bom=cfg.csv_include_bom,
        xlsx_max_rows_per_sheet=cfg.xlsx_max_rows_per_sheet,
        sanitize_spreadsheet_formulas=cfg.sanitize_spreadsheet_formulas,
        max_output_bytes=cfg.max_output_bytes,
    )


def _unique_sheet_name(raw: str, used: set[str]) -> str:
    base = "".join(ch if ch not in "[]:*?/\\" else "_" for ch in raw).strip() or "Sheet"
    cand = base[:31]
    counter = 2
    while cand.casefold() in used:
        suffix = f"_{counter}"
        cand = f"{base[: 31 - len(suffix)]}{suffix}"
        counter += 1
    used.add(cand.casefold())
    return cand


def write_streaming_csv(
    target: Path,
    columns: Sequence[str],
    row_iter: Iterable[Mapping[str, object]],
    *,
    numeric_columns: frozenset[str] = frozenset(),
    config: ReportExportConfig,
) -> tuple[int, str, int]:
    """Stream arbitrary iterables to UTF-8 CSV in O(1) memory with formula escaping."""
    encoding = "utf-8-sig" if config.csv_include_bom else "utf-8"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    count = 0
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            newline="",
            dir=target.parent,
            prefix=".rbi8_scsv_",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            writer = csv.writer(fh, delimiter=config.csv_delimiter, lineterminator="\n")
            writer.writerow(columns)
            for row in row_iter:
                vals: list[str] = []
                for col in columns:
                    raw_obj = row.get(col)
                    raw_str = (
                        config.csv_null_representation
                        if raw_obj is None
                        else str(raw_obj)
                    )
                    if config.sanitize_spreadsheet_formulas:
                        vals.append(
                            sanitize_spreadsheet_cell(
                                raw_str, is_numeric=(col in numeric_columns)
                            )
                        )
                    else:
                        vals.append(raw_str)
                writer.writerow(vals)
                count += 1
                if count % 5000 == 0 and fh.tell() > config.max_output_bytes:
                    raise ProcessingError(
                        "Streaming CSV exceeded max_output_bytes quota.",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise InfrastructureError(
            f"Failed writing streaming CSV: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise

    digest = hashlib.sha256()
    size = 0
    with target.open("rb") as fh:
        while True:
            chunk = fh.read(65_536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest(), count


def render_report_xlsx(
    target: Path,
    relative_name: str,
    content: ReportContent,
    *,
    config: ReportExportConfig,
) -> tuple[Dex9WrittenFile, tuple[str, ...]]:
    """Build multi-sheet OOXML workbook from ReportContent via DEX-9 writer."""
    used_names: set[str] = set()
    sheets: list[XlsxSheetSpec] = []
    md = content.metadata

    exec_rows: list[dict[str, str]] = [
        {"Field": "Report ID", "Value": md.report_id},
        {"Field": "Report Version", "Value": str(md.report_version)},
        {"Field": "Title", "Value": md.title},
        {"Field": "Subtitle", "Value": md.subtitle},
        {"Field": "Customer Reference", "Value": md.customer_ref},
        {
            "Field": "Template",
            "Value": f"{md.template_name} ({md.template_id}@{md.template_version})",
        },
        {"Field": "Reporting Period", "Value": md.reporting_period},
        {"Field": "Generated At", "Value": md.generated_at},
        {"Field": "Delivery Status", "Value": md.delivery_status.value},
        {"Field": "Reconciliation Status", "Value": md.reconciliation_status},
        {"Field": "Release Eligibility", "Value": md.release_eligibility.value},
        {"Field": "Data Freshness", "Value": md.data_freshness},
    ]
    for idx, finding in enumerate(content.executive_findings, start=1):
        exec_rows.append({"Field": f"Finding {idx}", "Value": finding})
    for idx, w in enumerate(md.warnings, start=1):
        exec_rows.append({"Field": f"Warning {idx}", "Value": w})
    sheets.append(
        XlsxSheetSpec(
            name=_unique_sheet_name("Executive_Summary", used_names),
            columns=("Field", "Value"),
            rows=tuple(exec_rows),
        )
    )

    if content.kpis:
        kpi_rows = tuple(
            {
                "Metric": k.display_name,
                "Metric_ID": k.metric_id,
                "Version": k.metric_version,
                "Raw_Value": "" if k.raw_value is None else format(k.raw_value, "f"),
                "Formatted_Value": k.formatted_value,
                "Currency_Unit": k.currency_or_unit,
                "Period": k.reporting_period,
                "Comparison_Period": k.comparison_period,
                "Variance": k.variance_value,
                "Status": k.quality_status,
                "Lineage": k.lineage_ref,
            }
            for k in content.kpis
        )
        sheets.append(
            XlsxSheetSpec(
                name=_unique_sheet_name("KPI_Summary", used_names),
                columns=(
                    "Metric",
                    "Metric_ID",
                    "Version",
                    "Raw_Value",
                    "Formatted_Value",
                    "Currency_Unit",
                    "Period",
                    "Comparison_Period",
                    "Variance",
                    "Status",
                    "Lineage",
                ),
                rows=kpi_rows,
                numeric_columns=frozenset({"Raw_Value"}),
            )
        )

    for sec in content.sections:
        for tbl in sec.tables:
            sheets.append(
                XlsxSheetSpec(
                    name=_unique_sheet_name(tbl.title, used_names),
                    columns=tbl.column_names,
                    rows=tbl.rows,
                    numeric_columns=tbl.numeric_columns,
                )
            )

    if content.quality_rows:
        q_cols = tuple(content.quality_rows[0].keys())
        sheets.append(
            XlsxSheetSpec(
                name=_unique_sheet_name("Data_Quality", used_names),
                columns=q_cols,
                rows=content.quality_rows,
            )
        )

    if content.reconciliation_rows:
        r_cols = tuple(content.reconciliation_rows[0].keys())
        sheets.append(
            XlsxSheetSpec(
                name=_unique_sheet_name("Reconciliation", used_names),
                columns=r_cols,
                rows=content.reconciliation_rows,
            )
        )

    if content.exception_rows:
        e_cols = tuple(content.exception_rows[0].keys())
        sheets.append(
            XlsxSheetSpec(
                name=_unique_sheet_name("Exceptions", used_names),
                columns=e_cols,
                rows=content.exception_rows,
            )
        )

    meth = content.methodology
    meth_rows = (
        {"Item": "Reporting Period", "Detail": meth.reporting_period},
        {"Item": "Metric Definitions", "Detail": "; ".join(meth.metric_definitions)},
        {"Item": "Filters", "Detail": "; ".join(meth.filters)},
        {"Item": "Currency Rules", "Detail": "; ".join(meth.currency_rules)},
        {"Item": "Rounding Rules", "Detail": "; ".join(meth.rounding_rules)},
        {"Item": "Source Datasets", "Detail": "; ".join(meth.source_datasets)},
        {"Item": "Known Limitations", "Detail": "; ".join(meth.known_limitations)},
    )
    sheets.append(
        XlsxSheetSpec(
            name=_unique_sheet_name("Methodology", used_names),
            columns=("Item", "Detail"),
            rows=meth_rows,
        )
    )

    lin_rows = tuple(
        {"Key": str(k), "Value": str(v)} for k, v in sorted(content.lineage.items())
    )
    sheets.append(
        XlsxSheetSpec(
            name=_unique_sheet_name("Lineage", used_names),
            columns=("Key", "Value"),
            rows=lin_rows,
        )
    )

    written = write_multisheet_xlsx(
        target,
        relative_name,
        sheets,
        config=_to_dex9_cfg(config),
    )
    return written, tuple(s.name for s in sheets)


def render_report_csvs(
    out_dir: Path,
    content: ReportContent,
    *,
    config: ReportExportConfig,
) -> tuple[Dex9WrittenFile, ...]:
    """Emit separate unambiguous CSV files per dataset kind via DEX-9 writer."""
    dx_cfg = _to_dex9_cfg(config)
    files: list[Dex9WrittenFile] = []

    if content.kpis:
        kpi_cols = (
            "metric_name",
            "metric_id",
            "metric_version",
            "raw_value",
            "currency_or_unit",
            "reporting_period",
            "comparison_period",
            "variance_value",
            "quality_status",
            "lineage_ref",
        )
        kpi_rows = tuple(
            {
                "metric_name": k.metric_name,
                "metric_id": k.metric_id,
                "metric_version": k.metric_version,
                "raw_value": (
                    config.csv_null_representation
                    if k.raw_value is None
                    else format(k.raw_value, "f")
                ),
                "currency_or_unit": k.currency_or_unit,
                "reporting_period": k.reporting_period,
                "comparison_period": k.comparison_period,
                "variance_value": k.variance_value,
                "quality_status": k.quality_status,
                "lineage_ref": k.lineage_ref,
            }
            for k in content.kpis
        )
        files.append(
            write_csv_dataset(
                out_dir / "kpi_summary.csv",
                "kpi_summary.csv",
                kpi_cols,
                kpi_rows,
                numeric_columns=frozenset({"raw_value"}),
                config=dx_cfg,
            )
        )

    for sec in content.sections:
        for tbl in sec.tables:
            fname = sanitize_filename(f"{tbl.dataset_kind}_{tbl.table_id}.csv")
            files.append(
                write_csv_dataset(
                    out_dir / fname,
                    fname,
                    tbl.column_names,
                    tbl.rows,
                    numeric_columns=tbl.numeric_columns,
                    config=dx_cfg,
                )
            )

    if content.reconciliation_rows:
        r_cols = tuple(content.reconciliation_rows[0].keys())
        files.append(
            write_csv_dataset(
                out_dir / "reconciliation.csv",
                "reconciliation.csv",
                r_cols,
                content.reconciliation_rows,
                config=dx_cfg,
            )
        )

    if content.exception_rows:
        e_cols = tuple(content.exception_rows[0].keys())
        files.append(
            write_csv_dataset(
                out_dir / "exceptions.csv",
                "exceptions.csv",
                e_cols,
                content.exception_rows,
                config=dx_cfg,
            )
        )

    if not files:
        # Ensure at least one summary metadata CSV exists when CSV format is requested.
        md = content.metadata
        files.append(
            write_csv_dataset(
                out_dir / "report_summary.csv",
                "report_summary.csv",
                ("field", "value"),
                (
                    {"field": "report_id", "value": md.report_id},
                    {"field": "template_id", "value": md.template_id},
                    {"field": "template_version", "value": md.template_version},
                    {"field": "delivery_status", "value": md.delivery_status.value},
                ),
                config=dx_cfg,
            )
        )
    return tuple(files)

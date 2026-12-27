"""Integration & privacy tests connecting E3 ingestion to E4 schema profiling."""

from pathlib import Path

import pytest

from tests.fixtures.ooxml_builder import SheetSpec, build_workbook
from workora_engine.core.config import load_limits_config
from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError
from workora_engine.ingestion import ingest_files
from workora_engine.schema import (
    ProfilingConfig,
    ProfilingDepth,
    StatisticMode,
    compare_multiple_schemas,
    discover_schema_from_rows,
    discover_schemas_from_ingestion,
    load_mapping_policy,
    load_profiling_config,
    map_schema_columns,
)
from workora_engine.storage import LocalStorageBackend

_ROOT = Path(__file__).resolve().parents[2]
_LIMITS = load_limits_config(_ROOT / "config" / "limits.json")


def test_end_to_end_csv_and_multisheet_xlsx_from_ingestion(tmp_path: Path) -> None:
    csv_file = tmp_path / "jan_sales.csv"
    csv_file.write_text(
        "customer_id,Client,Invoice Dt,net_amount,customer_email\n"
        "C001,Acme,2026-01-01,100.50,alice@example.com\n"
        "C002,Beta,2026-01-02,200.25,bob@example.com\n"
        "C003,Gamma,2026-01-03,300.00,carol@example.com\n",
        encoding="utf-8",
    )
    xlsx_file = build_workbook(
        tmp_path / "feb_sales.xlsx",
        [
            SheetSpec(
                name="Invoices",
                rows=[
                    ["cust_id", "customer_name", "bill_date", "net_amount"],
                    ["C004", "Delta", "2026-02-01", 400.00],
                    ["C005", "Epsilon", "2026-02-02", 500.75],
                ],
            ),
            SheetSpec(name="EmptySheet", rows=[]),
        ],
    )

    storage = LocalStorageBackend(tmp_path / "store")
    ing = ingest_files([csv_file, xlsx_file], limits=_LIMITS, storage=storage)
    assert ing.all_files_accepted is True

    prof_cfg = load_profiling_config(_ROOT / "config" / "profiling.example.json")
    schemas = discover_schemas_from_ingestion(
        ing, storage=storage, limits=_LIMITS, profiling_config=prof_cfg
    )
    # Empty Excel sheet is skipped automatically.
    assert len(schemas) == 2

    policy = load_mapping_policy(_ROOT / "config" / "mapping_policy.example.json")
    reports = [map_schema_columns(s, policy) for s in schemas]
    cross = compare_multiple_schemas(schemas, mapping_reports=reports)
    assert cross.compatible_for_consolidation is True
    assert set(cross.common_fields_intersection) == {
        "customer_id",
        "customer_name",
        "invoice_date",
        "net_amount",
    }
    assert "Client" in cross.naming_variations["customer_name"]
    assert "customer_name" in cross.naming_variations["customer_name"]

    # Privacy default: no raw customer values or emails exposed in profile.
    csv_schema = schemas[0]
    email_col = next(c for c in csv_schema.columns if c.normalised_name == "customer_email")
    assert email_col.sample_values == ()
    assert "alice@example.com" not in str(csv_schema.to_dict())
    assert "customer_id" in csv_schema.primary_key_candidates


def test_privacy_suppression_even_when_samples_enabled() -> None:
    rows = [
        ["customer_email", "notes", "region"],
        ["alice@example.com", "Call 9876543210 asap", "North"],
        ["bob@example.com", "Safe note", "South"],
    ]
    schema = discover_schema_from_rows(
        rows,
        source_filename="pii.csv",
        source_format="csv",
        config=ProfilingConfig(expose_sample_values=True, redact_sample_patterns=True),
    )
    by_name = {c.normalised_name: c for c in schema.columns}
    assert by_name["customer_email"].sample_values == ()
    assert (
        by_name["customer_email"].sample_values_suppressed_reason
        == "sensitive_column_name_policy"
    )
    assert "[REDACTED]" in by_name["notes"].sample_values
    assert "9876543210" not in str(schema.to_dict())
    assert "alice@example.com" not in str(schema.to_dict())


def test_sampling_modes_approximate_distinct_and_limits(tmp_path: Path) -> None:
    def row_gen() -> list[list[str]]:
        return [["id", "val"]] + [[f"ID{i:05d}", str(i % 3)] for i in range(1, 201)]

    schema_only = discover_schema_from_rows(
        row_gen(),
        source_filename="s.csv",
        source_format="csv",
        config=ProfilingConfig(depth=ProfilingDepth.SCHEMA_ONLY),
    )
    assert schema_only.rows_inspected == 0
    assert schema_only.statistic_mode is StatisticMode.SAMPLED

    sampled = discover_schema_from_rows(
        row_gen(),
        source_filename="s.csv",
        source_format="csv",
        config=ProfilingConfig(depth=ProfilingDepth.SAMPLE, sample_row_limit=50),
    )
    assert sampled.rows_inspected == 50
    assert sampled.statistic_mode is StatisticMode.SAMPLED

    approx = discover_schema_from_rows(
        row_gen(),
        source_filename="s.csv",
        source_format="csv",
        config=ProfilingConfig(depth=ProfilingDepth.FULL, max_distinct_tracked=10),
    )
    assert approx.rows_inspected == 200
    assert approx.statistic_mode is StatisticMode.APPROXIMATE
    assert approx.columns[0].distinct_is_approximate is True

    with pytest.raises(ProcessingError) as exc_info:
        discover_schema_from_rows(
            [["a", "b", "c"], ["1", "2", "3"]],
            source_filename="wide.csv",
            source_format="csv",
            config=ProfilingConfig(max_columns=2),
        )
    assert exc_info.value.code is ErrorCode.PROFILING_RESOURCE_LIMIT

    with pytest.raises(DataError) as empty_exc:
        discover_schema_from_rows([], source_filename="empty.csv", source_format="csv")
    assert empty_exc.value.code is ErrorCode.SCHEMA_EMPTY

"""Unit tests for schema fingerprinting, cross-file comparison, and schema drift."""

from workora_engine.schema import (
    DriftSeverity,
    SchemaCompatibilityStatus,
    build_approved_schema,
    compare_multiple_schemas,
    compare_schemas,
    detect_schema_drift,
    discover_schema_from_rows,
)


def test_deterministic_fingerprints_and_reordered_equivalence() -> None:
    s1 = discover_schema_from_rows(
        [["id", "name", "amount"], ["C001", "Alice", "10.00"]],
        source_filename="a.csv",
        source_format="csv",
    )
    s1_repeat = discover_schema_from_rows(
        [["id", "name", "amount"], ["C999", "DifferentSecretValue", "999.99"]],
        source_filename="other_name.csv",
        source_format="csv",
    )
    s_reordered = discover_schema_from_rows(
        [["amount", "id", "name"], ["10.00", "C001", "Alice"]],
        source_filename="reordered.csv",
        source_format="csv",
    )

    # Fingerprints ignore raw customer values & filenames.
    assert s1.fingerprint == s1_repeat.fingerprint
    assert s1.order_insensitive_fingerprint == s1_repeat.order_insensitive_fingerprint

    cmp_exact = compare_schemas(s1, s1_repeat)
    assert cmp_exact.compatibility is SchemaCompatibilityStatus.EXACT_MATCH

    cmp_reord = compare_schemas(s1, s_reordered)
    assert cmp_reord.compatibility is SchemaCompatibilityStatus.REORDERED_EQUIVALENT
    assert cmp_reord.exact_match is False
    assert cmp_reord.order_insensitive_match is True


def test_renamed_missing_extra_type_conflict_and_incompatible_comparison() -> None:
    base = discover_schema_from_rows(
        [["customer_id", "invoice_date", "amount"], ["C001", "2026-01-01", "100.00"]],
        source_filename="base.csv",
        source_format="csv",
    )
    renamed = discover_schema_from_rows(
        [["customer_id", "invoice_dt", "amount"], ["C001", "2026-01-01", "100.00"]],
        source_filename="ren.csv",
        source_format="csv",
    )
    type_conflict = discover_schema_from_rows(
        [["customer_id", "invoice_date", "amount"], ["C001", "2026-01-01", "not-a-number"]],
        source_filename="conflict.csv",
        source_format="csv",
    )
    extra_missing = discover_schema_from_rows(
        [["customer_id", "region"], ["C001", "North"]],
        source_filename="em.csv",
        source_format="csv",
    )
    incompatible = discover_schema_from_rows(
        [["planet", "orbit_km"], ["Mars", "227900000"]],
        source_filename="unrelated.csv",
        source_format="csv",
    )

    assert compare_schemas(base, renamed).compatibility is SchemaCompatibilityStatus.SIMILAR_RENAMED
    assert (
        compare_schemas(base, type_conflict).compatibility
        is SchemaCompatibilityStatus.TYPE_CONFLICT
    )
    assert (
        compare_schemas(base, extra_missing).compatibility
        is SchemaCompatibilityStatus.MISSING_OR_EXTRA_COLUMNS
    )
    assert (
        compare_schemas(base, incompatible).compatibility
        is SchemaCompatibilityStatus.INCOMPATIBLE
    )

    cross = compare_multiple_schemas([base, type_conflict, extra_missing])
    assert cross.compatible_for_consolidation is False
    assert "amount" in cross.type_conflicts
    assert "region" in cross.missing_by_source["base.csv"]


def test_schema_drift_detection_and_baseline_immutability() -> None:
    baseline_schema = discover_schema_from_rows(
        [
            ["id", "amount", "status", "region"],
            ["C001", "10.00", "open", "North"],
            ["C002", "20.00", "closed", "South"],
        ],
        source_filename="v1.csv",
        source_format="csv",
    )
    approved = build_approved_schema(baseline_schema, approved_by="architect")
    orig_fp = approved.fingerprint

    drifted = discover_schema_from_rows(
        [
            ["status", "id", "amount", "notes"],
            ["open", "C001", "oops-text", ""],
            ["closed", "C002", "still-text", ""],
        ],
        source_filename="v2.csv",
        source_format="csv",
    )
    drift = detect_schema_drift(approved, drifted)
    assert drift.has_breaking_drift is True
    assert drift.highest_severity is DriftSeverity.BREAKING
    assert "region" in drift.removed_columns
    assert "notes" in drift.added_columns
    assert any(tc[0] == "amount" for tc in drift.type_changes)
    assert "id" in drift.reordered_columns
    # Approved baseline must remain unchanged.
    assert approved.fingerprint == orig_fp

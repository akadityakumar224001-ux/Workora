"""Unit tests for explainable column mapping, safety guards, and manual overrides."""

from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.schema import (
    CanonicalFieldSpec,
    InferredDataType,
    MappingMethod,
    MappingOutcome,
    MappingPolicy,
    apply_manual_override,
    discover_schema_from_rows,
    load_mapping_policy,
    map_schema_columns,
)

_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"


class _StubSemanticProvider:
    def score(self, source_column: str, canonical_field: str) -> float:
        if source_column == "account_holder_entity" and canonical_field == "customer_name":
            return 0.82
        return 0.0


def test_exact_normalised_alias_similarity_and_unmapped_outcomes() -> None:
    policy = load_mapping_policy(_CONFIG_DIR / "mapping_policy.example.json")
    rows = [
        ["customer_id", "Client", "Invoice Dt", "net_val", "mystery_col"],
        ["C001", "Acme", "2026-01-01", "100.50", "xyz"],
        ["C002", "Beta", "2026-01-02", "200.00", "abc"],
    ]
    schema = discover_schema_from_rows(rows, source_filename="a.csv", source_format="csv")
    report = map_schema_columns(schema, policy)

    by_col = {m.original_column: m for m in report.mappings}
    assert by_col["customer_id"].outcome is MappingOutcome.AUTO_APPROVED
    assert by_col["customer_id"].method is MappingMethod.EXACT
    assert by_col["Client"].outcome is MappingOutcome.AUTO_APPROVED
    assert by_col["Client"].method is MappingMethod.CONFIGURED_ALIAS
    assert by_col["Invoice Dt"].proposed_canonical_field == "invoice_date"
    assert by_col["Invoice Dt"].outcome is MappingOutcome.AUTO_APPROVED
    assert by_col["net_val"].proposed_canonical_field == "net_amount"
    assert by_col["net_val"].outcome is MappingOutcome.REVIEW_REQUIRED
    assert by_col["mystery_col"].outcome is MappingOutcome.UNMAPPED
    assert report.can_auto_proceed is False


def test_protected_concepts_never_auto_merge_and_semantic_requires_review() -> None:
    policy = MappingPolicy(
        schema_version="1.0.0",
        canonical_fields=(
            CanonicalFieldSpec("customer_name", InferredDataType.TEXT, required=True),
            CanonicalFieldSpec("net_amount", InferredDataType.DECIMAL, required=True),
            CanonicalFieldSpec("invoice_date", InferredDataType.DATE, required=True),
            CanonicalFieldSpec("unit_price", InferredDataType.DECIMAL),
            CanonicalFieldSpec("transaction_reference", InferredDataType.IDENTIFIER),
        ),
        review_token_similarity_threshold=0.35,
    )
    rows = [
        [
            "customer_id",
            "gross_amount",
            "payment_date",
            "quantity",
            "account_number",
            "account_holder_entity",
        ],
        ["C001", "100.00", "2026-01-01", "5", "ACC001", "Acme"],
    ]
    schema = discover_schema_from_rows(rows, source_filename="risky.csv", source_format="csv")
    report = map_schema_columns(schema, policy, semantic_provider=_StubSemanticProvider())

    for mapping in report.mappings:
        assert mapping.outcome is not MappingOutcome.AUTO_APPROVED

    by_col = {m.original_column: m for m in report.mappings}
    assert any("Protected concept" in w for w in by_col["gross_amount"].conflict_warnings)
    assert by_col["account_holder_entity"].method is MappingMethod.SEMANTIC_SIMILARITY
    assert by_col["account_holder_entity"].outcome is MappingOutcome.REVIEW_REQUIRED


def test_manual_override_records_audit_trail_and_conflict_detection() -> None:
    policy = load_mapping_policy(_CONFIG_DIR / "mapping_policy.example.json")
    rows = [
        ["customer_id", "customer_name", "Client", "invoice_date", "total_val"],
        ["C001", "Acme", "Acme Ltd", "2026-01-01", "50.00"],
    ]
    schema = discover_schema_from_rows(rows, source_filename="ov.csv", source_format="csv")
    report = map_schema_columns(schema, policy)

    # Both customer_name and Client target customer_name → conflict flagged!
    assert len(report.conflicts) == 1
    assert any(i.error_code is ErrorCode.MAPPING_CONFLICT for i in report.issues)

    # Human unmaps Client and maps total_val → net_amount.
    step1 = apply_manual_override(
        report,
        original_column="Client",
        target_canonical_field=None,
        approved_by="qa.lead",
        reason="Client is legacy label duplicate",
        policy=policy,
        schema=schema,
    )
    step2 = apply_manual_override(
        step1,
        original_column="total_val",
        target_canonical_field="net_amount",
        approved_by="qa.lead",
        reason="Confirmed net value before tax",
        policy=policy,
        schema=schema,
    )
    assert step2.can_auto_proceed is True
    assert len(step2.manual_overrides) == 2
    assert step2.manual_overrides[0].previous_canonical_field == "customer_name"
    assert step2.manual_overrides[1].override_canonical_field == "net_amount"

    with pytest.raises(ProcessingError):
        apply_manual_override(
            step2,
            original_column="total_val",
            target_canonical_field="unknown_field",
            approved_by="qa.lead",
            reason="invalid target",
            policy=policy,
        )

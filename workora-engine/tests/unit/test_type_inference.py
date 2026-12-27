"""Unit tests for cautious type inference, ambiguity handling, and identifier safety."""

from workora_engine.schema import EvidenceLevel, InferredDataType, infer_column_type


def test_leading_zero_and_alphanumeric_identifiers_never_become_numeric() -> None:
    zip_res = infer_column_type(
        ["00123", "00456", "07890", "01234", "05678"], normalised_name="zip"
    )
    assert zip_res.inferred_type is InferredDataType.IDENTIFIER
    assert zip_res.has_leading_zeros is True

    inv_res = infer_column_type(
        ["INV-2026-001", "INV-2026-002", "INV-2026-003", "INV-2026-004", "INV-2026-005"],
        normalised_name="invoice_no",
    )
    assert inv_res.inferred_type is InferredDataType.IDENTIFIER

    id_num = infer_column_type(
        ["1001", "1002", "1003", "1004", "1005"], normalised_name="customer_id"
    )
    assert id_num.inferred_type is InferredDataType.IDENTIFIER
    assert id_num.evidence_level is EvidenceLevel.WEAK


def test_date_ambiguity_and_disambiguation() -> None:
    ambig = infer_column_type(["01/02/2026", "03/04/2026", "05/06/2026"])
    assert ambig.inferred_type is InferredDataType.DATE
    assert ambig.evidence_level is EvidenceLevel.WEAK
    assert any("ambiguous" in note.lower() for note in ambig.ambiguity_indicators)

    dmy = infer_column_type(["01/02/2026", "25/03/2026", "14/04/2026", "02/05/2026", "18/06/2026"])
    assert dmy.inferred_type is InferredDataType.DATE
    assert dmy.evidence_level is EvidenceLevel.MODERATE
    assert "DMY(/)" in dmy.detected_date_formats

    conflict = infer_column_type(["25/03/2026", "03/25/2026"])
    assert conflict.inferred_type is InferredDataType.DATE
    assert conflict.evidence_level is EvidenceLevel.WEAK
    assert any("conflicting" in note.lower() for note in conflict.ambiguity_indicators)

    iso_dt = infer_column_type(
        ["2026-01-01T10:00:00Z", "2026-01-02T11:30:00Z", "2026-01-03T12:00:00Z"]
    )
    assert iso_dt.inferred_type is InferredDataType.DATETIME

    tm = infer_column_type(["09:15:00", "14:30:00", "23:59:59"])
    assert tm.inferred_type is InferredDataType.TIME


def test_currency_percentage_boolean_mixed_and_unknown() -> None:
    cur = infer_column_type(["$100.00", "($50.25)", "$1,250.00"])
    assert cur.inferred_type is InferredDataType.CURRENCY
    assert "USD_OR_DOLLAR" in cur.detected_currencies

    multi_cur = infer_column_type(["$10.00", "€20.00"])
    assert multi_cur.inferred_type is InferredDataType.CURRENCY
    assert multi_cur.evidence_level is EvidenceLevel.WEAK
    assert any("multiple_currencies" in a for a in multi_cur.ambiguity_indicators)

    pct = infer_column_type(["12.5%", "-3%", "0%"])
    assert pct.inferred_type is InferredDataType.PERCENTAGE

    bl = infer_column_type(["yes", "no", "YES", "NO"])
    assert bl.inferred_type is InferredDataType.BOOLEAN

    dec = infer_column_type(["10", "20", "30.5"])
    assert dec.inferred_type is InferredDataType.DECIMAL
    assert "integer_and_decimal_combined" in dec.numeric_pattern_notes

    mixed = infer_column_type(["10", "20", "not-a-number"])
    assert mixed.inferred_type is InferredDataType.MIXED
    assert mixed.evidence_level is EvidenceLevel.WEAK

    empty = infer_column_type(["", "N/A", "null"])
    assert empty.inferred_type is InferredDataType.UNKNOWN
    assert empty.evidence_level is EvidenceLevel.NONE

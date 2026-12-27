"""Unit tests for column normalisation, collisions, and Unicode headers."""

from workora_engine.schema import normalise_column_name, normalise_headers


def test_normalisation_examples_and_unicode() -> None:
    assert normalise_column_name("Customer Name") == "customer_name"
    assert normalise_column_name("CUSTOMER-NAME") == "customer_name"
    assert normalise_column_name("Customer.Name") == "customer_name"
    assert normalise_column_name("Invoice Date") == "invoice_date"
    assert normalise_column_name("  InvoiceDate / (USD)!! ") == "invoice_date_usd"
    assert normalise_column_name("Café Revenue") == "café_revenue"
    assert normalise_column_name("客户 编号") == "客户_编号"
    assert normalise_column_name("   ") == "unnamed_column"


def test_duplicate_and_normalisation_collision_resolution_preserves_originals() -> None:
    raw = ["Customer Name", "customer-name", "Customer.Name", "customer_name_2", ""]
    normed, dup_orig, collisions = normalise_headers(raw)

    assert [c.original_name for c in normed] == raw
    names = [c.normalised_name for c in normed]
    # All normalised names must be unique and never steal single-occurrence `customer_name_2`.
    assert len(set(names)) == len(raw)
    assert names[0] == "customer_name"
    assert names[3] == "customer_name_2"
    assert "customer_name" in collisions
    assert normed[1].collision_resolved is True
    assert normed[4].was_blank is True
    assert dup_orig == ()

    _, dup_raw, _ = normalise_headers(["Amount", "amount", "AMOUNT"])
    assert dup_raw == ("Amount",)

"""Deterministic, privacy-safe schema fingerprinting (never hashes raw records)."""

from __future__ import annotations

from collections.abc import Sequence

from workora_engine.core.models import canonical_sha256
from workora_engine.schema.models import ColumnProfile


def compute_schema_fingerprint(
    columns: Sequence[ColumnProfile],
    *,
    schema_version: str,
    order_sensitive: bool = True,
) -> str:
    """Compute a reproducible SHA-256 fingerprint over structural schema metadata only."""
    items = [
        {
            "normalised_name": col.normalised_name,
            "inferred_type": col.inferred_type.inferred_type.value,
            "was_blank_header": col.was_blank_header,
            "collision_resolved": col.collision_resolved,
        }
        for col in columns
    ]
    if order_sensitive:
        payload_columns: list[dict[str, object]] = [
            {**item, "position": col.position} for col, item in zip(columns, items, strict=True)
        ]
    else:
        payload_columns = sorted(
            ({**item} for item in items),
            key=lambda item: (str(item["normalised_name"]), str(item["inferred_type"])),
        )
    return canonical_sha256(
        {
            "schema_version": schema_version,
            "order_sensitive": order_sensitive,
            "columns": payload_columns,
        }
    )

"""Safe, deterministic, Unicode-aware column name normalisation."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from typing import Final

from workora_engine.schema.models import NormalisedColumn

_CAMEL_BOUNDARY_1: Final[re.Pattern[str]] = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_BOUNDARY_2: Final[re.Pattern[str]] = re.compile(r"([A-Z]+)([A-Z][a-z])")
_UNDERSCORE_RUN: Final[re.Pattern[str]] = re.compile(r"_+")
_BLANK_COLUMN_BASE: Final[str] = "unnamed_column"


def normalise_column_name(raw_name: str) -> str:
    """Convert an arbitrary header into a clean Unicode snake_case identifier.

    Preserves Unicode letters and digits while collapsing whitespace, punctuation,
    repeated separators, and camelCase boundaries cleanly. Never discards the
    original name — callers should store both via `normalise_headers()`.
    """
    text = unicodedata.normalize("NFKC", raw_name).strip()
    if not text:
        return _BLANK_COLUMN_BASE

    text = _CAMEL_BOUNDARY_2.sub(r"\1_\2", text)
    text = _CAMEL_BOUNDARY_1.sub(r"\1_\2", text)

    chars: list[str] = []
    for ch in text:
        category = unicodedata.category(ch)
        # Keep Unicode letters (L*), marks (M*) attached to letters, and digits (N*).
        if category[0] in {"L", "M", "N"}:
            chars.append(ch)
        else:
            chars.append("_")

    collapsed = _UNDERSCORE_RUN.sub("_", "".join(chars)).strip("_").casefold()
    return collapsed if collapsed else _BLANK_COLUMN_BASE


def normalise_headers(
    raw_headers: Sequence[str],
) -> tuple[tuple[NormalisedColumn, ...], tuple[str, ...], tuple[str, ...]]:
    """Normalise all headers deterministically while preserving original names.

    Returns `(normalised_columns, duplicate_original_columns, collision_names)`.
    Duplicate normalised names (or blank headers) receive deterministic suffixes
    (`_2`, `_3`, ...) that skip any already-claimed names so every output
    column name is guaranteed unique.
    """
    raw_seen: dict[str, str] = {}
    dup_seen_folded: set[str] = set()
    dup_originals: list[str] = []
    base_names: list[str] = []
    blank_flags: list[bool] = []
    base_counts: dict[str, int] = {}

    for raw in raw_headers:
        stripped = raw.strip()
        is_blank = stripped == ""
        blank_flags.append(is_blank)
        if not is_blank:
            folded = stripped.casefold()
            if folded in raw_seen:
                if folded not in dup_seen_folded:
                    dup_seen_folded.add(folded)
                    dup_originals.append(raw_seen[folded])
            else:
                raw_seen[folded] = stripped

        norm = normalise_column_name(raw)
        base_names.append(norm)
        base_counts[norm] = base_counts.get(norm, 0) + 1

    # Reserve single-occurrence names so collision suffixes never steal them,
    # while tracking already-assigned names so duplicates keep their first slot.
    reserved_single: set[str] = {name for name, count in base_counts.items() if count == 1}
    assigned_names: set[str] = set()
    collisions: list[str] = []
    result: list[NormalisedColumn] = []

    for pos, (raw, base, is_blank) in enumerate(
        zip(raw_headers, base_names, blank_flags, strict=True), start=1
    ):
        collision_resolved = False
        note = ""
        if is_blank:
            candidate = f"{_BLANK_COLUMN_BASE}_{pos}"
            suffix = 2
            while candidate in assigned_names or candidate in reserved_single:
                candidate = f"{_BLANK_COLUMN_BASE}_{pos}_{suffix}"
                suffix += 1
            assigned_names.add(candidate)
            collision_resolved = base_counts[base] > 1
            note = "Blank source header assigned deterministic positional name."
            if collision_resolved and base not in collisions:
                collisions.append(base)
        elif base not in assigned_names:
            candidate = base
            assigned_names.add(candidate)
        else:
            suffix = 2
            candidate = f"{base}_{suffix}"
            while candidate in assigned_names or candidate in reserved_single:
                suffix += 1
                candidate = f"{base}_{suffix}"
            assigned_names.add(candidate)
            collision_resolved = True
            note = f"Collision after normalisation of '{raw}' resolved with suffix '_{suffix}'."
            if base not in collisions:
                collisions.append(base)

        result.append(
            NormalisedColumn(
                position=pos,
                original_name=raw,
                normalised_name=candidate,
                collision_resolved=collision_resolved,
                was_blank=is_blank,
                note=note,
            )
        )

    return tuple(result), tuple(dup_originals), tuple(collisions)

"""Configurable free-text PII and secret inspection/minimisation boundary (P1.2 ADV-008).

Remediations:
- Case-insensitive IBAN matching.
- Obfuscated email detection (`[at]` / `(at)` / ` at ` + `[dot]` / `(dot)` / ` dot `).
- Unlabelled numeric account-number candidates (10-18 digits, flagged uncertain).
- Broader phone & separator variations.

Honest limitation:
- Regex detection CANNOT guarantee 100% recall of bare unlabelled personal names or
  context-dependent confidential facts. Treat as defence-in-depth alongside schema-only
  transfers and mandatory human review for uncertain matches.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Final

from workora_engine.privacy.models import RedactionSummary

_DEFAULT_PATTERNS: Final[tuple[tuple[str, re.Pattern[str], bool], ...]] = (
    (
        "EMAIL",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        False,
    ),
    (
        "OBFUSCATED_EMAIL",
        re.compile(
            r"\b[A-Za-z0-9._%+-]+\s*(?:\[at\]|\(at\)|\{at\}|\s+at\s+)\s*"
            r"[A-Za-z0-9.-]+\s*(?:\[dot\]|\(dot\)|\{dot\}|\s+dot\s+)\s*[A-Za-z]{2,}\b",
            re.IGNORECASE,
        ),
        True,
    ),
    (
        "BEARER_TOKEN",
        re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*\b", re.IGNORECASE),
        False,
    ),
    (
        "SECRET_ASSIGNMENT",
        re.compile(
            r"\b(?:password|passwd|secret|api[_-]?key|access[_-]?key|token)"
            r"\s*[:=]\s*[^\s,;\"']+",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        "IBAN_LIKE",
        re.compile(r"\b[A-Za-z]{2}\d{2}(?:[\s-]?[A-Za-z0-9]){11,30}\b", re.IGNORECASE),
        False,
    ),
    (
        "TAX_ID_US_SSN",
        re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
        False,
    ),
    (
        "TAX_ID_IN_PAN",
        re.compile(r"\b[A-Za-z]{5}\d{4}[A-Za-z]\b", re.IGNORECASE),
        False,
    ),
    (
        "TAX_ID_IN_GSTIN",
        re.compile(
            r"\b\d{2}[A-Za-z]{5}\d{4}[A-Za-z][1-9A-Za-z]Z[0-9A-Za-z]\b",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        "PAYMENT_CARD_LIKE",
        re.compile(r"\b(?:\d[ -]?){13,19}\b"),
        True,
    ),
    (
        "PHONE_LIKE",
        re.compile(
            r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?"
            r"(?:\(\d{2,4}\)|\d{2,4})[\s.-]\d{3,4}[\s.-]\d{3,4}\b"
        ),
        True,
    ),
    (
        "ACCOUNT_REF_HINT",
        re.compile(
            r"\b(?:acct|account|routing|sort\s*code)\s*(?:no|num|number|#|:)?\s*[A-Z0-9-]{5,}\b",
            re.IGNORECASE,
        ),
        True,
    ),
    (
        "NUMERIC_ACCOUNT_CANDIDATE",
        re.compile(r"(?<!\d)\d{10,18}(?!\d)"),
        True,
    ),
    (
        "HONORIFIC_NAME_HINT",
        re.compile(r"\b(?:Mr|Mrs|Ms|Dr)\.\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?\b"),
        True,
    ),
)


def scrub_free_text(
    text: str,
    *,
    extra_patterns: Sequence[tuple[str, re.Pattern[str]]] = (),
) -> tuple[str, dict[str, int], bool]:
    """Return `(redacted_text, replacement_counts_by_label, has_uncertain_hint)`."""
    if not text:
        return text, {}, False
    out = text
    counts: dict[str, int] = {}
    uncertain = False

    for label, pattern, is_uncertain in _DEFAULT_PATTERNS:
        new_text, n = pattern.subn(f"[REDACTED:{label}]", out)
        if n > 0:
            counts[label] = counts.get(label, 0) + n
            out = new_text
            if is_uncertain:
                uncertain = True

    for label, pattern in extra_patterns:
        new_text, n = pattern.subn(f"[REDACTED:{label}]", out)
        if n > 0:
            counts[label] = counts.get(label, 0) + n
            out = new_text
            uncertain = True

    return out, counts, uncertain


def scrub_free_text_mapping(
    fields: Mapping[str, str],
    *,
    extra_patterns: Sequence[tuple[str, re.Pattern[str]]] = (),
) -> tuple[dict[str, str], RedactionSummary]:
    """Scrub a mapping of free-text fields without mutating the original mapping."""
    cleaned: dict[str, str] = {}
    total_counts: dict[str, int] = {}
    fields_redacted = 0
    any_uncertain = False

    for key, val in fields.items():
        redacted_val, counts, uncertain = scrub_free_text(val, extra_patterns=extra_patterns)
        cleaned[key] = redacted_val
        if counts:
            fields_redacted += 1
            for lbl, cnt in counts.items():
                total_counts[lbl] = total_counts.get(lbl, 0) + cnt
        if uncertain:
            any_uncertain = True

    summary = RedactionSummary(
        fields_inspected=len(fields),
        fields_redacted=fields_redacted,
        replacement_counts=total_counts,
        uncertain_matches_detected=any_uncertain,
        review_required=any_uncertain,
    )
    return cleaned, summary

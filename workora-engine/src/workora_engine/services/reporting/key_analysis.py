"""Evidence-based business entity, key, and grain analysis for RBI-3."""

from __future__ import annotations

import itertools
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from workora_engine.schema.models import DEFAULT_NULL_TOKENS
from workora_engine.schema.normalisation import normalise_column_name
from workora_engine.schema.type_inference import column_name_hints_identifier, is_null_token
from workora_engine.services.reporting.modelling_models import (
    BusinessEntityType,
    EntityAliasRule,
    EntityIdentificationResult,
    GrainDeclaration,
    KeyAnalysisResult,
    KeyClassification,
)

_LEADING_ZERO_RE: Final[re.Pattern[str]] = re.compile(r"^0[0-9]+$")

DEFAULT_ENTITY_RULES: Final[tuple[EntityAliasRule, ...]] = (
    EntityAliasRule(
        BusinessEntityType.ORDER_LINE,
        ("order_line", "orderline", "lines"),
        ("line_id", "order_id"),
    ),
    EntityAliasRule(
        BusinessEntityType.SALES_TRANSACTION,
        ("sales", "transaction", "txn"),
        ("txn_id", "transaction_id", "sale_id"),
    ),
    EntityAliasRule(
        BusinessEntityType.INVOICE,
        ("invoice", "bill"),
        ("invoice_id", "invoice_no", "invoice_number"),
    ),
    EntityAliasRule(
        BusinessEntityType.PAYMENT,
        ("payment", "receipt", "settlement"),
        ("payment_id", "payment_ref"),
    ),
    EntityAliasRule(
        BusinessEntityType.ORDER,
        ("order", "orders"),
        ("order_id", "order_no", "order_number"),
    ),
    EntityAliasRule(
        BusinessEntityType.CUSTOMER,
        ("customer", "client", "buyer"),
        ("customer_id", "client_id", "cust_id"),
    ),
    EntityAliasRule(
        BusinessEntityType.PRODUCT,
        ("product", "sku", "item"),
        ("product_id", "sku", "item_id"),
    ),
    EntityAliasRule(
        BusinessEntityType.EMPLOYEE,
        ("employee", "workforce", "staff", "hr"),
        ("employee_id", "emp_id"),
    ),
    EntityAliasRule(
        BusinessEntityType.DEPARTMENT,
        ("department", "dept"),
        ("department_id", "dept_id"),
    ),
    EntityAliasRule(
        BusinessEntityType.SUPPLIER,
        ("supplier", "vendor"),
        ("supplier_id", "vendor_id"),
    ),
    EntityAliasRule(
        BusinessEntityType.WAREHOUSE,
        ("warehouse", "depot", "store"),
        ("warehouse_id", "store_id"),
    ),
    EntityAliasRule(
        BusinessEntityType.INVENTORY_ITEM,
        ("inventory", "stock"),
        ("sku", "product_id", "warehouse_id"),
    ),
    EntityAliasRule(
        BusinessEntityType.ACCOUNT,
        ("account", "gl", "ledger"),
        ("account_id", "account_code", "gl_code"),
    ),
    EntityAliasRule(
        BusinessEntityType.LOCATION,
        ("location", "geo", "region", "branch"),
        ("location_id", "branch_id"),
    ),
    EntityAliasRule(
        BusinessEntityType.DATE,
        ("date", "calendar"),
        ("date_key", "date"),
    ),
)


def _norm_key_cell(raw: Any, null_tokens: tuple[str, ...]) -> tuple[str | None, bool]:
    """Preserve leading zeros and return `(key_str_or_None, has_leading_zero)`."""
    if raw is None:
        return None, False
    text = str(raw).strip()
    if not text or is_null_token(text, null_tokens):
        return None, False
    return text, bool(_LEADING_ZERO_RE.fullmatch(text))


def identify_business_entity(
    dataset_name: str,
    columns: Sequence[str],
    *,
    rules: Sequence[EntityAliasRule] = DEFAULT_ENTITY_RULES,
) -> EntityIdentificationResult:
    """Identify candidate business entity strictly as an evidence-backed suggestion."""
    ds_tokens = set(normalise_column_name(dataset_name).split("_"))
    col_norms = {normalise_column_name(c) for c in columns}
    best_type = BusinessEntityType.UNKNOWN
    best_score = 0
    best_ev: list[str] = []

    for rule in rules:
        ev: list[str] = []
        score = 0
        ds_hits = sorted(ds_tokens & set(rule.dataset_name_tokens))
        if ds_hits:
            score += 2 * len(ds_hits)
            ev.append(f"dataset_name_tokens={ds_hits}")
        key_hits = sorted(col_norms & set(rule.key_column_tokens))
        if key_hits:
            score += 2 * len(key_hits)
            ev.append(f"key_columns={key_hits}")
        sup_hits = sorted(col_norms & set(rule.supporting_tokens))
        if sup_hits:
            score += len(sup_hits)
            ev.append(f"supporting_columns={sup_hits}")
        if score > best_score:
            best_score = score
            best_type = rule.entity_type
            best_ev = ev

    if best_score == 0:
        return EntityIdentificationResult(
            entity_type=BusinessEntityType.UNKNOWN,
            evidence=("no_matching_entity_tokens",),
            manual_confirmation_required=True,
        )
    return EntityIdentificationResult(
        entity_type=best_type,
        evidence=tuple(best_ev),
        manual_confirmation_required=True,  # Always confirm semantically.
    )


def evaluate_key_columns(
    rows: Sequence[Mapping[str, Any]],
    key_columns: tuple[str, ...],
    *,
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS,
    verified_by_owner: bool = False,
) -> KeyAnalysisResult:
    """Assess single or composite tuple key uniqueness, nulls & leading zeros."""
    if not key_columns:
        return KeyAnalysisResult(
            columns=(),
            is_composite=False,
            classification=KeyClassification.INVALID,
            total_rows=len(rows),
            null_key_rows=len(rows),
            distinct_non_null_keys=0,
            duplicate_key_rows=0,
            has_leading_zeros=False,
            evidence="empty_key_definition",
        )
    if rows:
        missing = [c for c in key_columns if c not in rows[0]]
        if missing:
            return KeyAnalysisResult(
                columns=key_columns,
                is_composite=len(key_columns) > 1,
                classification=KeyClassification.INVALID,
                total_rows=len(rows),
                null_key_rows=len(rows),
                distinct_non_null_keys=0,
                duplicate_key_rows=0,
                has_leading_zeros=False,
                evidence=f"missing_key_columns={missing}",
            )

    seen: set[tuple[str, ...]] = set()
    null_rows = 0
    dup_rows = 0
    leading_zero = False

    # Typed tuple keys eliminate concatenation collisions ('AB'+'1' vs 'A'+'B1').
    for row in rows:
        parts: list[str] = []
        has_null = False
        for col in key_columns:
            norm_val, lz = _norm_key_cell(row.get(col), null_tokens)
            if lz:
                leading_zero = True
            if norm_val is None:
                has_null = True
                break
            parts.append(norm_val)
        if has_null:
            null_rows += 1
            continue
        kt = tuple(parts)
        if kt in seen:
            dup_rows += 1
        else:
            seen.add(kt)

    total = len(rows)
    if total == 0:
        cls = KeyClassification.REVIEW_REQUIRED
        ev = "empty_dataset_cannot_verify_uniqueness"
    elif null_rows > 0:
        cls = KeyClassification.NULL_CONTAINING
        ev = f"null_key_rows={null_rows}, duplicate_key_rows={dup_rows}"
    elif dup_rows > 0:
        cls = KeyClassification.NON_UNIQUE
        ev = f"duplicate_key_rows={dup_rows}, distinct_keys={len(seen)}"
    elif verified_by_owner:
        cls = KeyClassification.VERIFIED_UNIQUE
        ev = f"all_{total}_rows_unique_owner_verified"
    else:
        cls = KeyClassification.CANDIDATE_UNIQUE
        ev = f"all_{total}_rows_unique_in_observed_dataset"

    return KeyAnalysisResult(
        columns=key_columns,
        is_composite=len(key_columns) > 1,
        classification=cls,
        total_rows=total,
        null_key_rows=null_rows,
        distinct_non_null_keys=len(seen),
        duplicate_key_rows=dup_rows,
        has_leading_zeros=leading_zero,
        evidence=ev,
    )


def analyse_candidate_keys(
    rows: Sequence[Mapping[str, Any]],
    columns: Sequence[str],
    *,
    max_composite_arity: int = 3,
    max_composite_candidates: int = 6,
    max_combinations_evaluated: int = 30,
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS,
) -> tuple[KeyAnalysisResult, ...]:
    """Evaluate single columns and bounded composite identifier combos (avoids O(2^C) blowup)."""
    results: list[KeyAnalysisResult] = []
    id_cols: list[str] = []

    for col in columns:
        res = evaluate_key_columns(rows, (col,), null_tokens=null_tokens)
        if column_name_hints_identifier(normalise_column_name(col)):
            results.append(res)
            id_cols.append(col)
        elif res.classification is KeyClassification.CANDIDATE_UNIQUE and len(rows) > 0:
            results.append(res)

    # Evaluate composite combinations strictly among non-unique identifier/date candidates.
    comp_pool = [
        c
        for c in columns
        if (
            c in id_cols
            or "date" in normalise_column_name(c)
            or "month" in normalise_column_name(c)
            or "period" in normalise_column_name(c)
            or "line" in normalise_column_name(c)
            or "warehouse" in normalise_column_name(c)
        )
    ][:max_composite_candidates]

    eval_count = 0
    for arity in range(2, max_composite_arity + 1):
        for combo in itertools.combinations(comp_pool, arity):
            if eval_count >= max_combinations_evaluated:
                break
            eval_count += 1
            res = evaluate_key_columns(rows, combo, null_tokens=null_tokens)
            if res.classification is KeyClassification.CANDIDATE_UNIQUE:
                results.append(res)
        if eval_count >= max_combinations_evaluated:
            break

    return tuple(results)


def validate_grain(
    rows: Sequence[Mapping[str, Any]],
    grain: GrainDeclaration,
    *,
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS,
) -> KeyAnalysisResult:
    """Validate declared dataset grain against actual records using composite tuple keys."""
    return evaluate_key_columns(
        rows,
        grain.key_columns,
        null_tokens=null_tokens,
        verified_by_owner=grain.is_confirmed,
    )

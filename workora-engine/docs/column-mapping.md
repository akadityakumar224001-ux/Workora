# Column Normalisation & Mapping Engine (Milestone E4)

## Column Normalisation (`schema/normalisation.py`)

- Applies NFKC Unicode normalisation, splits camelCase boundaries, preserves Unicode letters/marks/digits, collapses punctuation/whitespace/separators into `_`, and casefolds.
- Always stores **both** `original_name` and `normalised_name`.
- Duplicate normalised names and blank headers receive deterministic positional/numbered suffixes (`_2`, `_3`, ...) that skip already-reserved unique names so no existing column is stolen.

## Explainable Multi-Signal Mapping (`schema/mapping.py`)

Evaluation order:
1. `MANUAL_OVERRIDE` (explicitly configured or applied via `apply_manual_override()` with immutable `ManualOverrideRecord` audit trail).
2. `EXACT` match against canonical field name.
3. `NORMALISED` match against canonical field name.
4. `CONFIGURED_ALIAS` match against policy aliases.
5. `TOKEN_SIMILARITY` (Jaccard + `SequenceMatcher` blend) — **always `REVIEW_REQUIRED`**, never `AUTO_APPROVED`.
6. Optional `SEMANTIC_SIMILARITY` via pluggable `SemanticSimilarityProvider` Protocol (default `None`; zero external AI calls or dependencies) — **always `REVIEW_REQUIRED`**, never `AUTO_APPROVED`.

## Safety Controls

- **Three mapping outcomes:** `AUTO_APPROVED`, `REVIEW_REQUIRED`, `UNMAPPED`.
- **Two-pass conflict detection:** Strong matches (`MANUAL_OVERRIDE`, `EXACT`, `NORMALISED`, `CONFIGURED_ALIAS`) claim canonical fields first. Weak similarity candidates never hijack or conflict with strongly matched columns. Two strong matches targeting the same canonical field emit `MAPPING_CONFLICT` and downgrade both to `REVIEW_REQUIRED`.
- **Protected concept guards:** Opposing business concepts are blocked from silent similarity merging (`id` vs. `name`, `gross` vs. `net`, `invoice` vs. `payment`/`due`, `quantity` vs. `price`/`amount`, `account` vs. `transaction`/`reference`, `tax` vs. `subtotal`/`total`), plus any policy-defined `forbidden_conflicts`.
- **Type compatibility:** Incompatible inferred vs. expected types emit warnings and prevent auto-approval unless explicitly allowed by policy.
- **Unresolved required fields:** `MappingReport.can_auto_proceed` is `False` whenever any conflict, review item, or unmapped required field remains.
- **Cross-file safety:** `compare_multiple_schemas()` sets `compatible_for_consolidation = False` when type conflicts, incompatible schemas, review items, or unresolved required mappings exist.

## Configuration Example

See [config/mapping_policy.example.json](../config/mapping_policy.example.json) and validate strictly via `load_mapping_policy()`.

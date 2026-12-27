"""Conservative multi-document boundary detection and continuity segmentation (DEX-4)."""

from __future__ import annotations

import hashlib
import re
from typing import Final

from workora_engine.services.document_extraction.classifier import (
    LocalMlClassifier,
    classify_elements,
)
from workora_engine.services.document_extraction.dex4_models import (
    BoundaryDecisionKind,
    ClassificationResult,
    DerivedDocument,
    Dex4Config,
    DocumentBoundary,
    DocumentCategory,
    LayoutStatus,
    PageLayoutResult,
)
from workora_engine.services.document_extraction.layout_analysis import parse_page_sequence

_DOC_REF_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:invoice|inv|po|purchase\s+order|credit\s+note|cn|debit\s+note|dn|ref|statement)"
    r"\s*(?:no|number|#|ref|id)?[:.\s#-]+([A-Z0-9][A-Z0-9\-/]{2,24})\b",
    re.IGNORECASE,
)
_CONTINUATION_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:continued|cont\.?|page\s+[2-9]\d*|brought\s+forward|carried\s+forward)\b",
    re.IGNORECASE,
)
_ATTACHMENT_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:terms\s+and\s+conditions|appendix|attachment|schedule\s+[a-z0-9]|addendum)\b",
    re.IGNORECASE,
)
_STOP_WORDS: Final[frozenset[str]] = frozenset(
    {
        "the", "and", "for", "of", "to", "in", "on", "page", "date", "no", "number",
        "ltd", "inc", "llc", "corp", "pvt", "limited", "tax", "invoice", "credit",
        "debit", "note", "purchase", "order", "delivery", "receipt", "statement",
    }
)


def _extract_doc_ref_token(page: PageLayoutResult) -> str | None:
    """Extract structural reference token for boundary comparison ONLY (not business field!)."""
    top_limit = page.height_pt * 0.45
    for elem in page.elements:
        if elem.bbox.y0 <= top_limit:
            m = _DOC_REF_RE.search(elem.text)
            if m:
                return m.group(1).upper()
    return None


def _top_header_tokens(page: PageLayoutResult) -> set[str]:
    top_limit = page.height_pt * 0.25
    tokens: set[str] = set()
    for elem in page.elements:
        if elem.bbox.y0 <= top_limit:
            for word in re.findall(r"[A-Za-z0-9]{3,}", elem.text.lower()):
                if word not in _STOP_WORDS:
                    tokens.add(word)
    return tokens


def _has_strong_title(page: PageLayoutResult) -> bool:
    return any(e.signal_type == "TITLE" for e in page.classification.evidence)


def _is_blank_page(page: PageLayoutResult) -> bool:
    return len(page.elements) == 0


def _is_attachment_page(page: PageLayoutResult) -> bool:
    if page.classification.document_type is DocumentCategory.OTHER_BUSINESS_DOCUMENT:
        return any(_ATTACHMENT_RE.search(e.text) for e in page.elements)
    if page.classification.document_type is DocumentCategory.UNKNOWN:
        return any(_ATTACHMENT_RE.search(e.text) for e in page.elements)
    return False


def _deterministic_derived_id(
    source_sha256: str, page_numbers: tuple[int, ...], rules_v: str
) -> str:
    seed = f"{source_sha256}:{','.join(str(p) for p in page_numbers)}:{rules_v}"
    return f"ddoc_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:32]}"


def detect_boundaries_and_segment(
    *,
    source_file_id: str,
    source_document_id: str,
    source_sha256: str,
    pages: tuple[PageLayoutResult, ...],
    table_links: tuple[tuple[str, str], ...],
    config: Dex4Config,
    ml_classifier: LocalMlClassifier | None = None,
) -> tuple[tuple[DocumentBoundary, ...], tuple[DerivedDocument, ...], bool]:
    """Detect conservative document boundaries and build lineage-preserving `DerivedDocument`s."""
    if not pages:
        return (), (), False

    page_map = {p.page_number: p for p in pages}
    linked_targets = {pair[1] for pair in table_links}
    boundaries: list[DocumentBoundary] = []
    groups: list[tuple[list[PageLayoutResult], str, bool]] = []
    cur_group: list[PageLayoutResult] = [pages[0]]
    cur_reason = "Initial page of source document."
    cur_ambiguous = False

    for idx in range(len(pages) - 1):
        prev_p = pages[idx]
        next_p = pages[idx + 1]
        b_id = f"bnd_{prev_p.page_number}_{next_p.page_number}"

        prev_blank = _is_blank_page(prev_p)
        next_blank = _is_blank_page(next_p)
        if next_blank:
            boundaries.append(
                DocumentBoundary(
                    boundary_id=b_id,
                    before_page=prev_p.page_number,
                    after_page=next_p.page_number,
                    decision=BoundaryDecisionKind.BLANK_SEPARATOR,
                    evidence=("Following page is blank (potential separator).",),
                    review_required=False,
                )
            )
            cur_group.append(next_p)
            continue

        split_evidence: list[str] = []
        cont_evidence: list[str] = []
        alternatives: list[str] = []
        strong_split_anchor = False
        ref_or_cat_changed = False
        page_reset = False

        if prev_blank:
            split_evidence.append("Preceded by blank separator page.")
            strong_split_anchor = True

        prev_seq = parse_page_sequence(prev_p.detected_page_number_label)
        next_seq = parse_page_sequence(next_p.detected_page_number_label)
        if next_seq is not None and next_seq[0] == 1 and (prev_seq is None or prev_seq[0] >= 1):
            if prev_seq is not None:
                split_evidence.append(
                    f"Page numbering reset ({prev_seq[0]} -> 1)."
                )
                page_reset = True
            elif _has_strong_title(next_p):
                split_evidence.append("New page 1 marker with document title.")
                page_reset = True
        elif prev_seq is not None and next_seq is not None:
            if next_seq[0] == prev_seq[0] + 1:
                cont_evidence.append(f"Sequential page numbering ({prev_seq[0]} -> {next_seq[0]}).")
            elif next_seq[0] < prev_seq[0]:
                alternatives.append(
                    f"Non-monotonic page sequence ({prev_seq[0]} -> {next_seq[0]})."
                )

        prev_ref = _extract_doc_ref_token(prev_p)
        next_ref = _extract_doc_ref_token(next_p)
        if prev_ref and next_ref:
            if prev_ref != next_ref:
                split_evidence.append(f"Document reference changed ({prev_ref} -> {next_ref}).")
                ref_or_cat_changed = True
            else:
                cont_evidence.append(f"Matching document reference ({prev_ref}).")

        prev_cat = prev_p.classification.document_type
        next_cat = next_p.classification.document_type
        if (
            prev_cat is not DocumentCategory.UNKNOWN
            and next_cat is not DocumentCategory.UNKNOWN
            and prev_cat != next_cat
            and _has_strong_title(next_p)
        ):
            split_evidence.append(
                f"Document category changed ({prev_cat.value} -> {next_cat.value})."
            )
            ref_or_cat_changed = True

        prev_tok = _top_header_tokens(prev_p)
        next_tok = _top_header_tokens(next_p)
        if prev_tok and next_tok and _has_strong_title(next_p):
            inter = len(prev_tok & next_tok)
            union = len(prev_tok | next_tok)
            jaccard = inter / union if union else 1.0
            if jaccard < 0.25 and not cont_evidence:
                split_evidence.append(
                    f"Top header/vendor wording changed significantly (similarity={jaccard:.2f})."
                )
            elif jaccard >= 0.50 and not (ref_or_cat_changed and (page_reset or strong_split_anchor)):  # noqa: E501
                cont_evidence.append(
                    f"Consistent top header/vendor wording (similarity={jaccard:.2f})."
                )

        if any(t.table_id in linked_targets for t in next_p.tables):
            cont_evidence.append("Multi-page table continues from previous page.")

        if any(_CONTINUATION_RE.search(e.text) for e in next_p.elements):
            cont_evidence.append("Explicit continuation indicator wording detected.")

        # Conservative decision rules: split on strong combined evidence (incl. same-vendor pairs
        # with distinct reference/category + page reset or blank separator).
        if (len(split_evidence) >= 2 and not cont_evidence) or (
            ref_or_cat_changed and (page_reset or strong_split_anchor) and not alternatives
        ):
            decision = BoundaryDecisionKind.SPLIT_HIGH_EVIDENCE
            review = False
            boundaries.append(
                DocumentBoundary(
                    boundary_id=b_id,
                    before_page=prev_p.page_number,
                    after_page=next_p.page_number,
                    decision=decision,
                    evidence=tuple(split_evidence),
                    review_required=review,
                )
            )
            groups.append((cur_group, cur_reason, cur_ambiguous))
            cur_group = [next_p]
            cur_reason = "; ".join(split_evidence)
            cur_ambiguous = False
        elif (
            (split_evidence and cont_evidence)
            or (len(split_evidence) == 1 and not cont_evidence)
            or alternatives
        ):
            decision = BoundaryDecisionKind.AMBIGUOUS_REVIEW_REQUIRED
            boundaries.append(
                DocumentBoundary(
                    boundary_id=b_id,
                    before_page=prev_p.page_number,
                    after_page=next_p.page_number,
                    decision=decision,
                    evidence=tuple([*split_evidence, *cont_evidence]),
                    alternative_candidates=tuple(
                        alternatives or [f"Potential split before page {next_p.page_number}"]
                    ),
                    review_required=True,
                )
            )
            cur_group.append(next_p)
            cur_ambiguous = True
        else:
            decision = BoundaryDecisionKind.CONTINUATION
            boundaries.append(
                DocumentBoundary(
                    boundary_id=b_id,
                    before_page=prev_p.page_number,
                    after_page=next_p.page_number,
                    decision=decision,
                    evidence=tuple(cont_evidence or ["No split signals; kept with prior page."]),
                    review_required=False,
                )
            )
            cur_group.append(next_p)

    groups.append((cur_group, cur_reason, cur_ambiguous))

    derived_docs: list[DerivedDocument] = []
    for grp_pages, reason, grp_ambiguous in groups:
        # Exclude pure trailing blank separator pages from content classification while keeping ref.
        non_blank = [p for p in grp_pages if not _is_blank_page(p)] or grp_pages
        pnums = tuple(p.page_number for p in grp_pages)
        all_elems = [el for p in non_blank for el in p.elements]
        p_heights = {p.page_number: p.height_pt for p in non_blank}
        cls_res: ClassificationResult = classify_elements(
            all_elems,
            page_heights=p_heights,
            config=config,
            ml_classifier=ml_classifier,
        )
        grp_tables = tuple(t for p in grp_pages for t in p.tables)
        grp_table_ids = {t.table_id for t in grp_tables}
        grp_links = tuple(
            pair for pair in table_links if pair[0] in grp_table_ids or pair[1] in grp_table_ids
        )
        grp_errors = tuple(e for p in grp_pages for e in p.errors)
        grp_warnings = list(dict.fromkeys(w for p in grp_pages for w in p.warnings))
        statuses = {p.layout_status for p in grp_pages}
        if LayoutStatus.FAILED in statuses and len(grp_pages) == 1:
            l_status = LayoutStatus.FAILED
        elif LayoutStatus.FAILED in statuses or LayoutStatus.PARTIAL in statuses:
            l_status = LayoutStatus.PARTIAL
        elif LayoutStatus.REVIEW_REQUIRED in statuses or grp_ambiguous:
            l_status = LayoutStatus.REVIEW_REQUIRED
        elif LayoutStatus.ANALYSED_WITH_WARNINGS in statuses:
            l_status = LayoutStatus.ANALYSED_WITH_WARNINGS
        else:
            l_status = LayoutStatus.ANALYSED

        is_attachment = all(_is_attachment_page(p) for p in non_blank) and len(groups) > 1
        review_req = (
            grp_ambiguous
            or cls_res.status.value in {"REVIEW_REQUIRED", "UNKNOWN"}
            or l_status in {LayoutStatus.REVIEW_REQUIRED, LayoutStatus.PARTIAL, LayoutStatus.FAILED}
        )
        if grp_ambiguous:
            grp_warnings.append("Document boundary ambiguous; original page grouping retained.")

        derived_docs.append(
            DerivedDocument(
                derived_document_id=_deterministic_derived_id(
                    source_sha256, pnums, config.rules_version
                ),
                source_file_id=source_file_id,
                source_document_id=source_document_id,
                source_sha256=source_sha256,
                page_numbers=pnums,
                classification=cls_res,
                layout_status=l_status,
                tables=grp_tables,
                table_continuations=grp_links,
                is_attachment_candidate=is_attachment,
                review_required=review_req,
                lineage_reason=reason,
                warnings=tuple(dict.fromkeys(grp_warnings)),
                errors=grp_errors,
            )
        )

    del page_map
    distinct_cats = {
        d.classification.document_type
        for d in derived_docs
        if d.classification.document_type is not DocumentCategory.UNKNOWN
    }
    is_mixed_bundle = len(derived_docs) > 1 and len(distinct_cats) > 1
    return tuple(boundaries), tuple(derived_docs), is_mixed_bundle

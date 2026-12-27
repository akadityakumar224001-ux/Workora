# DEX-2 — Baseline Assessment (PDF Parsing & Native Text Extraction)

**Date:** 2026-12-27  
**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION`  
**Milestone:** DEX-2 (PDF Parsing & Native Text Extraction)  
**Scope:** Verify DEX-1 implementation, shared core infrastructure, and installed PDF libraries prior to implementing DEX-2.

---

## 1. Verified DEX-1 & Shared Core Capabilities

| Capability | Status | Verified Location | Notes |
|---|---|---|---|
| Existing test suite | **Pass** | `pytest -q` → `194 passed in 10.10s` | Includes 13 DEX-1 tests and 181 E1–E11 shared core tests |
| PDF validation | **Verified** | `services/document_extraction/validators.py` | Header, `%%EOF`, xref, objects, `/Encrypt`, active content, page cap |
| Secure document storage | **Verified** | `storage/local.py`, `ingestion.py` | `0o700` dirs / `0o600` files, atomic `os.link()` no-overwrite `<doc_id>.bin` |
| SHA-256 verification | **Verified** | `ingestion.py`, `metadata_store.py` | Streaming SHA-256 stored on `DocumentMetadata` & checked vs `expected_sha256` |
| Document metadata & audit | **Verified** | `metadata_store.py` | Atomic JSON persistence; `to_public_dict()` hides storage keys |
| Resource limits | **Verified** | `DocumentIngestionConfig`, `config.py` | Conservative limits, strict JSON loader |
| Quarantine handling | **Verified** | `quarantine/<job_id>/<doc_id>.bin` | Rejected/active/encrypted docs quarantined, `eligible_for_processing=False` |
| Bulk ingestion | **Verified** | `ingestion.py:ingest_documents` | Bounded concurrency, partial acceptance, `cancel_event` |
| Checkpointing pattern | **Verified** | `processing/checkpoints.py` | `CheckpointManager` ties strictly to E8 `StageId`s; DEX-2 reuses `canonical_sha256` + `storage.save_intermediate` for page-level checkpoints without mutating E8 `StageId` |

## 2. Environment PDF Library Check (Verified)

Checked locally prior to writing code (`Python 3.14.2`):
- `pypdf`: **not installed**
- `pdfplumber`: **not installed**
- `pdfminer`: **not installed**
- `pypdfium2`: **not installed**
- `fitz` (PyMuPDF): **not installed**
- `PIL` (Pillow): **not installed**
- `pydantic`: **not installed**
- `defusedxml`: importable in host env (undeclared in `pyproject.toml`, unused in DEX-2)

## 3. Technology Selection Decision (Offline Zero-Dependency Environment)

Because no third-party PDF library (`pypdf`, `pdfplumber`, `pypdfium2`) is installed in this offline environment:
1. Build **library-agnostic protocols** (`PdfDocumentLoader`, `PdfDocumentHandle`, `TableExtractor`) in `extraction_interfaces.py` matching `DEX0_ARCHITECTURE.md` so approved `pdfplumber` / `pypdf` adapters can drop in later without changing downstream DEX-3/4/5 contracts.
2. Implement a **pure-stdlib native PDF content-stream parser (`StdlibPdfDocumentLoader`)** with:
   - Bounded decompression (`zlib.decompressobj().decompress(..., max_length=cap + 1)`) — never unrestricted `zlib.decompress`.
   - Classic `xref` table + fallback regex object offset index (compressed `/ObjStm` object streams and `/Type /XRef` streams remain deferred to approved `pypdf` / `pdfplumber`).
   - `/Pages` tree recursion with cycle guard and depth limit.
   - Font `/ToUnicode` CMap (`bfchar` / `bfrange`), `WinAnsiEncoding`, literal & hex strings, `CID`/`Identity-H` missing-CMap detection.
   - Content-stream state machine (`q`/`Q`/`cm`, `BT`/`ET`/`Tm`/`Td`/`TD`/`T*`/`Tf`/`Tj`/`TJ`/`'`/`"`, `Do` image/form XObjects, ruling lines `m`/`l`/`re`).
   - Strict encryption refusal (`PDF_ENCRYPTED`) and zero script/action execution.
3. Keep the data model consistent with the repository's existing **frozen stdlib `@dataclass`** convention (`dependencies = []`; no `pydantic` installed).

## 4. Defects Found in DEX-1 Blocking DEX-2

**None.** No changes are needed to DEX-1 ingestion, storage, quarantine, or metadata logic to integrate DEX-2.

## 5. Honest Deferred Dependencies

Before production use on arbitrary real-world vendor PDFs, approve and plug in `pypdf` / `pdfplumber` adapters implementing `PdfDocumentLoader` (to cover complex CFF/Type3 glyph metrics, cross-reference streams `/Type /XRef`, ligature tables, and complex PDF structures outside stdlib parsing scope).

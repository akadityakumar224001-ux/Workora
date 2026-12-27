# File Ingestion & Validation (Milestone E3)

The `workora_engine.ingestion` package provides a reusable, CLI-independent subsystem for untrusted CSV, XLSX, and XLSM file ingestion and validation.

## Capabilities

- **Content-based detection** (`detector.py`): Inspects magic bytes, OLE2 encryption markers (`EncryptionInfo`/`EncryptedPackage`), ZIP structure, `[Content_Types].xml`, `xl/vbaProject.bin`, BOMs, and binary NUL bytes. Rejects spoofed extensions (e.g., PDF/ELF/PE/script disguised as `.csv`/`.xlsx`, or `.xlsm` disguised as `.xlsx`).
- **Streaming SHA-256 hashing & staging** (`hashing.py`, `storage/local.py`): Copies untrusted inputs into isolated `0o700` directories (`0o600` files) using generated internal names (`inputs/<job_id>/<file_id>.bin`) with atomic replace and live byte-cap enforcement.
- **CSV inspection & chunked reading** (`readers/csv_reader.py`): Detects BOMs and encodings (`utf-8-sig`, `utf-8`, configurable `cp1252`/`latin-1` fallbacks with warning), quote-aware delimiters (`,`, `;`, `\t`, `|`), quoted/multiline fields, empty rows, missing/blank/duplicate headers, inconsistent row widths, and malformed quoting (`strict=True`). Exposes `iter_csv_chunks()` for streaming downstream stages.
- **Hardened Excel inspection** (`readers/excel_reader.py`, `xml_safety.py`): Parses XLSX and XLSM via stdlib `zipfile` + `xml.etree.ElementTree.iterparse` behind archive-bomb, symlink, path-traversal, nested-archive, encrypted-member, and DTD/ENTITY rejection guards. Reports worksheet visibility (`visible`/`hidden`/`veryHidden`), empty sheets, headers, merged cells, and formula cells (explicitly flagging uncached and potentially stale cached formula values). Macros (`xl/vbaProject.bin`) are **never** read or executed.
- **7-category validation model** (`models.py`, `validators.py`): Emits `ValidationResult` records across `FILE`, `FORMAT`, `STRUCTURE`, `HEADER`, `WORKSHEET`, `ENCODING`, and `RESOURCE_LIMIT` with severities `INFO`, `WARNING`, `ERROR`, `CRITICAL`.
- **Duplicate detection & partial-failure isolation** (`service.py`): Flags duplicate SHA-256 digests within a batch (or against `existing_hashes`), cleans up staged copies for rejected files immediately, and keeps accepted files eligible.

## Python API Example

```python
from pathlib import Path
from workora_engine.core.config import load_limits_config
from workora_engine.ingestion import IngestionOptions, ingest_files
from workora_engine.storage import LocalStorageBackend

limits = load_limits_config(Path("config/limits.json"))
storage = LocalStorageBackend(Path("./workspace/store"))
result = ingest_files(
    [Path("sales.csv"), Path("summary.xlsx")],
    limits=limits,
    options=IngestionOptions(excel_allow_xlsm=True),
    storage=storage,
)
print(result.to_summary_dict(include_diagnostics=False))
```

Passing a persistent `LocalStorageBackend` (or `workspace_dir=...`) retains staged accepted files at each file's `storage_key`. When neither is passed, an ephemeral temp directory is created and automatically deleted before `ingest_files()` returns.

## CLI Example

```bash
PYTHONPATH=src python3 -m workora_engine ingest \
  --engine config/engine.json \
  --limits config/limits.json \
  --workspace ./workspace/store \
  sales.csv summary.xlsx
```

Exit code is `0` when all submitted files are accepted (`ELIGIBLE` or `ELIGIBLE_WITH_WARNINGS`), and `1` when any file is rejected or configuration validation fails.

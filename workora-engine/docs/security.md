# Security Controls & Limitations

## Implemented Controls (Foundations + Milestone E3)

- **Untrusted input isolation:** Every accepted file is streamed to a generated internal key (`inputs/<job_id>/<file_id>.bin`) inside `0o700` directories with `0o600` file permissions. Original filenames are sanitised separately and never used as filesystem paths.
- **Path traversal & symlink defense:** Rejects `..` segments, NUL bytes, control characters, backslashes, Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1–9`, `LPT1–9`), symlink input files (by default), symlink storage roots, and symlinks inside ZIP archives.
- **Content-signature validation:** Detects OLE2 encrypted OOXML, legacy binary `.xls`, PDF, ELF, PE/MZ (binary header check), Mach-O, shell scripts (`#!`), SQLite, images, compressed archives, ZIP/OOXML content types, and disguised `.xlsm` files carrying `xl/vbaProject.bin`.
- **Archive & XML hardening:** Validates central directory entry count, declared and **actual streamed** decompressed size, per-entry compression ratio, encrypted ZIP flags, duplicate member names, nested archive extensions, and scans across read-chunk boundaries for `<!DOCTYPE`, `<!ENTITY`, `<!ELEMENT`, `<!ATTLIST` (including null-interleaved UTF-16 variants).
- **No macro or script execution:** `xl/vbaProject.bin` is never opened, parsed, or executed. No `eval()`, `exec()`, `pickle`, or shell invocation is performed on input data.
- **Log & error hygiene:** Secret keys/tokens redacted recursively; customer-safe validation messages omit technical diagnostics and stack traces.

## Known Limitations & Pre-Production Gates

1. **No malware scanning yet:** Real customer files MUST NOT be processed until an actual malware scanner (e.g., ClamAV or managed cloud scanning) is integrated in front of `ingest_files()` (quarantine → scan → validate → accept) prior to Milestone E11.
2. **XML parser note:** Currently uses CPython 3.14 stdlib `xml.etree.ElementTree` (expat) guarded by `ingestion/xml_safety.py` raw-byte DTD/ENTITY rejection and bounded streaming, because `defusedxml` is not yet installed in the shared runtime/test environment. Adopting `defusedxml` (and optionally `openpyxl` for advanced workbook fidelity/writing) is planned once dependencies are approved and locked.
3. **OLE2 encryption detection is heuristic:** Scans the first 256 KiB of OLE2 headers for UTF-16LE `EncryptionInfo`/`EncryptedPackage` markers. Unusual encrypted layouts could be classified as `INVALID_FILE_SIGNATURE` / `UNSUPPORTED_FORMAT` rather than `PASSWORD_PROTECTED_FILE`.
4. **No spreadsheet formula recalculation:** Formula cells are flagged as potentially stale; values are not recomputed.
5. **Local references only:** `LocalStorageBackend.generate_reference()` returns an opaque `local://` identifier, not a signed short-lived download URL.
6. **No `pip-audit` run yet:** Zero third-party runtime dependencies exist today; enable `pip-audit` before adding external packages.

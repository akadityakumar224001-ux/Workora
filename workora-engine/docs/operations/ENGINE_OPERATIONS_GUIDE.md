# Workora Core Engine — Operations Guide

Quick-start operational reference for the Workora Core Engine (`workora-engine`). Detailed incident procedures live in [E10_OPERATIONAL_RUNBOOK.md](E10_OPERATIONAL_RUNBOOK.md).

## 1. Environment & Execution

- Requires Python `3.12+` (zero runtime dependencies; stdlib only).
- From `/workspaces/Workora/workora-engine`:
  - `PYTHONPATH=src python3 -m workora_engine --help` — list all 16 subcommands.
  - `PYTHONPATH=src python3 -m workora_engine version` — print engine/schema version JSON.
  - `PYTHONPATH=src python3 -m workora_engine validate-config --engine config/engine.json --limits config/limits.json`
  - `PYTHONPATH=src python3 -m workora_engine run-pipeline ...` — full E1–E7 8-stage pipeline.
  - `PYTHONPATH=src python3 -m workora_engine package-delivery ...` — build & verify E9 delivery bundle.
  - `PYTHONPATH=src python3 -m workora_engine verify-package <path>` — independently verify directory or ZIP.
  - `PYTHONPATH=src python3 -m workora_engine diagnose --workspace <ws> --engine config/engine.json --limits config/limits.json`
  - `PYTHONPATH=src python3 -m workora_engine recover-scan --workspace <ws>`
  - `PYTHONPATH=src python3 -m workora_engine cleanup-orphans --workspace <ws>` (add `--apply` after reviewing dry-run)
  - `PYTHONPATH=src python3 -m workora_engine backup-metadata --workspace <ws> --backup-dir <bkp>`
  - `PYTHONPATH=src python3 -m workora_engine restore-metadata --backup <bkp_dir> --workspace <ws>`

## 2. Workspace Layout

```text
<workspace>/
  inputs/<job_id>/<file_id>.bin            # Staged immutable inputs (0700/0600)
  tmp/<job_id>/<exec_id>/                  # Isolated execution staging & checkpoints
  outputs/<job_id>/<exec_id>/              # consolidation/, deduplication/, reconciliation/, quality/, pipeline/
  metadata/{jobs,transitions}/             # LocalMetadataStore atomic JSON records
  registry/{artifacts,packages,audit}/     # ArtifactRegistry atomic JSON records & audit log
  deliveries/<job_id>/<pkg_id>/v<N>/       # Immutable published WORKORA_DELIVERY/ + .zip
```

## 3. Standard Release Verification

```bash
cd /workspaces/Workora/workora-engine
pytest -q && mypy --config-file pyproject.toml && flake8 --max-line-length=100 src tests
```

## 4. Safety Rules
- Never place real customer data in tests, `config/`, or Git.
- Never bypass `verify-package` or ignore `CRITICAL` quality findings (`QualityStatus.FAIL`).
- Always run `cleanup-orphans` in dry-run mode before passing `--apply`.
- Never manually edit checksums or manifests to force recovery.

"""Unit tests for Milestone E9 discovery, packaging, manifest, verification, and security."""

from __future__ import annotations

import json
import stat
import zipfile
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.delivery import (
    DeliveryPackageConfig,
    DeliveryReason,
    PackageFormat,
    discover_and_validate_outputs,
    load_delivery_config,
    stage_delivery_package,
    verify_delivery_package,
)
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.storage import LocalStorageBackend

_ROOT = Path(__file__).resolve().parents[2]


def _seed_file(store: LocalStorageBackend, rel: str, content: bytes) -> dict[str, object]:
    target = store.root_dir / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    sha, size = compute_sha256_file(target)
    return {
        "artifact_id": target.stem,
        "storage_key": rel,
        "format": target.suffix.lstrip("."),
        "size_bytes": size,
        "sha256": sha,
        "record_count": 1 if target.suffix == ".csv" else None,
    }


def test_discovery_validation_rejects_bad_and_missing_required(tmp_path: Path) -> None:
    store = LocalStorageBackend(tmp_path / "ws")
    good = _seed_file(store, "outputs/j1/e1/consolidation/consolidated.csv", b"a,b\n1,2\n")
    good["artifact_id"] = "consolidated_csv"
    empty = _seed_file(store, "outputs/j1/e1/consolidation/empty.csv", b"")
    bad_ext = _seed_file(store, "outputs/j1/e1/consolidation/evil.sh", b"echo hi")
    bad_json = _seed_file(store, "outputs/j1/e1/quality/bad.json", b"{broken")
    bad_xlsx = _seed_file(store, "outputs/j1/e1/consolidation/fake.xlsx", b"not-a-zip")
    hidden = _seed_file(store, "outputs/j1/e1/.secret.csv", b"a\n1\n")
    tampered = _seed_file(store, "outputs/j1/e1/quality/overall_quality_summary.json", b"{}")
    tampered["sha256"] = "0" * 64

    # Collision check: two files mapping to same filename inside 01_PRIMARY_OUTPUTS.
    dup1 = _seed_file(store, "outputs/j1/e1/a/data.csv", b"x\n1\n")
    dup1["artifact_id"] = "consolidated_csv"
    dup2 = _seed_file(store, "outputs/j1/e1/b/data.csv", b"x\n2\n")
    dup2["artifact_id"] = "consolidated_data"

    disc, issues = discover_and_validate_outputs(
        job_id="job_1",
        execution_id="exec_1",
        output_entries=[good, empty, bad_ext, bad_json, bad_xlsx, hidden, tampered, dup1, dup2],
        storage=store,
        config=DeliveryPackageConfig(),
        package_version="v1",
    )
    paths = [d.package_relative_path for d in disc]
    assert len(paths) == len(set(paths))  # collision resolved cleanly!
    codes = {i.error_code for i in issues}
    assert ErrorCode.EMPTY_FILE.value in codes
    assert ErrorCode.UNSUPPORTED_FORMAT.value in codes
    assert ErrorCode.CORRUPTED_FILE.value in codes
    assert ErrorCode.OUTPUT_VALIDATION_ERROR.value in codes
    assert any(i.severity == "CRITICAL" and "QUALITY_REPORT" in i.artifact_name for i in issues)


def test_package_creation_verification_tamper_and_unsafe_zip(tmp_path: Path) -> None:
    store = LocalStorageBackend(tmp_path / "ws")
    c_ent = _seed_file(store, "outputs/j1/e1/consolidation/consolidated.csv", b"id,amt\n1,10.00\n")
    c_ent["artifact_id"] = "consolidated_csv"
    q_ent = _seed_file(
        store,
        "outputs/j1/e1/quality/overall_quality_summary.json",
        json.dumps({"quality_status": "PASS", "overall_score": 100.0}).encode("utf-8"),
    )
    q_ent["artifact_id"] = "overall_quality_summary"

    cfg = DeliveryPackageConfig(format=PackageFormat.BOTH)
    disc, issues = discover_and_validate_outputs(
        job_id="job_1",
        execution_id="exec_1",
        output_entries=[c_ent, q_ent],
        storage=store,
        config=cfg,
        package_version="v1",
    )
    assert not issues

    s1 = tmp_path / "stage1"
    s2 = tmp_path / "stage2"
    pkg_dir, zip_path, man, man_sha, zip_sha, _sz = stage_delivery_package(
        staging_dir=s1,
        config=cfg,
        package_id="pkg_test",
        package_version="v1",
        version_number=1,
        job_id="job_1",
        execution_id="exec_1",
        execution_status="COMPLETED",
        pipeline_version="0.8.0",
        config_fingerprint="f" * 64,
        delivery_reason=DeliveryReason.ORIGINAL_EXECUTION,
        parent_package_id=None,
        discovered=disc,
        storage=store,
        quality_summary={"quality_status": "PASS", "overall_score": 100.0},
        exception_summary={},
        warnings=(),
        validation_results={"status": "PASSED"},
        build_zip=True,
    )
    assert zip_path is not None and zip_sha is not None
    assert verify_delivery_package(pkg_dir, expected_manifest_sha256=man_sha).valid is True
    assert verify_delivery_package(zip_path, expected_manifest_sha256=man_sha).valid is True

    # Deterministic content_tree_sha256 across rebuilds.
    _d2, _z2, man2, _m2, _zh2, _s2 = stage_delivery_package(
        staging_dir=s2,
        config=cfg,
        package_id="pkg_test",
        package_version="v1",
        version_number=1,
        job_id="job_1",
        execution_id="exec_1",
        execution_status="COMPLETED",
        pipeline_version="0.8.0",
        config_fingerprint="f" * 64,
        delivery_reason=DeliveryReason.ORIGINAL_EXECUTION,
        parent_package_id=None,
        discovered=disc,
        storage=store,
        quality_summary={"quality_status": "PASS", "overall_score": 100.0},
        exception_summary={},
        warnings=(),
        validation_results={"status": "PASSED"},
        build_zip=True,
    )
    assert man2.content_tree_sha256 == man.content_tree_sha256

    # Unexpected file -> invalid.
    extra = pkg_dir / "surprise.txt"
    extra.write_text("hi", encoding="utf-8")
    unexp = verify_delivery_package(pkg_dir)
    assert unexp.valid is False and "surprise.txt" in unexp.unexpected_files
    extra.unlink()

    # Checksum mismatch -> invalid.
    csv_file = pkg_dir / "01_PRIMARY_OUTPUTS" / "consolidated.csv"
    csv_file.write_bytes(b"TAMPERED")
    bad_chk = verify_delivery_package(pkg_dir)
    assert (
        bad_chk.valid is False
        and "01_PRIMARY_OUTPUTS/consolidated.csv" in bad_chk.checksum_mismatches
    )

    # Missing file -> invalid.
    csv_file.unlink()
    miss = verify_delivery_package(pkg_dir)
    assert miss.valid is False and "01_PRIMARY_OUTPUTS/consolidated.csv" in miss.missing_files

    # Unsafe ZIP entries (traversal + symlink + dotfile) -> invalid.
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", "boom")
        zf.writestr("WORKORA_DELIVERY/.hidden", "x")
        sym = zipfile.ZipInfo("WORKORA_DELIVERY/link.txt")
        sym.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(sym, "/etc/passwd")
        zf.writestr(
            "WORKORA_DELIVERY/DELIVERY_MANIFEST.json",
            json.dumps({"package_id": "x", "artifacts": [], "content_tree_sha256": "0" * 64}),
        )
    evil_res = verify_delivery_package(evil_zip)
    assert evil_res.valid is False
    assert len(evil_res.unsafe_entries) >= 3


def test_load_delivery_config_and_reject_invalid(tmp_path: Path) -> None:
    cfg = load_delivery_config(_ROOT / "config" / "delivery.example.json")
    assert cfg.package_root_name == "WORKORA_DELIVERY"
    assert cfg.format is PackageFormat.BOTH

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"unknown_key": 1}), encoding="utf-8")
    with pytest.raises(ProcessingError) as exc_info:
        load_delivery_config(bad)
    assert exc_info.value.code is ErrorCode.CONFIGURATION_ERROR

    bad_bool = tmp_path / "bad_bool.json"
    bad_bool.write_text(json.dumps({"include_audit_info": "yes"}), encoding="utf-8")
    with pytest.raises(ProcessingError):
        load_delivery_config(bad_bool)

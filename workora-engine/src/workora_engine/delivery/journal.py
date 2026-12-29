"""Tenant-scoped, checksummed delivery journal persistence."""

from __future__ import annotations

import json
import os
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, InfrastructureError, SecurityError
from workora_engine.core.models import canonical_sha256
from workora_engine.core.security import validate_identifier


class DeliveryState(StrEnum):
    """Durable publication states stored in a tenant-owned journal."""

    PREPARING = "PREPARING"
    STAGED = "STAGED"
    PUBLISHING = "PUBLISHING"
    FILES_PUBLISHED = "FILES_PUBLISHED"
    REGISTERING_METADATA = "REGISTERING_METADATA"
    COMPLETED = "COMPLETED"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


_TRANSITIONS: dict[DeliveryState, frozenset[DeliveryState]] = {
    DeliveryState.PREPARING: frozenset({DeliveryState.STAGED, DeliveryState.RECOVERY_REQUIRED}),
    DeliveryState.STAGED: frozenset({DeliveryState.PUBLISHING, DeliveryState.RECOVERY_REQUIRED}),
    DeliveryState.PUBLISHING: frozenset(
        {DeliveryState.FILES_PUBLISHED, DeliveryState.RECOVERY_REQUIRED}
    ),
    DeliveryState.FILES_PUBLISHED: frozenset(
        {DeliveryState.REGISTERING_METADATA, DeliveryState.RECOVERY_REQUIRED}
    ),
    DeliveryState.REGISTERING_METADATA: frozenset(
        {DeliveryState.COMPLETED, DeliveryState.RECOVERY_REQUIRED}
    ),
    DeliveryState.COMPLETED: frozenset({DeliveryState.RECOVERY_REQUIRED}),
    DeliveryState.RECOVERY_REQUIRED: frozenset(),
}


def transition(journal: dict[str, Any], state: DeliveryState) -> dict[str, Any]:
    """Return a journal with a validated next state."""
    current = DeliveryState(str(journal["state"]))
    if state not in _TRANSITIONS[current]:
        raise ValueError(f"Invalid delivery state transition: {current} -> {state}")
    updated = dict(journal)
    updated["state"] = state.value
    return updated


def _journal_path(root: Path, tenant_id: str, delivery_id: str) -> Path:
    tenant = validate_identifier(tenant_id, label="tenant_id")
    delivery = validate_identifier(delivery_id, label="delivery_id")
    return root / "delivery_journal" / tenant / f"{delivery}.json"


def _seal(payload: dict[str, Any]) -> dict[str, Any]:
    sealed = dict(payload)
    sealed.pop("journal_sha256", None)
    sealed["journal_sha256"] = canonical_sha256(sealed)
    return sealed


def _validate(root: Path, tenant_id: str, delivery_id: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("journal root is not an object")
    if payload.get("schema_version") != 1:
        raise ValueError("unsupported journal schema")
    if payload.get("tenant_id") != tenant_id or payload.get("delivery_id") != delivery_id:
        raise SecurityError(
            "Delivery journal ownership does not match the verified tenant context.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    state = DeliveryState(str(payload.get("state")))
    if payload.get("journal_sha256") != _seal(payload).get("journal_sha256"):
        raise ValueError("journal integrity check failed")
    for field in ("job_id", "execution_id"):
        validate_identifier(str(payload.get(field, "")), label=field)
    expected_stage = (
        f"tmp/{payload['job_id']}/{payload['execution_id']}/delivery_staging/{delivery_id}"
    )
    expected_destination = (
        f"deliveries/{payload['job_id']}/{delivery_id}/{payload['package_version']}"
    )
    if (
        payload.get("stage_dir") != expected_stage
        or payload.get("destination_dir") != expected_destination
    ):
        raise ValueError("journal root paths do not match delivery ownership")
    if state is not DeliveryState.PREPARING:
        if not isinstance(payload.get("targets"), list):
            raise ValueError("journal target list is invalid")
        for item in payload["targets"]:
            if not isinstance(item, dict):
                raise ValueError("journal target entry is invalid")
            source = str(item.get("source", ""))
            destination = str(item.get("destination", ""))
            if not source.startswith(expected_stage + "/"):
                raise ValueError("journal source escapes delivery staging")
            if not destination.startswith(expected_destination + "/"):
                raise ValueError("journal destination escapes delivery root")
            if state in {
                DeliveryState.FILES_PUBLISHED,
                DeliveryState.REGISTERING_METADATA,
                DeliveryState.COMPLETED,
            }:
                for field in ("device", "inode"):
                    value = item.get(field)
                    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                        raise ValueError("published target identity is missing or invalid")
    return payload


def write_journal(root: Path, tenant_id: str, payload: dict[str, Any]) -> Path:
    """Atomically persist a checksummed journal under the verified tenant partition."""
    delivery_id = str(payload.get("delivery_id", ""))
    target = _journal_path(root, tenant_id, delivery_id)
    if target.parent.is_symlink() or target.parent.parent.is_symlink():
        raise SecurityError(
            "Delivery journal directory must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    if target.is_symlink():
        raise SecurityError(
            "Delivery journal must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    sealed = _seal(payload)
    encoded = json.dumps(sealed, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".journal_", delete=False
        ) as fh:
            temp_path = Path(fh.name)
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, target)
        temp_path = None
        if os.name != "nt":
            for directory in (target.parent.parent, target.parent):
                dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
    except OSError as exc:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise InfrastructureError(
            f"Failed to persist delivery journal ({type(exc).__name__}).",
            code=ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    return target


def read_journal(root: Path, tenant_id: str, delivery_id: str) -> dict[str, Any]:
    """Read and validate one journal without following a journal symlink."""
    target = _journal_path(root, tenant_id, delivery_id)
    if target.parent.is_symlink() or target.parent.parent.is_symlink() or target.is_symlink():
        raise SecurityError(
            "Delivery journal must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    raw = json.loads(target.read_text(encoding="utf-8"))
    return _validate(root, tenant_id, delivery_id, raw)


def list_journals(root: Path, tenant_id: str) -> tuple[dict[str, Any], ...]:
    """List only the verified tenant's journal files; malformed entries fail closed."""
    tenant = validate_identifier(tenant_id, label="tenant_id")
    directory = root / "delivery_journal" / tenant
    if directory.is_symlink() or directory.parent.is_symlink():
        raise SecurityError(
            "Delivery journal directory must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    if not directory.exists():
        return ()
    results: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink():
            raise SecurityError(
                "Delivery journal must not be a symlink.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            )
        results.append(read_journal(root, tenant, path.stem))
    return tuple(results)

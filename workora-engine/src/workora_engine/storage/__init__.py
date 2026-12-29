"""Storage and metadata backend abstraction interfaces."""

from workora_engine.storage.interfaces import MetadataStore, StorageBackend
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.metadata import LocalMetadataStore
from workora_engine.storage.tenant import (
    HydrationStatus,
    TenantExecutionContext,
    TenantJobOwnershipStore,
    assert_registry_context_match,
    is_key_owned_by_tenant,
    log_degraded_hydration,
    require_verified_tenant_context,
    resolve_tenant_registry_root,
    tenant_storage_prefix,
)
from workora_engine.storage.tenant_local import TenantScopedStorageBackend

__all__ = [
    "HydrationStatus",
    "LocalMetadataStore",
    "LocalStorageBackend",
    "MetadataStore",
    "StorageBackend",
    "TenantExecutionContext",
    "TenantJobOwnershipStore",
    "TenantScopedStorageBackend",
    "assert_registry_context_match",
    "is_key_owned_by_tenant",
    "log_degraded_hydration",
    "require_verified_tenant_context",
    "resolve_tenant_registry_root",
    "tenant_storage_prefix",
]

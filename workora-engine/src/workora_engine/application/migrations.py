"""Versioned SQLite schema for application-owned business state."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str


_INITIAL_SCHEMA: Final[str] = """
CREATE TABLE organisations (
    org_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;

CREATE TRIGGER organisations_identity_immutable
BEFORE UPDATE OF org_id, tenant_id ON organisations
BEGIN
    SELECT RAISE(ABORT, 'organisation identity mapping is immutable');
END;

CREATE TRIGGER organisations_no_delete
BEFORE DELETE ON organisations
BEGIN
    SELECT RAISE(ABORT, 'organisation records cannot be deleted');
END;

CREATE TABLE service_requests (
    request_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    requester_ref TEXT NOT NULL,
    service_code TEXT NOT NULL CHECK (service_code = 'DPC'),
    status TEXT NOT NULL CHECK (status IN (
        'DRAFT', 'SUBMITTED', 'TRIAGE', 'NEEDS_INFORMATION', 'QUOTED',
        'ACCEPTED', 'INTAKE_PENDING', 'READY', 'PROCESSING', 'QUALITY_REVIEW',
        'REWORK_REQUIRED', 'DELIVERY_READY', 'DELIVERED', 'COMPLETED',
        'ON_HOLD', 'DECLINED', 'CANCELLED'
    )),
    scope_version INTEGER NOT NULL CHECK (scope_version > 0),
    configuration_version TEXT NOT NULL,
    processing_preference TEXT NOT NULL CHECK (processing_preference IN ('STANDARD', 'PRIVATE')),
    processing_policy_version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 0),
    UNIQUE (org_id, request_id),
    FOREIGN KEY (org_id) REFERENCES organisations (org_id) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER service_requests_transition_guard
BEFORE UPDATE ON service_requests
WHEN
    NEW.org_id != OLD.org_id
    OR NEW.requester_ref != OLD.requester_ref
    OR NEW.service_code != OLD.service_code
    OR NEW.scope_version != OLD.scope_version
    OR NEW.configuration_version != OLD.configuration_version
    OR NEW.processing_preference != OLD.processing_preference
    OR NEW.processing_policy_version != OLD.processing_policy_version
    OR NEW.created_at != OLD.created_at
    OR NEW.version != OLD.version + 1
    OR NOT (
        (OLD.status = 'DRAFT' AND NEW.status IN ('SUBMITTED', 'CANCELLED'))
        OR (OLD.status = 'SUBMITTED' AND NEW.status IN ('TRIAGE', 'ON_HOLD', 'DECLINED'))
        OR (OLD.status = 'TRIAGE' AND NEW.status IN (
            'NEEDS_INFORMATION', 'QUOTED', 'ON_HOLD', 'DECLINED'
        ))
        OR (OLD.status = 'NEEDS_INFORMATION' AND NEW.status IN (
            'TRIAGE', 'CANCELLED', 'ON_HOLD'
        ))
        OR (OLD.status = 'QUOTED' AND NEW.status IN (
            'ACCEPTED', 'TRIAGE', 'CANCELLED', 'DECLINED'
        ))
        OR (OLD.status = 'ACCEPTED' AND NEW.status IN (
            'INTAKE_PENDING', 'CANCELLED', 'ON_HOLD'
        ))
        OR (OLD.status = 'INTAKE_PENDING' AND NEW.status IN (
            'READY', 'NEEDS_INFORMATION', 'CANCELLED', 'ON_HOLD'
        ))
        OR (OLD.status = 'READY' AND NEW.status IN ('PROCESSING', 'CANCELLED', 'ON_HOLD'))
        OR (OLD.status = 'PROCESSING' AND NEW.status IN (
            'QUALITY_REVIEW', 'REWORK_REQUIRED', 'CANCELLED', 'ON_HOLD'
        ))
        OR (OLD.status = 'QUALITY_REVIEW' AND NEW.status IN (
            'DELIVERY_READY', 'REWORK_REQUIRED', 'ON_HOLD'
        ))
        OR (OLD.status = 'REWORK_REQUIRED' AND NEW.status IN (
            'PROCESSING', 'QUALITY_REVIEW', 'ON_HOLD'
        ))
        OR (OLD.status = 'DELIVERY_READY' AND NEW.status IN ('DELIVERED', 'ON_HOLD'))
        OR (OLD.status = 'DELIVERED' AND NEW.status IN ('COMPLETED', 'ON_HOLD'))
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid or immutable service request update');
END;

CREATE TABLE request_scope_versions (
    request_id TEXT NOT NULL,
    org_id TEXT NOT NULL,
    scope_version INTEGER NOT NULL CHECK (scope_version > 0),
    configuration_version TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    scope_sha256 TEXT NOT NULL CHECK (
        length(scope_sha256) = 64 AND scope_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    created_at TEXT NOT NULL,
    PRIMARY KEY (request_id, scope_version),
    UNIQUE (org_id, request_id, scope_version),
    FOREIGN KEY (org_id, request_id)
        REFERENCES service_requests (org_id, request_id) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER request_scope_versions_no_update
BEFORE UPDATE ON request_scope_versions
BEGIN
    SELECT RAISE(ABORT, 'request scope versions are immutable');
END;

CREATE TRIGGER request_scope_versions_no_delete
BEFORE DELETE ON request_scope_versions
BEGIN
    SELECT RAISE(ABORT, 'request scope versions are immutable');
END;

CREATE TABLE customer_approvals (
    approval_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    scope_version INTEGER NOT NULL,
    scope_sha256 TEXT NOT NULL CHECK (
        length(scope_sha256) = 64 AND scope_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    terms_version TEXT NOT NULL,
    terms_sha256 TEXT NOT NULL CHECK (
        length(terms_sha256) = 64 AND terms_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    actor_ref TEXT NOT NULL,
    accepted INTEGER NOT NULL CHECK (accepted IN (0, 1)),
    created_at TEXT NOT NULL,
    FOREIGN KEY (org_id, request_id, scope_version)
        REFERENCES request_scope_versions (org_id, request_id, scope_version) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER customer_approvals_no_update
BEFORE UPDATE ON customer_approvals
BEGIN
    SELECT RAISE(ABORT, 'customer approvals are append-only');
END;

CREATE TRIGGER customer_approvals_no_delete
BEFORE DELETE ON customer_approvals
BEGIN
    SELECT RAISE(ABORT, 'customer approvals are append-only');
END;

CREATE TABLE input_file_references (
    file_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    storage_ref TEXT NOT NULL,
    display_name TEXT NOT NULL,
    detected_format TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    created_at TEXT NOT NULL,
    UNIQUE (org_id, storage_ref),
    FOREIGN KEY (org_id, request_id)
        REFERENCES service_requests (org_id, request_id) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER input_file_references_no_update
BEFORE UPDATE ON input_file_references
BEGIN
    SELECT RAISE(ABORT, 'input file references are immutable');
END;

CREATE TRIGGER input_file_references_no_delete
BEFORE DELETE ON input_file_references
BEGIN
    SELECT RAISE(ABORT, 'input file references are immutable');
END;

CREATE TABLE processing_job_references (
    job_ref TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    scope_version INTEGER NOT NULL,
    configuration_version TEXT NOT NULL,
    engine_tenant_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (org_id, request_id, scope_version)
        REFERENCES request_scope_versions (org_id, request_id, scope_version) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER processing_job_references_no_update
BEFORE UPDATE ON processing_job_references
BEGIN
    SELECT RAISE(ABORT, 'engine job references are immutable');
END;

CREATE TRIGGER processing_job_references_no_delete
BEFORE DELETE ON processing_job_references
BEGIN
    SELECT RAISE(ABORT, 'engine job references are immutable');
END;

CREATE TABLE idempotency_records (
    org_id TEXT NOT NULL,
    actor_ref TEXT NOT NULL,
    operation TEXT NOT NULL,
    key_sha256 TEXT NOT NULL CHECK (
        length(key_sha256) = 64 AND key_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    body_sha256 TEXT NOT NULL CHECK (
        length(body_sha256) = 64 AND body_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    entity_ref TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (org_id, actor_ref, operation, key_sha256),
    FOREIGN KEY (org_id) REFERENCES organisations (org_id) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER idempotency_records_no_update
BEFORE UPDATE ON idempotency_records
BEGIN
    SELECT RAISE(ABORT, 'idempotency records are immutable');
END;

CREATE TRIGGER idempotency_records_no_delete
BEFORE DELETE ON idempotency_records
BEGIN
    SELECT RAISE(ABORT, 'idempotency records are immutable');
END;

CREATE TABLE audit_events (
    audit_id TEXT PRIMARY KEY,
    org_id TEXT,
    actor_ref TEXT NOT NULL,
    event_type TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_ref TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    outcome TEXT NOT NULL CHECK (outcome IN ('SUCCEEDED', 'REJECTED')),
    created_at TEXT NOT NULL,
    FOREIGN KEY (org_id) REFERENCES organisations (org_id) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER audit_events_no_update
BEFORE UPDATE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'audit_events are append-only');
END;

CREATE TRIGGER audit_events_no_delete
BEFORE DELETE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'audit_events are append-only');
END;

CREATE TABLE outbox_events (
    event_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    aggregate_type TEXT NOT NULL,
    aggregate_ref TEXT NOT NULL,
    event_type TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (org_id) REFERENCES organisations (org_id) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER outbox_events_no_update
BEFORE UPDATE ON outbox_events
BEGIN
    SELECT RAISE(ABORT, 'outbox_events are append-only');
END;

CREATE TRIGGER outbox_events_no_delete
BEFORE DELETE ON outbox_events
BEGIN
    SELECT RAISE(ABORT, 'outbox_events are append-only');
END;

CREATE TABLE outbox_delivery (
    event_id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('PENDING', 'PROCESSING', 'DELIVERED', 'FAILED')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    updated_at TEXT NOT NULL,
    FOREIGN KEY (event_id) REFERENCES outbox_events (event_id) ON DELETE RESTRICT
) STRICT;

CREATE TABLE recovery_intents (
    intent_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (
        operation = 'FILE_PROMOTION'
    ),
    aggregate_ref TEXT NOT NULL,
    idempotency_key_hash TEXT NOT NULL CHECK (
        length(idempotency_key_hash) = 64 AND idempotency_key_hash NOT GLOB '*[^0-9a-f]*'
    ),
    expected_sha256 TEXT NOT NULL CHECK (
        length(expected_sha256) = 64 AND expected_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    source_ref TEXT,
    destination_ref TEXT,
    state TEXT NOT NULL CHECK (state IN (
        'PREPARED', 'FILESYSTEM_APPLIED', 'COMPLETED', 'RECOVERY_REQUIRED'
    )),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 0),
    UNIQUE (org_id, operation, idempotency_key_hash),
    FOREIGN KEY (org_id) REFERENCES organisations (org_id) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER recovery_intents_transition_guard
BEFORE UPDATE ON recovery_intents
WHEN
    NEW.intent_id != OLD.intent_id
    OR NEW.org_id != OLD.org_id
    OR NEW.operation != OLD.operation
    OR NEW.aggregate_ref != OLD.aggregate_ref
    OR NEW.idempotency_key_hash != OLD.idempotency_key_hash
    OR NEW.expected_sha256 IS NOT OLD.expected_sha256
    OR NEW.source_ref IS NOT OLD.source_ref
    OR NEW.destination_ref IS NOT OLD.destination_ref
    OR NEW.created_at != OLD.created_at
    OR NEW.version != OLD.version + 1
    OR NOT (
        (OLD.state = 'PREPARED' AND NEW.state IN ('FILESYSTEM_APPLIED', 'RECOVERY_REQUIRED'))
        OR (OLD.state = 'FILESYSTEM_APPLIED' AND NEW.state IN ('COMPLETED', 'RECOVERY_REQUIRED'))
        OR (OLD.state = 'RECOVERY_REQUIRED' AND NEW.state IN ('FILESYSTEM_APPLIED', 'COMPLETED'))
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid or immutable recovery intent update');
END;

CREATE INDEX service_requests_by_org_updated
    ON service_requests (org_id, updated_at DESC, request_id);
CREATE INDEX audit_events_by_org_created
    ON audit_events (org_id, created_at, audit_id);
CREATE INDEX outbox_pending_by_created
    ON outbox_delivery (state, updated_at, event_id);
CREATE INDEX recovery_intents_by_org_state
    ON recovery_intents (org_id, state, created_at, intent_id);
"""

_IDENTITY_MEMBERSHIP_SCHEMA: Final[str] = """
ALTER TABLE organisations ADD COLUMN status TEXT NOT NULL DEFAULT 'ACTIVE'
    CHECK (status IN ('ACTIVE', 'SUSPENDED', 'CLOSED'));
ALTER TABLE organisations ADD COLUMN updated_at TEXT NOT NULL
    DEFAULT '1970-01-01T00:00:00+00:00';
ALTER TABLE organisations ADD COLUMN version INTEGER NOT NULL DEFAULT 0
    CHECK (version >= 0);
UPDATE organisations SET updated_at = created_at;

CREATE TRIGGER organisations_lifecycle_guard
BEFORE UPDATE ON organisations
WHEN
    NEW.org_id != OLD.org_id
    OR NEW.tenant_id != OLD.tenant_id
    OR NEW.display_name != OLD.display_name
    OR NEW.created_at != OLD.created_at
    OR NEW.version != OLD.version + 1
    OR NEW.updated_at < OLD.updated_at
    OR NOT (
        (OLD.status = 'ACTIVE' AND NEW.status IN ('SUSPENDED', 'CLOSED'))
        OR (OLD.status = 'SUSPENDED' AND NEW.status IN ('ACTIVE', 'CLOSED'))
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid or immutable organisation update');
END;

CREATE TABLE users (
    user_id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'SUSPENDED', 'DISABLED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 0)
) STRICT;

CREATE TRIGGER users_lifecycle_guard
BEFORE UPDATE ON users
WHEN
    NEW.user_id != OLD.user_id
    OR NEW.created_at != OLD.created_at
    OR NEW.version != OLD.version + 1
    OR NEW.updated_at < OLD.updated_at
    OR NOT (
        (OLD.status = 'ACTIVE' AND NEW.status IN ('SUSPENDED', 'DISABLED'))
        OR (OLD.status = 'SUSPENDED' AND NEW.status IN ('ACTIVE', 'DISABLED'))
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid or immutable user update');
END;

CREATE TRIGGER users_no_delete
BEFORE DELETE ON users
BEGIN
    SELECT RAISE(ABORT, 'user records cannot be deleted');
END;

CREATE TABLE external_identities (
    identity_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    issuer TEXT NOT NULL,
    subject TEXT NOT NULL,
    email_verified INTEGER NOT NULL CHECK (email_verified IN (0, 1)),
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'REVOKED')),
    created_at TEXT NOT NULL,
    revoked_by_ref TEXT,
    revoked_at TEXT,
    version INTEGER NOT NULL CHECK (version >= 0),
    UNIQUE (issuer, subject),
    UNIQUE (identity_id, user_id),
    CHECK (
        (status = 'REVOKED' AND revoked_by_ref IS NOT NULL AND revoked_at IS NOT NULL)
        OR (status = 'ACTIVE' AND revoked_by_ref IS NULL AND revoked_at IS NULL)
    ),
    FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER external_identities_lifecycle_guard
BEFORE UPDATE ON external_identities
WHEN
    NEW.identity_id != OLD.identity_id
    OR NEW.user_id != OLD.user_id
    OR NEW.issuer != OLD.issuer
    OR NEW.subject != OLD.subject
    OR NEW.email_verified != OLD.email_verified
    OR NEW.created_at != OLD.created_at
    OR NEW.version != OLD.version + 1
    OR NOT (
        OLD.status = 'ACTIVE'
        AND NEW.status = 'REVOKED'
        AND NEW.revoked_by_ref IS NOT NULL
        AND NEW.revoked_at IS NOT NULL
    )
    OR length(trim(NEW.revoked_by_ref)) = 0
    OR NEW.revoked_at < OLD.created_at
    OR (
        SELECT count(*) FROM external_identities
        WHERE user_id = OLD.user_id AND status = 'ACTIVE'
    ) <= 1
BEGIN
    SELECT RAISE(ABORT, 'external identity bindings are immutable');
END;

CREATE TRIGGER external_identities_revoke_audit
AFTER UPDATE OF status ON external_identities
WHEN NEW.status = 'REVOKED'
BEGIN
    INSERT INTO audit_events (
        audit_id, org_id, actor_ref, event_type, entity_type, entity_ref,
        correlation_id, from_state, to_state, outcome, created_at
    ) VALUES (
        'aud_' || lower(hex(randomblob(16))), NULL, NEW.revoked_by_ref,
        'IDENTITY_REVOKED', 'external_identity', NEW.identity_id,
        NEW.identity_id, 'ACTIVE', 'REVOKED', 'SUCCEEDED', NEW.revoked_at
    );
END;

CREATE TRIGGER external_identities_no_delete
BEFORE DELETE ON external_identities
BEGIN
    SELECT RAISE(ABORT, 'external identity records cannot be deleted');
END;

CREATE INDEX external_identities_by_user
    ON external_identities (user_id, status, identity_id);

CREATE TABLE organisation_memberships (
    membership_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('OWNER', 'ADMIN', 'MEMBER')),
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'ACTIVE', 'SUSPENDED', 'REVOKED')),
    can_approve_quotes INTEGER NOT NULL DEFAULT 0 CHECK (can_approve_quotes IN (0, 1)),
    granted_by_ref TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revoked_by_ref TEXT,
    revoked_at TEXT,
    version INTEGER NOT NULL CHECK (version >= 0),
    UNIQUE (org_id, membership_id),
    CHECK (can_approve_quotes = 0 OR role = 'MEMBER'),
    CHECK (
        (status = 'REVOKED' AND revoked_by_ref IS NOT NULL AND revoked_at IS NOT NULL)
        OR (status != 'REVOKED' AND revoked_by_ref IS NULL AND revoked_at IS NULL)
    ),
    FOREIGN KEY (org_id) REFERENCES organisations (org_id) ON DELETE RESTRICT,
    FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE RESTRICT
) STRICT;

CREATE UNIQUE INDEX organisation_memberships_one_live_user
    ON organisation_memberships (org_id, user_id) WHERE status != 'REVOKED';
CREATE INDEX organisation_memberships_by_user
    ON organisation_memberships (user_id, status, org_id);

CREATE TRIGGER organisation_memberships_transition_guard
BEFORE UPDATE ON organisation_memberships
WHEN
    NEW.membership_id != OLD.membership_id
    OR NEW.org_id != OLD.org_id
    OR NEW.user_id != OLD.user_id
    OR NEW.granted_by_ref != OLD.granted_by_ref
    OR NEW.created_at != OLD.created_at
    OR NEW.version != OLD.version + 1
    OR NEW.updated_at < OLD.updated_at
    OR (OLD.status = 'REVOKED')
    OR NOT (
        NEW.status = OLD.status
        OR (OLD.status = 'PENDING' AND NEW.status IN ('ACTIVE', 'SUSPENDED', 'REVOKED'))
        OR (OLD.status = 'ACTIVE' AND NEW.status IN ('SUSPENDED', 'REVOKED'))
        OR (OLD.status = 'SUSPENDED' AND NEW.status IN ('ACTIVE', 'REVOKED'))
    )
    OR (
        NEW.status = 'REVOKED'
        AND (
            NEW.revoked_by_ref IS NULL
            OR length(trim(NEW.revoked_by_ref)) = 0
            OR NEW.revoked_at IS NULL
            OR NEW.revoked_at < OLD.created_at
        )
    )
    OR (
        NEW.status != 'REVOKED'
        AND (NEW.revoked_by_ref IS NOT NULL OR NEW.revoked_at IS NOT NULL)
    )
    OR (
        OLD.role = 'OWNER'
        AND OLD.status = 'ACTIVE'
        AND (NEW.role != 'OWNER' OR NEW.status != 'ACTIVE')
        AND (
            SELECT count(*) FROM organisation_memberships
            WHERE org_id = OLD.org_id AND role = 'OWNER' AND status = 'ACTIVE'
        ) <= 1
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid or immutable membership update');
END;

CREATE TRIGGER organisation_memberships_no_delete
BEFORE DELETE ON organisation_memberships
BEGIN
    SELECT RAISE(ABORT, 'membership records cannot be deleted');
END;

CREATE TABLE operator_access_grants (
    grant_id TEXT PRIMARY KEY,
    operator_user_id TEXT NOT NULL,
    org_id TEXT NOT NULL,
    capability TEXT NOT NULL CHECK (capability = 'SUSPEND_MEMBERSHIP'),
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'REVOKED')),
    granted_by_ref TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason = 'SECURITY_INCIDENT'),
    created_at TEXT NOT NULL,
    revoked_by_ref TEXT,
    revoked_at TEXT,
    version INTEGER NOT NULL CHECK (version >= 0),
    CHECK (
        (status = 'REVOKED' AND revoked_by_ref IS NOT NULL AND revoked_at IS NOT NULL)
        OR (status = 'ACTIVE' AND revoked_by_ref IS NULL AND revoked_at IS NULL)
    ),
    FOREIGN KEY (operator_user_id) REFERENCES users (user_id) ON DELETE RESTRICT,
    FOREIGN KEY (org_id) REFERENCES organisations (org_id) ON DELETE RESTRICT
) STRICT;

CREATE UNIQUE INDEX operator_access_grants_one_active
    ON operator_access_grants (operator_user_id, org_id, capability) WHERE status = 'ACTIVE';
CREATE INDEX operator_access_grants_by_scope
    ON operator_access_grants (org_id, operator_user_id, capability, status);

CREATE TRIGGER operator_access_grants_insert_audit
AFTER INSERT ON operator_access_grants
BEGIN
    INSERT INTO audit_events (
        audit_id, org_id, actor_ref, event_type, entity_type, entity_ref,
        correlation_id, from_state, to_state, outcome, created_at
    ) VALUES (
        'aud_' || lower(hex(randomblob(16))), NEW.org_id, NEW.granted_by_ref,
        'OPERATOR_ACCESS_GRANTED', 'operator_access_grant', NEW.grant_id,
        NEW.grant_id, NULL, NEW.capability, 'SUCCEEDED', NEW.created_at
    );
END;

CREATE TRIGGER operator_access_grants_transition_guard
BEFORE UPDATE ON operator_access_grants
WHEN
    NEW.grant_id != OLD.grant_id
    OR NEW.operator_user_id != OLD.operator_user_id
    OR NEW.org_id != OLD.org_id
    OR NEW.capability != OLD.capability
    OR NEW.granted_by_ref != OLD.granted_by_ref
    OR NEW.reason != OLD.reason
    OR NEW.created_at != OLD.created_at
    OR NEW.version != OLD.version + 1
    OR NOT (OLD.status = 'ACTIVE' AND NEW.status = 'REVOKED')
    OR NEW.revoked_by_ref IS NULL
    OR NEW.revoked_at IS NULL
    OR length(trim(NEW.revoked_by_ref)) = 0
    OR NEW.revoked_at < OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'operator access grants are immutable except revocation');
END;

CREATE TRIGGER operator_access_grants_revoke_audit
AFTER UPDATE OF status ON operator_access_grants
WHEN NEW.status = 'REVOKED'
BEGIN
    INSERT INTO audit_events (
        audit_id, org_id, actor_ref, event_type, entity_type, entity_ref,
        correlation_id, from_state, to_state, outcome, created_at
    ) VALUES (
        'aud_' || lower(hex(randomblob(16))), NEW.org_id, NEW.revoked_by_ref,
        'OPERATOR_ACCESS_REVOKED', 'operator_access_grant', NEW.grant_id,
        NEW.grant_id, 'ACTIVE', 'REVOKED', 'SUCCEEDED', NEW.revoked_at
    );
END;

CREATE TRIGGER operator_access_grants_no_delete
BEFORE DELETE ON operator_access_grants
BEGIN
    SELECT RAISE(ABORT, 'operator access grants cannot be deleted');
END;
"""

_SECURE_QUARANTINE_SCHEMA: Final[str] = """
CREATE TABLE quarantine_uploads (
    upload_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    storage_ref TEXT NOT NULL CHECK (
        length(storage_ref) BETWEEN 1 AND 160
        AND instr(storage_ref, '/') = 0
        AND instr(storage_ref, char(92)) = 0
    ),
    declared_extension TEXT NOT NULL CHECK (declared_extension IN (
        '.csv', '.xlsx', '.pdf', '.jpg', '.jpeg', '.png', '.tif', '.tiff'
    )),
    detected_format TEXT CHECK (
        detected_format IS NULL
        OR detected_format IN ('csv', 'xlsx', 'pdf', 'jpeg', 'png', 'tiff')
    ),
    status TEXT NOT NULL CHECK (status IN (
        'RECEIVING', 'VALIDATION_FAILED', 'SCAN_PENDING', 'SCANNING',
        'SCAN_CLEAN', 'SCAN_FAILED', 'REJECTED', 'RECOVERY_REQUIRED'
    )),
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    sha256 TEXT CHECK (
        sha256 IS NULL OR (
            length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'
        )
    ),
    failure_code TEXT CHECK (
        failure_code IS NULL OR (
            length(failure_code) BETWEEN 1 AND 64
            AND failure_code GLOB '[A-Z]*'
            AND failure_code NOT GLOB '*[^A-Z0-9_]*'
        )
    ),
    scanner_name TEXT,
    scanner_version TEXT,
    signature_version TEXT,
    scanned_sha256 TEXT CHECK (
        scanned_sha256 IS NULL OR (
            length(scanned_sha256) = 64 AND scanned_sha256 NOT GLOB '*[^0-9a-f]*'
        )
    ),
    scanned_size_bytes INTEGER CHECK (
        scanned_size_bytes IS NULL OR scanned_size_bytes >= 0
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    retention_policy_version TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 0),
    CHECK (updated_at >= created_at),
    CHECK (expires_at > created_at),
    CHECK (
        status != 'SCAN_CLEAN'
        OR (
            sha256 IS NOT NULL
            AND scanned_sha256 IS NOT NULL
            AND scanned_sha256 = sha256
            AND scanned_size_bytes IS NOT NULL
            AND scanned_size_bytes = size_bytes
            AND scanner_name IS NOT NULL
            AND length(trim(scanner_name)) > 0
            AND scanner_version IS NOT NULL
            AND length(trim(scanner_version)) > 0
            AND signature_version IS NOT NULL
            AND length(trim(signature_version)) > 0
        )
    ),
    UNIQUE (org_id, storage_ref),
    FOREIGN KEY (org_id, request_id)
        REFERENCES service_requests (org_id, request_id) ON DELETE RESTRICT
) STRICT;

CREATE UNIQUE INDEX quarantine_uploads_content_unique
    ON quarantine_uploads (org_id, request_id, sha256) WHERE sha256 IS NOT NULL;
CREATE INDEX quarantine_uploads_by_request_status
    ON quarantine_uploads (org_id, request_id, status, created_at, upload_id);

CREATE TRIGGER quarantine_uploads_transition_guard
BEFORE UPDATE ON quarantine_uploads
WHEN
    NEW.upload_id != OLD.upload_id
    OR NEW.org_id != OLD.org_id
    OR NEW.request_id != OLD.request_id
    OR NEW.storage_ref != OLD.storage_ref
    OR NEW.declared_extension != OLD.declared_extension
    OR NEW.created_at != OLD.created_at
    OR NEW.expires_at != OLD.expires_at
    OR NEW.retention_policy_version != OLD.retention_policy_version
    OR NEW.version != OLD.version + 1
    OR NOT (
        (OLD.status = 'RECEIVING' AND NEW.status IN (
            'VALIDATION_FAILED', 'SCAN_PENDING', 'REJECTED', 'RECOVERY_REQUIRED'
        ))
        OR (OLD.status = 'SCAN_PENDING' AND NEW.status IN (
            'SCANNING', 'RECOVERY_REQUIRED'
        ))
        OR (OLD.status = 'SCANNING' AND NEW.status IN (
            'SCAN_CLEAN', 'SCAN_FAILED', 'REJECTED', 'RECOVERY_REQUIRED'
        ))
        OR (OLD.status = 'SCAN_FAILED' AND NEW.status IN (
            'SCANNING', 'RECOVERY_REQUIRED'
        ))
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid or immutable quarantine upload update');
END;

CREATE TRIGGER quarantine_uploads_no_delete
BEFORE DELETE ON quarantine_uploads
BEGIN
    SELECT RAISE(ABORT, 'quarantine upload records cannot be deleted');
END;
"""

_DPC_EXECUTION_SCHEMA: Final[str] = """
CREATE TABLE dpc_executions (
    execution_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    actor_ref TEXT NOT NULL,
    offer_version TEXT NOT NULL,
    configuration_fingerprint TEXT NOT NULL CHECK (
        length(configuration_fingerprint) = 64
        AND configuration_fingerprint NOT GLOB '*[^0-9a-f]*'
    ),
    input_manifest_sha256 TEXT NOT NULL CHECK (
        length(input_manifest_sha256) = 64
        AND input_manifest_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    idempotency_key_hash TEXT NOT NULL CHECK (
        length(idempotency_key_hash) = 64
        AND idempotency_key_hash NOT GLOB '*[^0-9a-f]*'
    ),
    request_sha256 TEXT NOT NULL CHECK (
        length(request_sha256) = 64 AND request_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    engine_job_id TEXT NOT NULL,
    engine_execution_id TEXT NOT NULL,
    output_manifest_key TEXT CHECK (
        output_manifest_key IS NULL
        OR output_manifest_key = (
            'outputs/' || engine_job_id || '/' || engine_execution_id
            || '/pipeline/pipeline_manifest.json'
        )
    ),
    retry_of_execution_id TEXT,
    state TEXT NOT NULL CHECK (state IN (
        'ACCEPTED', 'PROCESSING', 'COMPLETED', 'FAILED', 'HUMAN_REVIEW_REQUIRED',
        'QA_REJECTED', 'DELIVERY_PENDING', 'DELIVERED'
    )),
    input_file_count INTEGER CHECK (input_file_count IS NULL OR input_file_count > 0),
    input_bytes INTEGER CHECK (input_bytes IS NULL OR input_bytes > 0),
    input_record_count INTEGER CHECK (
        input_record_count IS NULL OR input_record_count >= 0
    ),
    output_record_count INTEGER CHECK (
        output_record_count IS NULL OR output_record_count >= 0
    ),
    exception_count INTEGER CHECK (exception_count IS NULL OR exception_count >= 0),
    qa_status TEXT CHECK (
        qa_status IS NULL OR qa_status IN ('PASS', 'REVIEW_REQUIRED', 'REJECTED')
    ),
    failure_code TEXT CHECK (
        failure_code IS NULL OR (
            length(failure_code) BETWEEN 1 AND 64
            AND failure_code GLOB '[A-Z]*'
            AND failure_code NOT GLOB '*[^A-Z0-9_]*'
        )
    ),
    delivery_id TEXT CHECK (
        delivery_id IS NULL
        OR (
            length(delivery_id) BETWEEN 1 AND 160
            AND instr(delivery_id, '/') = 0
            AND instr(delivery_id, char(92)) = 0
        )
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 0),
    CHECK (updated_at >= created_at),
    CHECK (
        state NOT IN ('COMPLETED', 'DELIVERY_PENDING', 'DELIVERED')
        OR output_manifest_key IS NOT NULL
    ),
    CHECK (
        (qa_status IS NULL
            AND input_file_count IS NULL AND input_bytes IS NULL
            AND input_record_count IS NULL AND output_record_count IS NULL
            AND exception_count IS NULL)
        OR
        (qa_status IS NOT NULL
            AND input_file_count IS NOT NULL AND input_bytes IS NOT NULL
            AND input_record_count IS NOT NULL AND output_record_count IS NOT NULL
            AND exception_count IS NOT NULL)
    ),
    CHECK ((state = 'FAILED') = (failure_code IS NOT NULL)),
    CHECK (
        state NOT IN ('COMPLETED', 'DELIVERY_PENDING', 'DELIVERED')
        OR qa_status IN ('PASS', 'REVIEW_REQUIRED')
    ),
    CHECK (
        state != 'QA_REJECTED' OR qa_status IN ('REJECTED', 'REVIEW_REQUIRED')
    ),
    CHECK (
        state != 'HUMAN_REVIEW_REQUIRED' OR qa_status = 'REVIEW_REQUIRED'
    ),
    CHECK ((state = 'DELIVERED') = (delivery_id IS NOT NULL)),
    UNIQUE (org_id, execution_id),
    UNIQUE (org_id, actor_ref, idempotency_key_hash),
    UNIQUE (org_id, engine_job_id, engine_execution_id),
    FOREIGN KEY (org_id, request_id)
        REFERENCES service_requests (org_id, request_id) ON DELETE RESTRICT,
    FOREIGN KEY (org_id, retry_of_execution_id)
        REFERENCES dpc_executions (org_id, execution_id) ON DELETE RESTRICT
) STRICT;

CREATE INDEX dpc_executions_by_org_request
    ON dpc_executions (org_id, request_id, created_at, execution_id);
CREATE INDEX dpc_executions_by_org_state
    ON dpc_executions (org_id, state, updated_at, execution_id);

CREATE TRIGGER dpc_executions_transition_guard
BEFORE UPDATE ON dpc_executions
WHEN
    NEW.execution_id != OLD.execution_id
    OR NEW.org_id != OLD.org_id
    OR NEW.request_id != OLD.request_id
    OR NEW.actor_ref != OLD.actor_ref
    OR NEW.offer_version != OLD.offer_version
    OR NEW.configuration_fingerprint != OLD.configuration_fingerprint
    OR NEW.input_manifest_sha256 != OLD.input_manifest_sha256
    OR NEW.idempotency_key_hash != OLD.idempotency_key_hash
    OR NEW.request_sha256 != OLD.request_sha256
    OR NEW.engine_job_id != OLD.engine_job_id
    OR NEW.engine_execution_id != OLD.engine_execution_id
    OR (
        OLD.output_manifest_key IS NOT NULL
        AND NEW.output_manifest_key IS NOT OLD.output_manifest_key
    )
    OR NEW.retry_of_execution_id IS NOT OLD.retry_of_execution_id
    OR NEW.created_at != OLD.created_at
    OR NEW.updated_at < OLD.updated_at
    OR NEW.version != OLD.version + 1
    OR (OLD.qa_status IS NOT NULL AND (
        NEW.input_file_count IS NOT OLD.input_file_count
        OR NEW.input_bytes IS NOT OLD.input_bytes
        OR NEW.input_record_count IS NOT OLD.input_record_count
        OR NEW.output_record_count IS NOT OLD.output_record_count
        OR NEW.exception_count IS NOT OLD.exception_count
        OR NEW.qa_status IS NOT OLD.qa_status
    ))
    OR (OLD.failure_code IS NOT NULL AND NEW.failure_code IS NOT OLD.failure_code)
    OR (OLD.delivery_id IS NOT NULL AND NEW.delivery_id IS NOT OLD.delivery_id)
    OR NOT (
        (OLD.state = 'ACCEPTED' AND NEW.state IN (
            'PROCESSING', 'FAILED', 'HUMAN_REVIEW_REQUIRED'
        ))
        OR (OLD.state = 'PROCESSING' AND NEW.state IN (
            'COMPLETED', 'FAILED', 'HUMAN_REVIEW_REQUIRED', 'QA_REJECTED'
        ))
        OR (OLD.state = 'COMPLETED' AND NEW.state IN (
            'DELIVERY_PENDING', 'HUMAN_REVIEW_REQUIRED', 'QA_REJECTED'
        ))
        OR (OLD.state = 'HUMAN_REVIEW_REQUIRED' AND NEW.state IN (
            'DELIVERY_PENDING', 'QA_REJECTED'
        ))
        OR (OLD.state = 'DELIVERY_PENDING' AND NEW.state = 'DELIVERED')
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid or immutable DPC execution update');
END;

CREATE TRIGGER dpc_executions_no_delete
BEFORE DELETE ON dpc_executions
BEGIN
    SELECT RAISE(ABORT, 'DPC execution records cannot be deleted');
END;

CREATE TABLE dpc_review_findings (
    finding_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN (
        'AMBIGUOUS_MAPPING', 'DUPLICATE_BUSINESS_KEY', 'UNSUPPORTED_CURRENCY',
        'INVALID_INPUT', 'QUALITY_WARNING', 'EXCEPTION_PRESENT',
        'ROW_COUNT_MISMATCH', 'OUTPUT_INTEGRITY'
    )),
    exception_ref TEXT NOT NULL CHECK (
        length(exception_ref) = 64 AND exception_ref NOT GLOB '*[^0-9a-f]*'
    ),
    created_at TEXT NOT NULL,
    UNIQUE (org_id, execution_id, exception_ref),
    FOREIGN KEY (org_id, execution_id)
        REFERENCES dpc_executions (org_id, execution_id) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER dpc_review_findings_no_update
BEFORE UPDATE ON dpc_review_findings
BEGIN
    SELECT RAISE(ABORT, 'DPC review findings are append-only');
END;

CREATE TRIGGER dpc_review_findings_no_delete
BEFORE DELETE ON dpc_review_findings
BEGIN
    SELECT RAISE(ABORT, 'DPC review findings are append-only');
END;

CREATE TABLE dpc_review_decisions (
    decision_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    actor_ref TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('APPROVE_FOR_DELIVERY', 'REJECT')),
    reason TEXT NOT NULL CHECK (
        reason IN ('ACCEPTED_AFTER_REVIEW', 'REJECTED_UNRESOLVED')
    ),
    exception_refs_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (org_id, execution_id),
    FOREIGN KEY (org_id, execution_id)
        REFERENCES dpc_executions (org_id, execution_id) ON DELETE RESTRICT
) STRICT;

CREATE TRIGGER dpc_review_decisions_no_update
BEFORE UPDATE ON dpc_review_decisions
BEGIN
    SELECT RAISE(ABORT, 'DPC review decisions are append-only');
END;

CREATE TRIGGER dpc_review_decisions_no_delete
BEFORE DELETE ON dpc_review_decisions
BEGIN
    SELECT RAISE(ABORT, 'DPC review decisions are append-only');
END;
"""

_P197_RETENTION_SCHEMA: Final[str] = """
CREATE TABLE retention_policies (
    policy_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    policy_version INTEGER NOT NULL CHECK (policy_version > 0),
    data_category TEXT NOT NULL CHECK (data_category IN (
        'REQUEST', 'QUARANTINE', 'SOURCE', 'INTERMEDIATE', 'OUTPUT',
        'DELIVERY', 'AUDIT', 'BACKUP'
    )),
    retention_days INTEGER CHECK (retention_days IS NULL OR retention_days > 0),
    start_event TEXT CHECK (start_event IN (
        'POLICY_EFFECTIVE', 'REQUEST_SUBMITTED', 'REQUEST_COMPLETED',
        'DELIVERY_COMPLETED', 'REJECTION_COMPLETED'
    )),
    status TEXT NOT NULL CHECK (status IN (
        'UNCONFIGURED', 'DRAFT', 'ACTIVE', 'SUPERSEDED', 'RETIRED'
    )),
    effective_at TEXT,
    idempotency_key_hash TEXT NOT NULL CHECK (
        length(idempotency_key_hash) = 64
        AND idempotency_key_hash NOT GLOB '*[^0-9a-f]*'
    ),
    supersedes_policy_id TEXT,
    audit_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 0),
    UNIQUE (org_id, policy_id),
    UNIQUE (org_id, data_category, policy_version),
    UNIQUE (org_id, idempotency_key_hash),
    FOREIGN KEY (org_id) REFERENCES organisations (org_id) ON DELETE RESTRICT,
    FOREIGN KEY (org_id, supersedes_policy_id)
        REFERENCES retention_policies (org_id, policy_id) ON DELETE RESTRICT,
    CHECK (
        (status = 'UNCONFIGURED' AND retention_days IS NULL AND start_event IS NULL)
        OR
        (status != 'UNCONFIGURED' AND retention_days IS NOT NULL AND start_event IS NOT NULL)
    ),
    CHECK (
        status != 'ACTIVE'
        OR effective_at IS NOT NULL
    ),
    CHECK (updated_at >= created_at)
) STRICT;

CREATE INDEX retention_policies_by_org_category
    ON retention_policies (org_id, data_category, status, policy_version);

CREATE TRIGGER retention_policies_transition_guard
BEFORE UPDATE ON retention_policies
WHEN
    NEW.policy_id != OLD.policy_id
    OR NEW.org_id != OLD.org_id
    OR NEW.policy_version != OLD.policy_version
    OR NEW.data_category != OLD.data_category
    OR NEW.retention_days IS NOT OLD.retention_days
    OR NEW.start_event IS NOT OLD.start_event
    OR NEW.idempotency_key_hash != OLD.idempotency_key_hash
    OR NEW.created_at != OLD.created_at
    OR NEW.version != OLD.version + 1
    OR NEW.updated_at < OLD.updated_at
    OR NOT (
        (OLD.status = 'UNCONFIGURED' AND NEW.status IN ('DRAFT', 'RETIRED'))
        OR (OLD.status = 'DRAFT' AND NEW.status IN ('ACTIVE', 'RETIRED'))
        OR (OLD.status = 'ACTIVE' AND NEW.status IN ('SUPERSEDED', 'RETIRED'))
        OR (OLD.status = 'SUPERSEDED' AND NEW.status = 'RETIRED')
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid or immutable retention policy update');
END;

CREATE TRIGGER retention_policies_no_delete
BEFORE DELETE ON retention_policies
BEGIN
    SELECT RAISE(ABORT, 'retention policies cannot be deleted');
END;

CREATE TABLE deletion_tombstones (
    tombstone_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    data_category TEXT NOT NULL CHECK (data_category IN (
        'REQUEST', 'QUARANTINE', 'SOURCE', 'INTERMEDIATE', 'OUTPUT',
        'DELIVERY', 'AUDIT', 'BACKUP'
    )),
    deletion_reason TEXT NOT NULL CHECK (deletion_reason IN (
        'CUSTOMER_REQUEST', 'RETENTION_EXPIRY', 'INCIDENT', 'SECURITY', 'POLICY'
    )),
    status TEXT NOT NULL CHECK (status IN (
        'PENDING', 'DELETING', 'PARTIAL', 'BACKUP_EXPIRY_PENDING',
        'COMPLETED', 'FAILED', 'CANCELLED'
    )),
    authorizing_actor_ref TEXT,
    correlation_id TEXT NOT NULL,
    idempotency_key_hash TEXT NOT NULL CHECK (
        length(idempotency_key_hash) = 64
        AND idempotency_key_hash NOT GLOB '*[^0-9a-f]*'
    ),
    outstanding_backup_copies INTEGER NOT NULL CHECK (outstanding_backup_copies >= 0),
    backup_expiry_at TEXT,
    audit_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 0),
    UNIQUE (org_id, tombstone_id),
    UNIQUE (org_id, idempotency_key_hash),
    FOREIGN KEY (org_id) REFERENCES organisations (org_id) ON DELETE RESTRICT,
    CHECK (updated_at >= created_at),
    CHECK (
        status != 'BACKUP_EXPIRY_PENDING'
        OR outstanding_backup_copies > 0
    )
) STRICT;

CREATE INDEX deletion_tombstones_by_org_target
    ON deletion_tombstones (org_id, target_ref, data_category, status);

CREATE TRIGGER deletion_tombstones_transition_guard
BEFORE UPDATE ON deletion_tombstones
WHEN
    NEW.tombstone_id != OLD.tombstone_id
    OR NEW.org_id != OLD.org_id
    OR NEW.target_ref != OLD.target_ref
    OR NEW.data_category != OLD.data_category
    OR NEW.deletion_reason != OLD.deletion_reason
    OR NEW.authorizing_actor_ref IS NOT OLD.authorizing_actor_ref
    OR NEW.correlation_id != OLD.correlation_id
    OR NEW.idempotency_key_hash != OLD.idempotency_key_hash
    OR NEW.created_at != OLD.created_at
    OR NEW.version != OLD.version + 1
    OR NEW.updated_at < OLD.updated_at
    OR NOT (
        (OLD.status = 'PENDING' AND NEW.status IN ('DELETING', 'FAILED', 'CANCELLED'))
        OR (OLD.status = 'DELETING' AND NEW.status IN (
            'PARTIAL', 'BACKUP_EXPIRY_PENDING', 'COMPLETED', 'FAILED', 'CANCELLED'
        ))
        OR (OLD.status = 'PARTIAL' AND NEW.status IN (
            'DELETING', 'BACKUP_EXPIRY_PENDING', 'FAILED', 'CANCELLED'
        ))
        OR (OLD.status = 'BACKUP_EXPIRY_PENDING' AND NEW.status IN (
            'COMPLETED', 'FAILED', 'CANCELLED'
        ))
        OR (OLD.status = 'FAILED' AND NEW.status IN ('DELETING', 'CANCELLED'))
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid or immutable deletion tombstone update');
END;

CREATE TRIGGER deletion_tombstones_no_delete
BEFORE DELETE ON deletion_tombstones
BEGIN
    SELECT RAISE(ABORT, 'deletion tombstones cannot be deleted');
END;

CREATE TABLE data_holds (
    hold_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    target_refs_json TEXT NOT NULL,
    data_category TEXT NOT NULL CHECK (data_category IN (
        'REQUEST', 'QUARANTINE', 'SOURCE', 'INTERMEDIATE', 'OUTPUT',
        'DELIVERY', 'AUDIT', 'BACKUP'
    )),
    reason_category TEXT NOT NULL CHECK (reason_category IN (
        'LEGAL', 'INCIDENT', 'SECURITY_INVESTIGATION'
    )),
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'RELEASED', 'EXPIRED')),
    authorizing_actor_ref TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    idempotency_key_hash TEXT NOT NULL CHECK (
        length(idempotency_key_hash) = 64
        AND idempotency_key_hash NOT GLOB '*[^0-9a-f]*'
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    released_at TEXT,
    released_actor_ref TEXT,
    audit_ref TEXT,
    version INTEGER NOT NULL CHECK (version >= 0),
    UNIQUE (org_id, hold_id),
    UNIQUE (org_id, idempotency_key_hash),
    FOREIGN KEY (org_id) REFERENCES organisations (org_id) ON DELETE RESTRICT,
    CHECK (updated_at >= created_at),
    CHECK (
        status != 'RELEASED'
        OR (released_at IS NOT NULL AND released_actor_ref IS NOT NULL)
    )
) STRICT;

CREATE INDEX data_holds_by_org_status
    ON data_holds (org_id, status, data_category, created_at);

CREATE TRIGGER data_holds_transition_guard
BEFORE UPDATE ON data_holds
WHEN
    NEW.hold_id != OLD.hold_id
    OR NEW.org_id != OLD.org_id
    OR NEW.target_refs_json != OLD.target_refs_json
    OR NEW.data_category != OLD.data_category
    OR NEW.reason_category != OLD.reason_category
    OR NEW.authorizing_actor_ref != OLD.authorizing_actor_ref
    OR NEW.correlation_id != OLD.correlation_id
    OR NEW.idempotency_key_hash != OLD.idempotency_key_hash
    OR NEW.created_at != OLD.created_at
    OR NEW.version != OLD.version + 1
    OR NEW.updated_at < OLD.updated_at
    OR NOT (
        (OLD.status = 'ACTIVE' AND NEW.status IN ('RELEASED', 'EXPIRED'))
        OR (OLD.status = 'EXPIRED' AND NEW.status = 'RELEASED')
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid or immutable data hold update');
END;

CREATE TRIGGER data_holds_no_delete
BEFORE DELETE ON data_holds
BEGIN
    SELECT RAISE(ABORT, 'data holds cannot be deleted');
END;
"""

_P197_SNAPSHOT_SCHEMA: Final[str] = """
CREATE TABLE coordinated_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    actor_ref TEXT NOT NULL,
    epoch TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('STAGING', 'VERIFIED', 'COMPLETED', 'FAILED')),
    manifest_sha256 TEXT CHECK (
        manifest_sha256 IS NULL
        OR (
            length(manifest_sha256) = 64
            AND manifest_sha256 NOT GLOB '*[^0-9a-f]*'
        )
    ),
    database_sha256 TEXT CHECK (
        database_sha256 IS NULL
        OR (
            length(database_sha256) = 64
            AND database_sha256 NOT GLOB '*[^0-9a-f]*'
        )
    ),
    object_count INTEGER NOT NULL CHECK (object_count >= 0),
    total_size_bytes INTEGER NOT NULL CHECK (total_size_bytes >= 0),
    audit_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    version INTEGER NOT NULL CHECK (version >= 0),
    UNIQUE (org_id, snapshot_id),
    FOREIGN KEY (org_id) REFERENCES organisations (org_id) ON DELETE RESTRICT,
    CHECK (updated_at >= created_at),
    CHECK (
        status != 'COMPLETED'
        OR (manifest_sha256 IS NOT NULL AND database_sha256 IS NOT NULL
            AND completed_at IS NOT NULL)
    )
) STRICT;

CREATE INDEX coordinated_snapshots_by_org_state
    ON coordinated_snapshots (org_id, tenant_id, status, created_at, snapshot_id);

CREATE TRIGGER coordinated_snapshots_transition_guard
BEFORE UPDATE ON coordinated_snapshots
WHEN
    NEW.snapshot_id != OLD.snapshot_id
    OR NEW.org_id != OLD.org_id
    OR NEW.tenant_id != OLD.tenant_id
    OR NEW.actor_ref != OLD.actor_ref
    OR NEW.epoch != OLD.epoch
    OR NEW.created_at != OLD.created_at
    OR NEW.version != OLD.version + 1
    OR NEW.updated_at < OLD.updated_at
    OR NOT (
        (OLD.status = 'STAGING' AND NEW.status IN ('VERIFIED', 'FAILED'))
        OR (OLD.status = 'VERIFIED' AND NEW.status IN ('COMPLETED', 'FAILED'))
        OR (OLD.status = 'COMPLETED' AND NEW.status = 'COMPLETED')
        OR (OLD.status = 'FAILED' AND NEW.status = 'FAILED')
    )
BEGIN
    SELECT RAISE(ABORT, 'invalid or immutable coordinated snapshot update');
END;

CREATE TRIGGER coordinated_snapshots_no_delete
BEFORE DELETE ON coordinated_snapshots
BEGIN
    SELECT RAISE(ABORT, 'coordinated snapshots cannot be deleted');
END;
"""

MIGRATIONS: Final[tuple[Migration, ...]] = (
    Migration(version=1, name="business-domain-foundation", sql=_INITIAL_SCHEMA),
    Migration(
        version=2,
        name="identity-and-organisation-membership",
        sql=_IDENTITY_MEMBERSHIP_SCHEMA,
    ),
    Migration(
        version=3,
        name="secure-quarantine-foundation",
        sql=_SECURE_QUARANTINE_SCHEMA,
    ),
    Migration(
        version=4,
        name="bounded-dpc-execution-foundation",
        sql=_DPC_EXECUTION_SCHEMA,
    ),
    Migration(
        version=5,
        name="p197-retention-tombstone-hold-foundation",
        sql=_P197_RETENTION_SCHEMA,
    ),
    Migration(
        version=6,
        name="p197-coordinated-snapshot-foundation",
        sql=_P197_SNAPSHOT_SCHEMA,
    ),
)

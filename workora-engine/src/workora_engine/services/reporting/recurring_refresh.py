"""Content-checksum source refresh tracking & dependency impact analysis (RBI-10)."""

from __future__ import annotations

import threading
from collections.abc import Sequence

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.services.reporting.recurring_models import (
    DependencyVersionPolicy,
    ImpactAssessmentResult,
    RecurringReportDefinition,
    RefreshId,
    RefreshManifest,
    SourceRefreshEntry,
    SourceRefreshStatus,
    SourceVersionRecord,
)


class SourceRefreshManager:
    """Tracks immutable source versions by content SHA-256 (never filename alone)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._versions: dict[tuple[str, str], list[SourceVersionRecord]] = {}
        self._manifests: list[RefreshManifest] = []

    def record_source(
        self,
        incoming: SourceVersionRecord,
        *,
        reason: str = "source_arrival",
        recurring_definitions: Sequence[RecurringReportDefinition] = (),
    ) -> tuple[SourceRefreshEntry, RefreshManifest]:
        """Classify source arrival against immutable history and emit RefreshManifest."""
        with self._lock:
            key = (incoming.tenant_id, incoming.source_ref)
            history = self._versions.setdefault(key, [])
            prev = history[-1] if history else None

            if not incoming.is_valid:
                status = SourceRefreshStatus.INVALID
            elif not incoming.is_complete:
                status = SourceRefreshStatus.INCOMPLETE
            elif prev is None:
                status = SourceRefreshStatus.NEW
            elif prev.sha256 == incoming.sha256:
                status = SourceRefreshStatus.UNCHANGED
            elif incoming.replaces_version is not None:
                status = SourceRefreshStatus.REPLACED
            else:
                status = SourceRefreshStatus.UPDATED

            # Preserve full version history — never overwrite prior records!
            if status is not SourceRefreshStatus.UNCHANGED:
                history.append(incoming)

            entry = SourceRefreshEntry(
                source_ref=incoming.source_ref,
                status=status,
                previous_version=prev.version if prev else None,
                new_version=incoming.version,
                previous_sha256=prev.sha256 if prev else None,
                new_sha256=incoming.sha256,
                reason=reason,
            )

            affected: list[str] = []
            if status in {
                SourceRefreshStatus.NEW,
                SourceRefreshStatus.UPDATED,
                SourceRefreshStatus.REPLACED,
            }:
                for d in recurring_definitions:
                    if d.tenant_id == incoming.tenant_id and incoming.source_ref in (
                        d.required_sources
                    ):
                        affected.append(d.recurring_id.value)

            manifest = RefreshManifest(
                refresh_id=RefreshId.generate(),
                tenant_id=incoming.tenant_id,
                entries=(entry,),
                reason=reason,
                affected_recurring_ids=tuple(sorted(affected)),
            )
            self._manifests.append(manifest)
            return entry, manifest

    def get_latest(
        self, tenant_id: str, source_ref: str
    ) -> SourceVersionRecord | None:
        with self._lock:
            hist = self._versions.get((tenant_id, source_ref), [])
            return hist[-1] if hist else None

    def get_history(
        self, tenant_id: str, source_ref: str
    ) -> tuple[SourceVersionRecord, ...]:
        with self._lock:
            return tuple(self._versions.get((tenant_id, source_ref), ()))

    def list_manifests(self, *, tenant_id: str) -> tuple[RefreshManifest, ...]:
        with self._lock:
            return tuple(m for m in self._manifests if m.tenant_id == tenant_id)

    def check_required_sources(
        self,
        tenant_id: str,
        required_sources: Sequence[str],
        *,
        expected_period: str = "",
    ) -> dict[str, SourceRefreshStatus]:
        """Inspect availability/validity/freshness of every required source."""
        out: dict[str, SourceRefreshStatus] = {}
        with self._lock:
            for ref in required_sources:
                latest = self._versions.get((tenant_id, ref), [])
                if not latest:
                    out[ref] = SourceRefreshStatus.MISSING
                    continue
                rec = latest[-1]
                if rec.tenant_id != tenant_id:
                    raise SecurityError(
                        "Cross-tenant source inspection blocked.",
                        code=ErrorCode.ACCESS_VIOLATION,
                    )
                if not rec.is_valid:
                    out[ref] = SourceRefreshStatus.INVALID
                elif not rec.is_complete:
                    out[ref] = SourceRefreshStatus.INCOMPLETE
                elif expected_period and rec.period_label and rec.period_label < expected_period:
                    out[ref] = SourceRefreshStatus.OUTDATED
                else:
                    out[ref] = SourceRefreshStatus.UNCHANGED
        return out


def assess_dependency_impact(
    definitions: Sequence[RecurringReportDefinition],
    *,
    trigger_kind: str,  # SOURCE | METRIC | MODEL | TEMPLATE | QUALITY
    trigger_ref: str,
    tenant_id: str | None = None,
) -> ImpactAssessmentResult:
    """Identify recurring definitions affected by upstream change without silent upgrades."""
    affected: list[str] = []
    explicit_update: list[str] = []
    reasons: dict[str, str] = {}

    for d in definitions:
        if tenant_id is not None and d.tenant_id != tenant_id:
            continue
        hit = False
        why = ""
        if trigger_kind == "SOURCE" and trigger_ref in d.required_sources:
            hit = True
            why = f"Depends on source '{trigger_ref}'."
        elif trigger_kind == "METRIC" and trigger_ref in d.metric_versions:
            hit = True
            why = (
                f"Depends on metric '{trigger_ref}' "
                f"(pinned {d.metric_versions[trigger_ref]})."
            )
        elif trigger_kind == "MODEL" and d.model_id == trigger_ref:
            hit = True
            why = f"Depends on analytical model '{trigger_ref}'."
        elif trigger_kind == "TEMPLATE" and d.template_id == trigger_ref:
            hit = True
            why = f"Depends on template '{trigger_ref}@{d.template_version}'."
        elif trigger_kind == "QUALITY":
            hit = True
            why = f"Quality/reconciliation event '{trigger_ref}' affects release."

        if hit:
            rid = d.recurring_id.value
            affected.append(rid)
            reasons[rid] = why
            if trigger_kind in {"METRIC", "MODEL", "TEMPLATE"} and d.dependency_policy in {
                DependencyVersionPolicy.PINNED_VERSION,
                DependencyVersionPolicy.EXPLICIT_UPDATE_REQUIRED,
            }:
                explicit_update.append(rid)

    return ImpactAssessmentResult(
        trigger_kind=trigger_kind,
        trigger_ref=trigger_ref,
        affected_recurring_ids=tuple(sorted(affected)),
        requires_explicit_update=tuple(sorted(explicit_update)),
        reasons=reasons,
    )

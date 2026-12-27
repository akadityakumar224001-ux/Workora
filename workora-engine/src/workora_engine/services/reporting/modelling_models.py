"""Immutable domain models for RBI-3 Analytical Data Modelling & Relationship Management."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.core.status import ExceptionSeverity
from workora_engine.schema.models import InferredDataType
from workora_engine.services.reporting.models import DatasetId, SourceId
from workora_engine.services.reporting.profiling_models import PreparedDatasetId, ProfileId

_ADSET_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rads_[0-9a-f]{32}$")
_MODEL_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rmod_[0-9a-f]{32}$")
_REL_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rrel_[0-9a-f]{32}$")
_JOIN_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rjoin_[0-9a-f]{32}$")


def _req_id(value: str, pat: re.Pattern[str], label: str) -> str:
    if not isinstance(value, str) or not pat.fullmatch(value):
        raise ProcessingError(
            f"Invalid {label} format.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"label": label},
        )
    return value


@dataclass(frozen=True, slots=True)
class AnalyticalDatasetId:
    value: str

    def __post_init__(self) -> None:
        _req_id(self.value, _ADSET_ID_RE, "AnalyticalDatasetId")

    @classmethod
    def generate(cls) -> AnalyticalDatasetId:
        return cls(f"rads_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class ModelId:
    value: str

    def __post_init__(self) -> None:
        _req_id(self.value, _MODEL_ID_RE, "ModelId")

    @classmethod
    def generate(cls) -> ModelId:
        return cls(f"rmod_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class RelationshipId:
    value: str

    def __post_init__(self) -> None:
        _req_id(self.value, _REL_ID_RE, "RelationshipId")

    @classmethod
    def generate(cls) -> RelationshipId:
        return cls(f"rrel_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class JoinValidationId:
    value: str

    def __post_init__(self) -> None:
        _req_id(self.value, _JOIN_ID_RE, "JoinValidationId")

    @classmethod
    def generate(cls) -> JoinValidationId:
        return cls(f"rjoin_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


class BusinessEntityType(StrEnum):
    CUSTOMER = "CUSTOMER"
    PRODUCT = "PRODUCT"
    SALES_TRANSACTION = "SALES_TRANSACTION"
    ORDER = "ORDER"
    ORDER_LINE = "ORDER_LINE"
    INVOICE = "INVOICE"
    PAYMENT = "PAYMENT"
    EMPLOYEE = "EMPLOYEE"
    DEPARTMENT = "DEPARTMENT"
    SUPPLIER = "SUPPLIER"
    INVENTORY_ITEM = "INVENTORY_ITEM"
    WAREHOUSE = "WAREHOUSE"
    ACCOUNT = "ACCOUNT"
    DATE = "DATE"
    LOCATION = "LOCATION"
    UNKNOWN = "UNKNOWN"


class KeyClassification(StrEnum):
    VERIFIED_UNIQUE = "VERIFIED_UNIQUE"
    CANDIDATE_UNIQUE = "CANDIDATE_UNIQUE"
    NON_UNIQUE = "NON_UNIQUE"
    NULL_CONTAINING = "NULL_CONTAINING"
    INVALID = "INVALID"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class RelationshipCandidateClass(StrEnum):
    EXACT_MATCH_CANDIDATE = "EXACT_MATCH_CANDIDATE"
    HIGH_CONFIDENCE_CANDIDATE = "HIGH_CONFIDENCE_CANDIDATE"
    POSSIBLE_RELATIONSHIP = "POSSIBLE_RELATIONSHIP"
    INCOMPATIBLE = "INCOMPATIBLE"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class RelationshipCardinality(StrEnum):
    ONE_TO_ONE = "ONE_TO_ONE"
    ONE_TO_MANY = "ONE_TO_MANY"
    MANY_TO_ONE = "MANY_TO_ONE"
    MANY_TO_MANY = "MANY_TO_MANY"
    UNKNOWN = "UNKNOWN"


class JoinType(StrEnum):
    LEFT = "LEFT"
    INNER = "INNER"
    FULL_RECONCILE = "FULL_RECONCILE"


class JoinValidationOutcome(StrEnum):
    SAFE = "SAFE"
    SAFE_WITH_WARNINGS = "SAFE_WITH_WARNINGS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    BLOCKED_FANOUT = "BLOCKED_FANOUT"
    BLOCKED_CARDINALITY = "BLOCKED_CARDINALITY"
    BLOCKED_INCOMPATIBLE_TYPES = "BLOCKED_INCOMPATIBLE_TYPES"


class ModelTopology(StrEnum):
    FLAT = "FLAT"
    STAR = "STAR"
    SNOWFLAKE = "SNOWFLAKE"
    MULTI_FACT = "MULTI_FACT"


class ModelStatus(StrEnum):
    DRAFT = "DRAFT"
    VALIDATING = "VALIDATING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    INVALIDATED = "INVALIDATED"
    DEPRECATED = "DEPRECATED"


class ApprovalStatus(StrEnum):
    PENDING_REVIEW = "PENDING_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class FactSubtype(StrEnum):
    TRANSACTION = "TRANSACTION"
    PERIODIC_SNAPSHOT = "PERIODIC_SNAPSHOT"
    ACCUMULATING_SNAPSHOT = "ACCUMULATING_SNAPSHOT"


class AdditivityClass(StrEnum):
    ADDITIVE = "ADDITIVE"
    SEMI_ADDITIVE = "SEMI_ADDITIVE"
    NON_ADDITIVE = "NON_ADDITIVE"


class NullKeyPolicy(StrEnum):
    REJECT = "REJECT"
    ROUTE_TO_UNKNOWN_MEMBER = "ROUTE_TO_UNKNOWN_MEMBER"
    FLAG_EXCEPTION = "FLAG_EXCEPTION"


class ScdStrategy(StrEnum):
    TYPE_0 = "TYPE_0"
    TYPE_1 = "TYPE_1"
    TYPE_2 = "TYPE_2"
    TYPE_3 = "TYPE_3"


@dataclass(frozen=True, slots=True)
class ColumnSchemaSpec:
    name: str
    original_name: str
    inferred_type: InferredDataType
    nullable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "original_name": self.original_name,
            "inferred_type": self.inferred_type.value,
            "nullable": self.nullable,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ColumnSchemaSpec:
        return cls(
            name=str(raw["name"]),
            original_name=str(raw["original_name"]),
            inferred_type=InferredDataType(str(raw["inferred_type"])),
            nullable=bool(raw.get("nullable", True)),
        )


@dataclass(frozen=True, slots=True)
class EntityAliasRule:
    entity_type: BusinessEntityType
    dataset_name_tokens: tuple[str, ...]
    key_column_tokens: tuple[str, ...]
    supporting_tokens: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EntityIdentificationResult:
    entity_type: BusinessEntityType
    evidence: tuple[str, ...]
    manual_confirmation_required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_type": self.entity_type.value,
            "evidence": list(self.evidence),
            "manual_confirmation_required": self.manual_confirmation_required,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EntityIdentificationResult:
        return cls(
            entity_type=BusinessEntityType(str(raw["entity_type"])),
            evidence=tuple(str(x) for x in raw.get("evidence", ())),
            manual_confirmation_required=bool(raw.get("manual_confirmation_required", True)),
        )


@dataclass(frozen=True, slots=True)
class GrainDeclaration:
    description: str
    key_columns: tuple[str, ...]
    is_confirmed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "description": self.description,
            "key_columns": list(self.key_columns),
            "is_confirmed": self.is_confirmed,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> GrainDeclaration:
        return cls(
            description=str(raw["description"]),
            key_columns=tuple(str(k) for k in raw.get("key_columns", ())),
            is_confirmed=bool(raw.get("is_confirmed", False)),
        )


@dataclass(frozen=True, slots=True)
class KeyAnalysisResult:
    columns: tuple[str, ...]
    is_composite: bool
    classification: KeyClassification
    total_rows: int
    null_key_rows: int
    distinct_non_null_keys: int
    duplicate_key_rows: int
    has_leading_zeros: bool
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "columns": list(self.columns),
            "is_composite": self.is_composite,
            "classification": self.classification.value,
            "total_rows": self.total_rows,
            "null_key_rows": self.null_key_rows,
            "distinct_non_null_keys": self.distinct_non_null_keys,
            "duplicate_key_rows": self.duplicate_key_rows,
            "has_leading_zeros": self.has_leading_zeros,
            "evidence": self.evidence,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> KeyAnalysisResult:
        return cls(
            columns=tuple(str(c) for c in raw.get("columns", ())),
            is_composite=bool(raw.get("is_composite", False)),
            classification=KeyClassification(str(raw["classification"])),
            total_rows=int(raw.get("total_rows", 0)),
            null_key_rows=int(raw.get("null_key_rows", 0)),
            distinct_non_null_keys=int(raw.get("distinct_non_null_keys", 0)),
            duplicate_key_rows=int(raw.get("duplicate_key_rows", 0)),
            has_leading_zeros=bool(raw.get("has_leading_zeros", False)),
            evidence=str(raw.get("evidence", "")),
        )


@dataclass(frozen=True, slots=True)
class AnalyticalDatasetRecord:
    analytical_dataset_id: AnalyticalDatasetId
    dataset_name: str
    business_description: str | None
    logical_dataset_id: DatasetId | None
    source_ids: tuple[SourceId, ...]
    source_versions: tuple[int, ...]
    source_sha256s: tuple[str, ...]
    prepared_dataset_id: PreparedDatasetId | None
    schema_version: str
    schema_fingerprint: str
    profile_id: ProfileId | None
    record_count: int
    columns: tuple[ColumnSchemaSpec, ...]
    candidate_entity: EntityIdentificationResult
    grain: GrainDeclaration | None
    candidate_keys: tuple[KeyAnalysisResult, ...]
    candidate_foreign_keys: tuple[str, ...]
    quality_indicators: dict[str, Any]
    approval_status: ApprovalStatus
    created_at: datetime
    updated_at: datetime
    compatible_for_modelling: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "analytical_dataset_id": self.analytical_dataset_id.value,
            "dataset_name": self.dataset_name,
            "business_description": self.business_description,
            "logical_dataset_id": (
                self.logical_dataset_id.value if self.logical_dataset_id else None
            ),
            "source_ids": [s.value for s in self.source_ids],
            "source_versions": list(self.source_versions),
            "source_sha256s": list(self.source_sha256s),
            "prepared_dataset_id": (
                self.prepared_dataset_id.value if self.prepared_dataset_id else None
            ),
            "schema_version": self.schema_version,
            "schema_fingerprint": self.schema_fingerprint,
            "profile_id": self.profile_id.value if self.profile_id else None,
            "record_count": self.record_count,
            "columns": [c.to_dict() for c in self.columns],
            "candidate_entity": self.candidate_entity.to_dict(),
            "grain": self.grain.to_dict() if self.grain else None,
            "candidate_keys": [k.to_dict() for k in self.candidate_keys],
            "candidate_foreign_keys": list(self.candidate_foreign_keys),
            "quality_indicators": dict(self.quality_indicators),
            "approval_status": self.approval_status.value,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "compatible_for_modelling": self.compatible_for_modelling,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> AnalyticalDatasetRecord:
        return cls(
            analytical_dataset_id=AnalyticalDatasetId(str(raw["analytical_dataset_id"])),
            dataset_name=str(raw["dataset_name"]),
            business_description=(
                str(raw["business_description"]) if raw.get("business_description") else None
            ),
            logical_dataset_id=(
                DatasetId(str(raw["logical_dataset_id"]))
                if raw.get("logical_dataset_id")
                else None
            ),
            source_ids=tuple(SourceId(str(s)) for s in raw.get("source_ids", ())),
            source_versions=tuple(int(v) for v in raw.get("source_versions", ())),
            source_sha256s=tuple(str(h) for h in raw.get("source_sha256s", ())),
            prepared_dataset_id=(
                PreparedDatasetId(str(raw["prepared_dataset_id"]))
                if raw.get("prepared_dataset_id")
                else None
            ),
            schema_version=str(raw["schema_version"]),
            schema_fingerprint=str(raw["schema_fingerprint"]),
            profile_id=ProfileId(str(raw["profile_id"])) if raw.get("profile_id") else None,
            record_count=int(raw.get("record_count", 0)),
            columns=tuple(ColumnSchemaSpec.from_dict(c) for c in raw.get("columns", ())),
            candidate_entity=EntityIdentificationResult.from_dict(raw["candidate_entity"]),
            grain=GrainDeclaration.from_dict(raw["grain"]) if raw.get("grain") else None,
            candidate_keys=tuple(
                KeyAnalysisResult.from_dict(k) for k in raw.get("candidate_keys", ())
            ),
            candidate_foreign_keys=tuple(str(f) for f in raw.get("candidate_foreign_keys", ())),
            quality_indicators=dict(raw.get("quality_indicators", {})),
            approval_status=ApprovalStatus(str(raw["approval_status"])),
            created_at=datetime.fromisoformat(str(raw["created_at"])),
            updated_at=datetime.fromisoformat(str(raw["updated_at"])),
            compatible_for_modelling=bool(raw.get("compatible_for_modelling", True)),
        )


@dataclass(frozen=True, slots=True)
class RelationshipCandidate:
    left_dataset_id: AnalyticalDatasetId
    right_dataset_id: AnalyticalDatasetId
    left_keys: tuple[str, ...]
    right_keys: tuple[str, ...]
    candidate_class: RelationshipCandidateClass
    observed_cardinality: RelationshipCardinality
    name_similarity: float
    left_overlap_ratio: float
    right_overlap_ratio: float
    unmatched_left_count: int
    unmatched_right_count: int
    left_null_key_rows: int
    right_null_key_rows: int
    type_compatible: bool
    evidence: tuple[str, ...]
    scoring_method: str = "measured_value_overlap_and_name_similarity_not_probability"

    def to_dict(self) -> dict[str, Any]:
        return {
            "left_dataset_id": self.left_dataset_id.value,
            "right_dataset_id": self.right_dataset_id.value,
            "left_keys": list(self.left_keys),
            "right_keys": list(self.right_keys),
            "candidate_class": self.candidate_class.value,
            "observed_cardinality": self.observed_cardinality.value,
            "name_similarity": round(self.name_similarity, 4),
            "left_overlap_ratio": round(self.left_overlap_ratio, 4),
            "right_overlap_ratio": round(self.right_overlap_ratio, 4),
            "unmatched_left_count": self.unmatched_left_count,
            "unmatched_right_count": self.unmatched_right_count,
            "left_null_key_rows": self.left_null_key_rows,
            "right_null_key_rows": self.right_null_key_rows,
            "type_compatible": self.type_compatible,
            "evidence": list(self.evidence),
            "scoring_method": self.scoring_method,
        }


@dataclass(frozen=True, slots=True)
class RelationshipDefinition:
    relationship_id: RelationshipId
    left_dataset_id: AnalyticalDatasetId
    right_dataset_id: AnalyticalDatasetId
    left_keys: tuple[str, ...]
    right_keys: tuple[str, ...]
    expected_cardinality: RelationshipCardinality
    join_type: JoinType = JoinType.LEFT
    null_key_policy: NullKeyPolicy = NullKeyPolicy.ROUTE_TO_UNKNOWN_MEMBER
    approval_status: ApprovalStatus = ApprovalStatus.PENDING_REVIEW
    approved_by: str | None = None
    is_active: bool = True
    role_name: str | None = None
    bridge_weight_column: str | None = None
    allow_many_to_many_bridge: bool = False
    max_row_expansion_ratio: float = 1.0

    def __post_init__(self) -> None:
        if not self.left_keys or not self.right_keys or len(self.left_keys) != len(self.right_keys):
            raise ProcessingError(
                "Relationship left_keys and right_keys must be non-empty and equal length.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_row_expansion_ratio < 1.0:
            raise ProcessingError(
                "max_row_expansion_ratio must be >= 1.0.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "relationship_id": self.relationship_id.value,
            "left_dataset_id": self.left_dataset_id.value,
            "right_dataset_id": self.right_dataset_id.value,
            "left_keys": list(self.left_keys),
            "right_keys": list(self.right_keys),
            "expected_cardinality": self.expected_cardinality.value,
            "join_type": self.join_type.value,
            "null_key_policy": self.null_key_policy.value,
            "approval_status": self.approval_status.value,
            "approved_by": self.approved_by,
            "is_active": self.is_active,
            "role_name": self.role_name,
            "bridge_weight_column": self.bridge_weight_column,
            "allow_many_to_many_bridge": self.allow_many_to_many_bridge,
            "max_row_expansion_ratio": self.max_row_expansion_ratio,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RelationshipDefinition:
        return cls(
            relationship_id=RelationshipId(str(raw["relationship_id"])),
            left_dataset_id=AnalyticalDatasetId(str(raw["left_dataset_id"])),
            right_dataset_id=AnalyticalDatasetId(str(raw["right_dataset_id"])),
            left_keys=tuple(str(k) for k in raw["left_keys"]),
            right_keys=tuple(str(k) for k in raw["right_keys"]),
            expected_cardinality=RelationshipCardinality(str(raw["expected_cardinality"])),
            join_type=JoinType(str(raw.get("join_type", JoinType.LEFT.value))),
            null_key_policy=NullKeyPolicy(
                str(raw.get("null_key_policy", NullKeyPolicy.ROUTE_TO_UNKNOWN_MEMBER.value))
            ),
            approval_status=ApprovalStatus(
                str(raw.get("approval_status", ApprovalStatus.PENDING_REVIEW.value))
            ),
            approved_by=str(raw["approved_by"]) if raw.get("approved_by") else None,
            is_active=bool(raw.get("is_active", True)),
            role_name=str(raw["role_name"]) if raw.get("role_name") else None,
            bridge_weight_column=(
                str(raw["bridge_weight_column"]) if raw.get("bridge_weight_column") else None
            ),
            allow_many_to_many_bridge=bool(raw.get("allow_many_to_many_bridge", False)),
            max_row_expansion_ratio=float(raw.get("max_row_expansion_ratio", 1.0)),
        )


@dataclass(frozen=True, slots=True)
class JoinValidationReport:
    validation_id: JoinValidationId
    relationship_id: RelationshipId
    left_row_count: int
    right_row_count: int
    projected_output_row_count: int
    matched_left_rows: int
    unmatched_left_rows: int
    unmatched_right_keys: int
    left_duplicate_key_rows: int
    right_duplicate_key_rows: int
    left_null_key_rows: int
    right_null_key_rows: int
    expected_cardinality: RelationshipCardinality
    actual_cardinality: RelationshipCardinality
    expansion_ratio: float
    row_multiplication_detected: bool
    outcome: JoinValidationOutcome
    messages: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "validation_id": self.validation_id.value,
            "relationship_id": self.relationship_id.value,
            "left_row_count": self.left_row_count,
            "right_row_count": self.right_row_count,
            "projected_output_row_count": self.projected_output_row_count,
            "matched_left_rows": self.matched_left_rows,
            "unmatched_left_rows": self.unmatched_left_rows,
            "unmatched_right_keys": self.unmatched_right_keys,
            "left_duplicate_key_rows": self.left_duplicate_key_rows,
            "right_duplicate_key_rows": self.right_duplicate_key_rows,
            "left_null_key_rows": self.left_null_key_rows,
            "right_null_key_rows": self.right_null_key_rows,
            "expected_cardinality": self.expected_cardinality.value,
            "actual_cardinality": self.actual_cardinality.value,
            "expansion_ratio": round(self.expansion_ratio, 6),
            "row_multiplication_detected": self.row_multiplication_detected,
            "outcome": self.outcome.value,
            "messages": list(self.messages),
        }


@dataclass(frozen=True, slots=True)
class MeasureBindingSpec:
    column_name: str
    additivity: AdditivityClass
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "column_name": self.column_name,
            "additivity": self.additivity.value,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MeasureBindingSpec:
        return cls(
            column_name=str(raw["column_name"]),
            additivity=AdditivityClass(str(raw["additivity"])),
            description=str(raw.get("description", "")),
        )


@dataclass(frozen=True, slots=True)
class FactTableSpec:
    analytical_dataset_id: AnalyticalDatasetId
    name: str
    subtype: FactSubtype
    grain: GrainDeclaration
    measures: tuple[MeasureBindingSpec, ...] = ()
    time_column: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "analytical_dataset_id": self.analytical_dataset_id.value,
            "name": self.name,
            "subtype": self.subtype.value,
            "grain": self.grain.to_dict(),
            "measures": [m.to_dict() for m in self.measures],
            "time_column": self.time_column,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FactTableSpec:
        return cls(
            analytical_dataset_id=AnalyticalDatasetId(str(raw["analytical_dataset_id"])),
            name=str(raw["name"]),
            subtype=FactSubtype(str(raw["subtype"])),
            grain=GrainDeclaration.from_dict(raw["grain"]),
            measures=tuple(MeasureBindingSpec.from_dict(m) for m in raw.get("measures", ())),
            time_column=str(raw["time_column"]) if raw.get("time_column") else None,
        )


@dataclass(frozen=True, slots=True)
class HierarchySpec:
    hierarchy_id: str
    name: str
    levels: tuple[str, ...]  # Top -> Bottom e.g. ("country", "region", "state", "city")

    def __post_init__(self) -> None:
        if len(self.levels) < 2:
            raise ProcessingError(
                "Hierarchy must define at least 2 levels.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {"hierarchy_id": self.hierarchy_id, "name": self.name, "levels": list(self.levels)}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> HierarchySpec:
        return cls(
            hierarchy_id=str(raw["hierarchy_id"]),
            name=str(raw["name"]),
            levels=tuple(str(lv) for lv in raw["levels"]),
        )


@dataclass(frozen=True, slots=True)
class HierarchyValidationResult:
    hierarchy_id: str
    valid: bool
    missing_parent_count: int
    conflicting_parent_count: int
    duplicate_leaf_count: int
    cycle_detected: bool
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "hierarchy_id": self.hierarchy_id,
            "valid": self.valid,
            "missing_parent_count": self.missing_parent_count,
            "conflicting_parent_count": self.conflicting_parent_count,
            "duplicate_leaf_count": self.duplicate_leaf_count,
            "cycle_detected": self.cycle_detected,
            "issues": list(self.issues),
        }


@dataclass(frozen=True, slots=True)
class ScdConfig:
    strategy: ScdStrategy
    business_key_columns: tuple[str, ...]
    effective_from_column: str | None = None
    effective_to_column: str | None = None
    is_current_column: str | None = None
    version_column: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy.value,
            "business_key_columns": list(self.business_key_columns),
            "effective_from_column": self.effective_from_column,
            "effective_to_column": self.effective_to_column,
            "is_current_column": self.is_current_column,
            "version_column": self.version_column,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ScdConfig:
        return cls(
            strategy=ScdStrategy(str(raw["strategy"])),
            business_key_columns=tuple(str(c) for c in raw["business_key_columns"]),
            effective_from_column=(
                str(raw["effective_from_column"]) if raw.get("effective_from_column") else None
            ),
            effective_to_column=(
                str(raw["effective_to_column"]) if raw.get("effective_to_column") else None
            ),
            is_current_column=(
                str(raw["is_current_column"]) if raw.get("is_current_column") else None
            ),
            version_column=str(raw["version_column"]) if raw.get("version_column") else None,
        )


@dataclass(frozen=True, slots=True)
class ScdValidationResult:
    strategy: ScdStrategy
    valid: bool
    overlapping_interval_count: int
    invalid_interval_count: int
    multiple_current_count: int
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy.value,
            "valid": self.valid,
            "overlapping_interval_count": self.overlapping_interval_count,
            "invalid_interval_count": self.invalid_interval_count,
            "multiple_current_count": self.multiple_current_count,
            "issues": list(self.issues),
        }


@dataclass(frozen=True, slots=True)
class DimensionTableSpec:
    analytical_dataset_id: AnalyticalDatasetId
    name: str
    entity_type: BusinessEntityType
    primary_key: tuple[str, ...]
    attributes: tuple[str, ...] = ()
    hierarchies: tuple[HierarchySpec, ...] = ()
    scd: ScdConfig | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "analytical_dataset_id": self.analytical_dataset_id.value,
            "name": self.name,
            "entity_type": self.entity_type.value,
            "primary_key": list(self.primary_key),
            "attributes": list(self.attributes),
            "hierarchies": [h.to_dict() for h in self.hierarchies],
            "scd": self.scd.to_dict() if self.scd else None,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DimensionTableSpec:
        return cls(
            analytical_dataset_id=AnalyticalDatasetId(str(raw["analytical_dataset_id"])),
            name=str(raw["name"]),
            entity_type=BusinessEntityType(str(raw["entity_type"])),
            primary_key=tuple(str(k) for k in raw["primary_key"]),
            attributes=tuple(str(a) for a in raw.get("attributes", ())),
            hierarchies=tuple(HierarchySpec.from_dict(h) for h in raw.get("hierarchies", ())),
            scd=ScdConfig.from_dict(raw["scd"]) if raw.get("scd") else None,
        )


@dataclass(frozen=True, slots=True)
class DateDimensionConfig:
    start_date: date
    end_date: date
    fiscal_year_start_month: int = 1
    timezone_name: str = "UTC"
    as_of_date: date | None = None

    def __post_init__(self) -> None:
        if self.end_date < self.start_date:
            raise ProcessingError(
                "DateDimensionConfig.end_date must be >= start_date.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not (1 <= self.fiscal_year_start_month <= 12):
            raise ProcessingError(
                "fiscal_year_start_month must be in 1..12.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )


@dataclass(frozen=True, slots=True)
class DateDimensionRow:
    date_key: str
    year: int
    quarter: int
    month: int
    month_name: str
    iso_week: int
    day: int
    day_of_week: int  # 1=Mon..7=Sun
    is_weekend: bool
    month_start: str
    month_end: str
    quarter_start: str
    quarter_end: str
    year_start: str
    year_end: str
    fiscal_year: int
    fiscal_quarter: int
    fiscal_month: int
    is_partial_month: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "date_key": self.date_key,
            "year": self.year,
            "quarter": self.quarter,
            "month": self.month,
            "month_name": self.month_name,
            "iso_week": self.iso_week,
            "day": self.day,
            "day_of_week": self.day_of_week,
            "is_weekend": self.is_weekend,
            "month_start": self.month_start,
            "month_end": self.month_end,
            "quarter_start": self.quarter_start,
            "quarter_end": self.quarter_end,
            "year_start": self.year_start,
            "year_end": self.year_end,
            "fiscal_year": self.fiscal_year,
            "fiscal_quarter": self.fiscal_quarter,
            "fiscal_month": self.fiscal_month,
            "is_partial_month": self.is_partial_month,
        }


@dataclass(frozen=True, slots=True)
class ModelValidationIssue:
    severity: ExceptionSeverity
    error_code: ErrorCode | None
    component: str
    message: str
    blocking: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity.value,
            "error_code": self.error_code.value if self.error_code else None,
            "component": self.component,
            "message": self.message,
            "blocking": self.blocking,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ModelValidationIssue:
        cr = raw.get("error_code")
        return cls(
            severity=ExceptionSeverity(str(raw["severity"])),
            error_code=ErrorCode(str(cr)) if cr else None,
            component=str(raw["component"]),
            message=str(raw["message"]),
            blocking=bool(raw["blocking"]),
        )


@dataclass(frozen=True, slots=True)
class AnalyticalModelVersion:
    model_id: ModelId
    model_name: str
    model_version: str
    topology: ModelTopology
    dataset_ids: tuple[AnalyticalDatasetId, ...]
    source_versions: tuple[tuple[str, int, str], ...]  # (source_id, version, sha256)
    profile_ids: tuple[ProfileId, ...]
    facts: tuple[FactTableSpec, ...]
    dimensions: tuple[DimensionTableSpec, ...]
    relationships: tuple[RelationshipDefinition, ...]
    flat_dataset_id: AnalyticalDatasetId | None
    date_dim_config: dict[str, Any] | None
    config_fingerprint: str
    validation_issues: tuple[ModelValidationIssue, ...]
    status: ModelStatus
    approval_status: ApprovalStatus
    approved_by: str | None
    parent_model_version: str | None
    execution_id: ExecutionId
    job_id: JobId
    created_at: datetime = field(default_factory=utc_now)

    def has_blocking_issues(self) -> bool:
        return any(
            i.blocking or i.severity in {ExceptionSeverity.ERROR, ExceptionSeverity.CRITICAL}
            for i in self.validation_issues
        )

    def model_fingerprint(self) -> str:
        return canonical_sha256(
            {
                "model_name": self.model_name,
                "model_version": self.model_version,
                "topology": self.topology.value,
                "datasets": [d.value for d in self.dataset_ids],
                "sources": [list(s) for s in self.source_versions],
                "relationships": [r.to_dict() for r in self.relationships],
                "config_fingerprint": self.config_fingerprint,
            }
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id.value,
            "model_name": self.model_name,
            "model_version": self.model_version,
            "topology": self.topology.value,
            "dataset_ids": [d.value for d in self.dataset_ids],
            "source_versions": [
                {"source_id": s, "version": v, "sha256": h}
                for s, v, h in self.source_versions
            ],
            "profile_ids": [p.value for p in self.profile_ids],
            "facts": [f.to_dict() for f in self.facts],
            "dimensions": [d.to_dict() for d in self.dimensions],
            "relationships": [r.to_dict() for r in self.relationships],
            "flat_dataset_id": self.flat_dataset_id.value if self.flat_dataset_id else None,
            "date_dim_config": self.date_dim_config,
            "config_fingerprint": self.config_fingerprint,
            "validation_issues": [i.to_dict() for i in self.validation_issues],
            "status": self.status.value,
            "approval_status": self.approval_status.value,
            "approved_by": self.approved_by,
            "parent_model_version": self.parent_model_version,
            "execution_id": self.execution_id.value,
            "job_id": self.job_id.value,
            "created_at": self.created_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> AnalyticalModelVersion:
        return cls(
            model_id=ModelId(str(raw["model_id"])),
            model_name=str(raw["model_name"]),
            model_version=str(raw["model_version"]),
            topology=ModelTopology(str(raw["topology"])),
            dataset_ids=tuple(AnalyticalDatasetId(str(x)) for x in raw.get("dataset_ids", ())),
            source_versions=tuple(
                (str(x["source_id"]), int(x["version"]), str(x["sha256"]))
                for x in raw.get("source_versions", ())
            ),
            profile_ids=tuple(ProfileId(str(p)) for p in raw.get("profile_ids", ())),
            facts=tuple(FactTableSpec.from_dict(f) for f in raw.get("facts", ())),
            dimensions=tuple(DimensionTableSpec.from_dict(d) for d in raw.get("dimensions", ())),
            relationships=tuple(
                RelationshipDefinition.from_dict(r) for r in raw.get("relationships", ())
            ),
            flat_dataset_id=(
                AnalyticalDatasetId(str(raw["flat_dataset_id"]))
                if raw.get("flat_dataset_id")
                else None
            ),
            date_dim_config=(
                dict(raw["date_dim_config"])
                if isinstance(raw.get("date_dim_config"), Mapping)
                else None
            ),
            config_fingerprint=str(raw["config_fingerprint"]),
            validation_issues=tuple(
                ModelValidationIssue.from_dict(i) for i in raw.get("validation_issues", ())
            ),
            status=ModelStatus(str(raw["status"])),
            approval_status=ApprovalStatus(str(raw["approval_status"])),
            approved_by=str(raw["approved_by"]) if raw.get("approved_by") else None,
            parent_model_version=(
                str(raw["parent_model_version"]) if raw.get("parent_model_version") else None
            ),
            execution_id=ExecutionId(str(raw["execution_id"])),
            job_id=JobId(str(raw["job_id"])),
            created_at=datetime.fromisoformat(str(raw["created_at"])),
        )


@dataclass(frozen=True, slots=True)
class ModelSchemaImpactReport:
    model_id: ModelId
    model_version: str
    dataset_id: AnalyticalDatasetId
    old_schema_fingerprint: str
    new_schema_fingerprint: str
    affected_relationships: tuple[RelationshipId, ...]
    affected_facts: tuple[str, ...]
    affected_dimensions: tuple[str, ...]
    missing_key_columns: tuple[str, ...]
    requires_revalidation: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id.value,
            "model_version": self.model_version,
            "dataset_id": self.dataset_id.value,
            "old_schema_fingerprint": self.old_schema_fingerprint,
            "new_schema_fingerprint": self.new_schema_fingerprint,
            "affected_relationships": [r.value for r in self.affected_relationships],
            "affected_facts": list(self.affected_facts),
            "affected_dimensions": list(self.affected_dimensions),
            "missing_key_columns": list(self.missing_key_columns),
            "requires_revalidation": self.requires_revalidation,
        }

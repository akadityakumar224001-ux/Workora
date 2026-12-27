"""Centralised error taxonomy for the Workora processing engine.

Categories follow WORKORA-ENGINE-001 §10 (INPUT, DATA, PROCESSING,
INFRASTRUCTURE, SECURITY). Each ErrorCode also maps to the corresponding
WORKORA-TECH-001 §15.1 platform error code via PLATFORM_ERROR_CODE_MAP.

Note: This module defines Python *runtime exceptions* (`*Error`).
Record-level business/data-quality exception records belong in the future
`workora_engine.exceptions` package (Milestone E7).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Final

from workora_engine.core.logging import redact_sensitive_data


class ErrorCategory(StrEnum):
    """High-level error categories per WORKORA-ENGINE-001 §10."""

    INPUT = "INPUT"
    DATA = "DATA"
    PROCESSING = "PROCESSING"
    INFRASTRUCTURE = "INFRASTRUCTURE"
    SECURITY = "SECURITY"


class ErrorCode(StrEnum):
    """Machine-readable engine error codes."""

    # Input errors (non-retryable)
    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    CORRUPTED_FILE = "CORRUPTED_FILE"
    INVALID_CSV_STRUCTURE = "INVALID_CSV_STRUCTURE"
    CSV_PARSE_ERROR = "CSV_PARSE_ERROR"
    EXCEL_PARSE_ERROR = "EXCEL_PARSE_ERROR"
    EMPTY_FILE = "EMPTY_FILE"
    MISSING_HEADER = "MISSING_HEADER"
    DUPLICATE_HEADER = "DUPLICATE_HEADER"
    DUPLICATE_FILE = "DUPLICATE_FILE"
    MISSING_REQUIRED_COLUMNS = "MISSING_REQUIRED_COLUMNS"
    UNREADABLE_FILE = "UNREADABLE_FILE"
    PASSWORD_PROTECTED_FILE = "PASSWORD_PROTECTED_FILE"
    PDF_ENCRYPTED = "PDF_ENCRYPTED"
    PDF_PARSE_ERROR = "PDF_PARSE_ERROR"
    PDF_UNSUPPORTED_FILTER = "PDF_UNSUPPORTED_FILTER"
    PDF_PAGE_LIMIT_EXCEEDED = "PDF_PAGE_LIMIT_EXCEEDED"
    PDF_ZERO_PAGES = "PDF_ZERO_PAGES"
    OCR_LANGUAGE_UNAVAILABLE = "OCR_LANGUAGE_UNAVAILABLE"
    OCR_IMAGE_INVALID = "OCR_IMAGE_INVALID"
    IMAGE_CORRUPTED = "IMAGE_CORRUPTED"
    IMAGE_LIMIT_EXCEEDED = "IMAGE_LIMIT_EXCEEDED"
    IMAGE_UNSUPPORTED_MODE = "IMAGE_UNSUPPORTED_MODE"
    FILE_LIMIT_EXCEEDED = "FILE_LIMIT_EXCEEDED"
    INVALID_ENCODING = "INVALID_ENCODING"
    JSON_PARSE_ERROR = "JSON_PARSE_ERROR"
    JSONL_PARSE_ERROR = "JSONL_PARSE_ERROR"
    MISSING_WORKSHEET = "MISSING_WORKSHEET"
    EMPTY_WORKSHEET = "EMPTY_WORKSHEET"

    # Data errors (non-retryable)
    INVALID_DATE = "INVALID_DATE"
    INVALID_NUMERIC = "INVALID_NUMERIC"
    MISSING_MANDATORY_FIELD = "MISSING_MANDATORY_FIELD"
    CONFLICTING_RECORDS = "CONFLICTING_RECORDS"
    INVALID_IDENTIFIER = "INVALID_IDENTIFIER"
    UNEXPECTED_DATA_TYPE = "UNEXPECTED_DATA_TYPE"
    RECONCILIATION_MISMATCH = "RECONCILIATION_MISMATCH"
    QUALITY_THRESHOLD_EXCEEDED = "QUALITY_THRESHOLD_EXCEEDED"
    SCHEMA_EMPTY = "SCHEMA_EMPTY"
    DUPLICATE_COLUMN = "DUPLICATE_COLUMN"
    COLUMN_NORMALISATION_COLLISION = "COLUMN_NORMALISATION_COLLISION"
    TYPE_INFERENCE_AMBIGUOUS = "TYPE_INFERENCE_AMBIGUOUS"
    SCHEMA_INCOMPATIBLE = "SCHEMA_INCOMPATIBLE"
    MAPPING_CONFLICT = "MAPPING_CONFLICT"
    REQUIRED_FIELD_UNMAPPED = "REQUIRED_FIELD_UNMAPPED"
    SCHEMA_DRIFT_DETECTED = "SCHEMA_DRIFT_DETECTED"
    DUPLICATE_SOURCE_ID = "DUPLICATE_SOURCE_ID"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    PDF_FONT_ENCODING_ERROR = "PDF_FONT_ENCODING_ERROR"
    REFERENTIAL_INTEGRITY_FAILURE = "REFERENTIAL_INTEGRITY_FAILURE"
    CONFLICTING_SOURCE_VERSION = "CONFLICTING_SOURCE_VERSION"
    SOURCE_NOT_FOUND = "SOURCE_NOT_FOUND"
    MODEL_GRAIN_VIOLATION = "MODEL_GRAIN_VIOLATION"
    JOIN_CARDINALITY_VIOLATION = "JOIN_CARDINALITY_VIOLATION"
    JOIN_FANOUT_DETECTED = "JOIN_FANOUT_DETECTED"
    UNRESOLVED_RELATIONSHIP = "UNRESOLVED_RELATIONSHIP"
    MODEL_VALIDATION_FAILED = "MODEL_VALIDATION_FAILED"
    METRIC_CYCLE_DETECTED = "METRIC_CYCLE_DETECTED"
    METRIC_FORMULA_INVALID = "METRIC_FORMULA_INVALID"
    METRIC_ZERO_DENOMINATOR = "METRIC_ZERO_DENOMINATOR"
    FX_RATE_MISSING = "FX_RATE_MISSING"
    PARTIAL_PERIOD_UNAPPROVED = "PARTIAL_PERIOD_UNAPPROVED"

    # Processing errors (mostly non-retryable; TIMEOUT_ERROR is bounded-retryable)
    CONFIGURATION_ERROR = "CONFIGURATION_ERROR"
    TRANSFORMATION_ERROR = "TRANSFORMATION_ERROR"
    INVALID_STATE_TRANSITION = "INVALID_STATE_TRANSITION"
    CHECKPOINT_ERROR = "CHECKPOINT_ERROR"
    RESOURCE_LIMIT_EXCEEDED = "RESOURCE_LIMIT_EXCEEDED"
    TIMEOUT_ERROR = "TIMEOUT_ERROR"
    DUPLICATE_EXECUTION = "DUPLICATE_EXECUTION"
    OUTPUT_VALIDATION_ERROR = "OUTPUT_VALIDATION_ERROR"
    SCHEMA_DISCOVERY_FAILED = "SCHEMA_DISCOVERY_FAILED"
    PROFILING_RESOURCE_LIMIT = "PROFILING_RESOURCE_LIMIT"
    INVALID_QUALITY_RULE = "INVALID_QUALITY_RULE"
    OCR_EXECUTION_ERROR = "OCR_EXECUTION_ERROR"
    LAYOUT_ANALYSIS_ERROR = "LAYOUT_ANALYSIS_ERROR"
    TABLE_DETECTION_ERROR = "TABLE_DETECTION_ERROR"
    UNEXPECTED_ERROR = "UNEXPECTED_ERROR"

    # Infrastructure errors (selectively retryable)
    DISK_FULL = "DISK_FULL"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    STORAGE_UNAVAILABLE = "STORAGE_UNAVAILABLE"
    DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
    OCR_ENGINE_UNAVAILABLE = "OCR_ENGINE_UNAVAILABLE"
    OCR_RENDERER_UNAVAILABLE = "OCR_RENDERER_UNAVAILABLE"
    TEMP_CLEANUP_FAILED = "TEMP_CLEANUP_FAILED"
    PROCESS_INTERRUPTED = "PROCESS_INTERRUPTED"

    # Security errors (non-retryable; alert & halt)
    MALICIOUS_FILE_DETECTED = "MALICIOUS_FILE_DETECTED"
    ACTIVE_CONTENT_DETECTED = "ACTIVE_CONTENT_DETECTED"
    INVALID_FILE_SIGNATURE = "INVALID_FILE_SIGNATURE"
    HASH_MISMATCH = "HASH_MISMATCH"
    PATH_TRAVERSAL_DETECTED = "PATH_TRAVERSAL_DETECTED"
    ARCHIVE_BOMB_DETECTED = "ARCHIVE_BOMB_DETECTED"
    ACCESS_VIOLATION = "ACCESS_VIOLATION"
    UNSAFE_CONFIGURATION = "UNSAFE_CONFIGURATION"
    SOURCE_INTEGRITY_FAILED = "SOURCE_INTEGRITY_FAILED"
    UNSAFE_EXPRESSION_REJECTED = "UNSAFE_EXPRESSION_REJECTED"


ERROR_CODE_CATEGORY_MAP: Final[dict[ErrorCode, ErrorCategory]] = {
    ErrorCode.FILE_NOT_FOUND: ErrorCategory.INPUT,
    ErrorCode.FILE_TOO_LARGE: ErrorCategory.INPUT,
    ErrorCode.UNSUPPORTED_FORMAT: ErrorCategory.INPUT,
    ErrorCode.CORRUPTED_FILE: ErrorCategory.INPUT,
    ErrorCode.INVALID_CSV_STRUCTURE: ErrorCategory.INPUT,
    ErrorCode.CSV_PARSE_ERROR: ErrorCategory.INPUT,
    ErrorCode.EXCEL_PARSE_ERROR: ErrorCategory.INPUT,
    ErrorCode.EMPTY_FILE: ErrorCategory.INPUT,
    ErrorCode.MISSING_HEADER: ErrorCategory.INPUT,
    ErrorCode.DUPLICATE_HEADER: ErrorCategory.INPUT,
    ErrorCode.DUPLICATE_FILE: ErrorCategory.INPUT,
    ErrorCode.MISSING_REQUIRED_COLUMNS: ErrorCategory.INPUT,
    ErrorCode.UNREADABLE_FILE: ErrorCategory.INPUT,
    ErrorCode.PASSWORD_PROTECTED_FILE: ErrorCategory.INPUT,
    ErrorCode.PDF_ENCRYPTED: ErrorCategory.INPUT,
    ErrorCode.PDF_PARSE_ERROR: ErrorCategory.INPUT,
    ErrorCode.PDF_UNSUPPORTED_FILTER: ErrorCategory.INPUT,
    ErrorCode.PDF_PAGE_LIMIT_EXCEEDED: ErrorCategory.INPUT,
    ErrorCode.PDF_ZERO_PAGES: ErrorCategory.INPUT,
    ErrorCode.OCR_LANGUAGE_UNAVAILABLE: ErrorCategory.INPUT,
    ErrorCode.OCR_IMAGE_INVALID: ErrorCategory.INPUT,
    ErrorCode.IMAGE_CORRUPTED: ErrorCategory.INPUT,
    ErrorCode.IMAGE_LIMIT_EXCEEDED: ErrorCategory.INPUT,
    ErrorCode.IMAGE_UNSUPPORTED_MODE: ErrorCategory.INPUT,
    ErrorCode.FILE_LIMIT_EXCEEDED: ErrorCategory.INPUT,
    ErrorCode.INVALID_ENCODING: ErrorCategory.INPUT,
    ErrorCode.JSON_PARSE_ERROR: ErrorCategory.INPUT,
    ErrorCode.JSONL_PARSE_ERROR: ErrorCategory.INPUT,
    ErrorCode.MISSING_WORKSHEET: ErrorCategory.INPUT,
    ErrorCode.EMPTY_WORKSHEET: ErrorCategory.INPUT,
    ErrorCode.INVALID_DATE: ErrorCategory.DATA,
    ErrorCode.INVALID_NUMERIC: ErrorCategory.DATA,
    ErrorCode.MISSING_MANDATORY_FIELD: ErrorCategory.DATA,
    ErrorCode.CONFLICTING_RECORDS: ErrorCategory.DATA,
    ErrorCode.INVALID_IDENTIFIER: ErrorCategory.DATA,
    ErrorCode.UNEXPECTED_DATA_TYPE: ErrorCategory.DATA,
    ErrorCode.RECONCILIATION_MISMATCH: ErrorCategory.DATA,
    ErrorCode.QUALITY_THRESHOLD_EXCEEDED: ErrorCategory.DATA,
    ErrorCode.SCHEMA_EMPTY: ErrorCategory.DATA,
    ErrorCode.DUPLICATE_COLUMN: ErrorCategory.DATA,
    ErrorCode.COLUMN_NORMALISATION_COLLISION: ErrorCategory.DATA,
    ErrorCode.TYPE_INFERENCE_AMBIGUOUS: ErrorCategory.DATA,
    ErrorCode.SCHEMA_INCOMPATIBLE: ErrorCategory.DATA,
    ErrorCode.MAPPING_CONFLICT: ErrorCategory.DATA,
    ErrorCode.REQUIRED_FIELD_UNMAPPED: ErrorCategory.DATA,
    ErrorCode.SCHEMA_DRIFT_DETECTED: ErrorCategory.DATA,
    ErrorCode.DUPLICATE_SOURCE_ID: ErrorCategory.DATA,
    ErrorCode.CURRENCY_MISMATCH: ErrorCategory.DATA,
    ErrorCode.PDF_FONT_ENCODING_ERROR: ErrorCategory.DATA,
    ErrorCode.REFERENTIAL_INTEGRITY_FAILURE: ErrorCategory.DATA,
    ErrorCode.CONFLICTING_SOURCE_VERSION: ErrorCategory.DATA,
    ErrorCode.SOURCE_NOT_FOUND: ErrorCategory.DATA,
    ErrorCode.MODEL_GRAIN_VIOLATION: ErrorCategory.DATA,
    ErrorCode.JOIN_CARDINALITY_VIOLATION: ErrorCategory.DATA,
    ErrorCode.JOIN_FANOUT_DETECTED: ErrorCategory.DATA,
    ErrorCode.UNRESOLVED_RELATIONSHIP: ErrorCategory.DATA,
    ErrorCode.MODEL_VALIDATION_FAILED: ErrorCategory.DATA,
    ErrorCode.METRIC_CYCLE_DETECTED: ErrorCategory.DATA,
    ErrorCode.METRIC_FORMULA_INVALID: ErrorCategory.DATA,
    ErrorCode.METRIC_ZERO_DENOMINATOR: ErrorCategory.DATA,
    ErrorCode.FX_RATE_MISSING: ErrorCategory.DATA,
    ErrorCode.PARTIAL_PERIOD_UNAPPROVED: ErrorCategory.DATA,
    ErrorCode.CONFIGURATION_ERROR: ErrorCategory.PROCESSING,
    ErrorCode.TRANSFORMATION_ERROR: ErrorCategory.PROCESSING,
    ErrorCode.INVALID_STATE_TRANSITION: ErrorCategory.PROCESSING,
    ErrorCode.CHECKPOINT_ERROR: ErrorCategory.PROCESSING,
    ErrorCode.RESOURCE_LIMIT_EXCEEDED: ErrorCategory.PROCESSING,
    ErrorCode.TIMEOUT_ERROR: ErrorCategory.PROCESSING,
    ErrorCode.DUPLICATE_EXECUTION: ErrorCategory.PROCESSING,
    ErrorCode.OUTPUT_VALIDATION_ERROR: ErrorCategory.PROCESSING,
    ErrorCode.SCHEMA_DISCOVERY_FAILED: ErrorCategory.PROCESSING,
    ErrorCode.PROFILING_RESOURCE_LIMIT: ErrorCategory.PROCESSING,
    ErrorCode.INVALID_QUALITY_RULE: ErrorCategory.PROCESSING,
    ErrorCode.OCR_EXECUTION_ERROR: ErrorCategory.PROCESSING,
    ErrorCode.LAYOUT_ANALYSIS_ERROR: ErrorCategory.PROCESSING,
    ErrorCode.TABLE_DETECTION_ERROR: ErrorCategory.PROCESSING,
    ErrorCode.UNEXPECTED_ERROR: ErrorCategory.PROCESSING,
    ErrorCode.DISK_FULL: ErrorCategory.INFRASTRUCTURE,
    ErrorCode.PERMISSION_DENIED: ErrorCategory.INFRASTRUCTURE,
    ErrorCode.STORAGE_UNAVAILABLE: ErrorCategory.INFRASTRUCTURE,
    ErrorCode.DATABASE_UNAVAILABLE: ErrorCategory.INFRASTRUCTURE,
    ErrorCode.OCR_ENGINE_UNAVAILABLE: ErrorCategory.INFRASTRUCTURE,
    ErrorCode.OCR_RENDERER_UNAVAILABLE: ErrorCategory.INFRASTRUCTURE,
    ErrorCode.TEMP_CLEANUP_FAILED: ErrorCategory.INFRASTRUCTURE,
    ErrorCode.PROCESS_INTERRUPTED: ErrorCategory.INFRASTRUCTURE,
    ErrorCode.MALICIOUS_FILE_DETECTED: ErrorCategory.SECURITY,
    ErrorCode.ACTIVE_CONTENT_DETECTED: ErrorCategory.SECURITY,
    ErrorCode.INVALID_FILE_SIGNATURE: ErrorCategory.SECURITY,
    ErrorCode.HASH_MISMATCH: ErrorCategory.SECURITY,
    ErrorCode.PATH_TRAVERSAL_DETECTED: ErrorCategory.SECURITY,
    ErrorCode.ARCHIVE_BOMB_DETECTED: ErrorCategory.SECURITY,
    ErrorCode.ACCESS_VIOLATION: ErrorCategory.SECURITY,
    ErrorCode.UNSAFE_CONFIGURATION: ErrorCategory.SECURITY,
    ErrorCode.SOURCE_INTEGRITY_FAILED: ErrorCategory.SECURITY,
    ErrorCode.UNSAFE_EXPRESSION_REJECTED: ErrorCategory.SECURITY,
}

# Only transient failures are eligible for automatic bounded retry.
RETRYABLE_ERROR_CODES: Final[frozenset[ErrorCode]] = frozenset(
    {
        ErrorCode.STORAGE_UNAVAILABLE,
        ErrorCode.DATABASE_UNAVAILABLE,
        ErrorCode.PROCESS_INTERRUPTED,
        ErrorCode.TIMEOUT_ERROR,
    }
)

# Compatibility mapping to WORKORA-TECH-001 §15.1 platform error categories.
PLATFORM_ERROR_CODE_MAP: Final[dict[ErrorCode, str]] = {
    ErrorCode.FILE_NOT_FOUND: "FILE_UPLOAD_ERROR",
    ErrorCode.FILE_TOO_LARGE: "FILE_UPLOAD_ERROR",
    ErrorCode.UNSUPPORTED_FORMAT: "UNSUPPORTED_FORMAT",
    ErrorCode.CORRUPTED_FILE: "VALIDATION_ERROR",
    ErrorCode.INVALID_CSV_STRUCTURE: "VALIDATION_ERROR",
    ErrorCode.CSV_PARSE_ERROR: "VALIDATION_ERROR",
    ErrorCode.EXCEL_PARSE_ERROR: "VALIDATION_ERROR",
    ErrorCode.EMPTY_FILE: "VALIDATION_ERROR",
    ErrorCode.MISSING_HEADER: "VALIDATION_ERROR",
    ErrorCode.DUPLICATE_HEADER: "VALIDATION_ERROR",
    ErrorCode.DUPLICATE_FILE: "VALIDATION_ERROR",
    ErrorCode.MISSING_REQUIRED_COLUMNS: "VALIDATION_ERROR",
    ErrorCode.UNREADABLE_FILE: "FILE_UPLOAD_ERROR",
    ErrorCode.PASSWORD_PROTECTED_FILE: "VALIDATION_ERROR",
    ErrorCode.PDF_ENCRYPTED: "VALIDATION_ERROR",
    ErrorCode.PDF_PARSE_ERROR: "VALIDATION_ERROR",
    ErrorCode.PDF_UNSUPPORTED_FILTER: "UNSUPPORTED_FORMAT",
    ErrorCode.PDF_PAGE_LIMIT_EXCEEDED: "FILE_UPLOAD_ERROR",
    ErrorCode.PDF_ZERO_PAGES: "VALIDATION_ERROR",
    ErrorCode.OCR_LANGUAGE_UNAVAILABLE: "CONFIGURATION_ERROR",
    ErrorCode.OCR_IMAGE_INVALID: "VALIDATION_ERROR",
    ErrorCode.IMAGE_CORRUPTED: "VALIDATION_ERROR",
    ErrorCode.IMAGE_LIMIT_EXCEEDED: "FILE_UPLOAD_ERROR",
    ErrorCode.IMAGE_UNSUPPORTED_MODE: "VALIDATION_ERROR",
    ErrorCode.FILE_LIMIT_EXCEEDED: "FILE_UPLOAD_ERROR",
    ErrorCode.INVALID_ENCODING: "VALIDATION_ERROR",
    ErrorCode.JSON_PARSE_ERROR: "VALIDATION_ERROR",
    ErrorCode.JSONL_PARSE_ERROR: "VALIDATION_ERROR",
    ErrorCode.MISSING_WORKSHEET: "VALIDATION_ERROR",
    ErrorCode.EMPTY_WORKSHEET: "VALIDATION_ERROR",
    ErrorCode.INVALID_DATE: "BUSINESS_RULE_FAILURE",
    ErrorCode.INVALID_NUMERIC: "BUSINESS_RULE_FAILURE",
    ErrorCode.MISSING_MANDATORY_FIELD: "BUSINESS_RULE_FAILURE",
    ErrorCode.CONFLICTING_RECORDS: "BUSINESS_RULE_FAILURE",
    ErrorCode.INVALID_IDENTIFIER: "BUSINESS_RULE_FAILURE",
    ErrorCode.UNEXPECTED_DATA_TYPE: "BUSINESS_RULE_FAILURE",
    ErrorCode.RECONCILIATION_MISMATCH: "BUSINESS_RULE_FAILURE",
    ErrorCode.QUALITY_THRESHOLD_EXCEEDED: "BUSINESS_RULE_FAILURE",
    ErrorCode.SCHEMA_EMPTY: "VALIDATION_ERROR",
    ErrorCode.DUPLICATE_COLUMN: "VALIDATION_ERROR",
    ErrorCode.COLUMN_NORMALISATION_COLLISION: "VALIDATION_ERROR",
    ErrorCode.TYPE_INFERENCE_AMBIGUOUS: "BUSINESS_RULE_FAILURE",
    ErrorCode.SCHEMA_INCOMPATIBLE: "BUSINESS_RULE_FAILURE",
    ErrorCode.MAPPING_CONFLICT: "BUSINESS_RULE_FAILURE",
    ErrorCode.REQUIRED_FIELD_UNMAPPED: "BUSINESS_RULE_FAILURE",
    ErrorCode.SCHEMA_DRIFT_DETECTED: "BUSINESS_RULE_FAILURE",
    ErrorCode.DUPLICATE_SOURCE_ID: "VALIDATION_ERROR",
    ErrorCode.CURRENCY_MISMATCH: "BUSINESS_RULE_FAILURE",
    ErrorCode.PDF_FONT_ENCODING_ERROR: "BUSINESS_RULE_FAILURE",
    ErrorCode.REFERENTIAL_INTEGRITY_FAILURE: "BUSINESS_RULE_FAILURE",
    ErrorCode.CONFLICTING_SOURCE_VERSION: "VALIDATION_ERROR",
    ErrorCode.SOURCE_NOT_FOUND: "VALIDATION_ERROR",
    ErrorCode.MODEL_GRAIN_VIOLATION: "BUSINESS_RULE_FAILURE",
    ErrorCode.JOIN_CARDINALITY_VIOLATION: "BUSINESS_RULE_FAILURE",
    ErrorCode.JOIN_FANOUT_DETECTED: "BUSINESS_RULE_FAILURE",
    ErrorCode.UNRESOLVED_RELATIONSHIP: "BUSINESS_RULE_FAILURE",
    ErrorCode.MODEL_VALIDATION_FAILED: "BUSINESS_RULE_FAILURE",
    ErrorCode.METRIC_CYCLE_DETECTED: "BUSINESS_RULE_FAILURE",
    ErrorCode.METRIC_FORMULA_INVALID: "BUSINESS_RULE_FAILURE",
    ErrorCode.METRIC_ZERO_DENOMINATOR: "BUSINESS_RULE_FAILURE",
    ErrorCode.FX_RATE_MISSING: "BUSINESS_RULE_FAILURE",
    ErrorCode.PARTIAL_PERIOD_UNAPPROVED: "BUSINESS_RULE_FAILURE",
    ErrorCode.CONFIGURATION_ERROR: "CONFIGURATION_ERROR",
    ErrorCode.TRANSFORMATION_ERROR: "PROCESSING_ERROR",
    ErrorCode.INVALID_STATE_TRANSITION: "PROCESSING_ERROR",
    ErrorCode.CHECKPOINT_ERROR: "PROCESSING_ERROR",
    ErrorCode.RESOURCE_LIMIT_EXCEEDED: "PROCESSING_ERROR",
    ErrorCode.TIMEOUT_ERROR: "TIMEOUT_ERROR",
    ErrorCode.DUPLICATE_EXECUTION: "PROCESSING_ERROR",
    ErrorCode.OUTPUT_VALIDATION_ERROR: "PROCESSING_ERROR",
    ErrorCode.SCHEMA_DISCOVERY_FAILED: "PROCESSING_ERROR",
    ErrorCode.PROFILING_RESOURCE_LIMIT: "PROCESSING_ERROR",
    ErrorCode.INVALID_QUALITY_RULE: "CONFIGURATION_ERROR",
    ErrorCode.OCR_EXECUTION_ERROR: "PROCESSING_ERROR",
    ErrorCode.LAYOUT_ANALYSIS_ERROR: "PROCESSING_ERROR",
    ErrorCode.TABLE_DETECTION_ERROR: "PROCESSING_ERROR",
    ErrorCode.UNEXPECTED_ERROR: "UNKNOWN_ERROR",
    ErrorCode.DISK_FULL: "STORAGE_ERROR",
    ErrorCode.PERMISSION_DENIED: "STORAGE_ERROR",
    ErrorCode.STORAGE_UNAVAILABLE: "STORAGE_ERROR",
    ErrorCode.DATABASE_UNAVAILABLE: "DATABASE_ERROR",
    ErrorCode.OCR_ENGINE_UNAVAILABLE: "PROCESSING_ERROR",
    ErrorCode.OCR_RENDERER_UNAVAILABLE: "PROCESSING_ERROR",
    ErrorCode.TEMP_CLEANUP_FAILED: "STORAGE_ERROR",
    ErrorCode.PROCESS_INTERRUPTED: "PROCESSING_ERROR",
    ErrorCode.MALICIOUS_FILE_DETECTED: "FILE_SECURITY_ERROR",
    ErrorCode.ACTIVE_CONTENT_DETECTED: "FILE_SECURITY_ERROR",
    ErrorCode.INVALID_FILE_SIGNATURE: "FILE_SECURITY_ERROR",
    ErrorCode.HASH_MISMATCH: "FILE_SECURITY_ERROR",
    ErrorCode.PATH_TRAVERSAL_DETECTED: "FILE_SECURITY_ERROR",
    ErrorCode.ARCHIVE_BOMB_DETECTED: "FILE_SECURITY_ERROR",
    ErrorCode.ACCESS_VIOLATION: "AUTHORIZATION_ERROR",
    ErrorCode.UNSAFE_CONFIGURATION: "CONFIGURATION_ERROR",
    ErrorCode.SOURCE_INTEGRITY_FAILED: "FILE_SECURITY_ERROR",
    ErrorCode.UNSAFE_EXPRESSION_REJECTED: "FILE_SECURITY_ERROR",
}

_DEFAULT_CUSTOMER_MESSAGES: Final[dict[ErrorCategory, str]] = {
    ErrorCategory.INPUT: "One or more submitted files could not be accepted. Please review them.",
    ErrorCategory.DATA: "Some submitted records failed data quality checks and need review.",
    ErrorCategory.PROCESSING: "Processing could not be completed. Our team has been notified.",
    ErrorCategory.INFRASTRUCTURE: "A temporary system issue interrupted processing.",
    ErrorCategory.SECURITY: "A file or request was rejected by security checks.",
}


class WorkoraError(Exception):
    """Base exception for classified engine failures."""

    category: ErrorCategory = ErrorCategory.PROCESSING
    default_code: ErrorCode = ErrorCode.UNEXPECTED_ERROR

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode | None = None,
        customer_message: str | None = None,
        stage: str | None = None,
        job_id: str | None = None,
        execution_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        resolved_code = code if code is not None else self.default_code
        expected_category = ERROR_CODE_CATEGORY_MAP[resolved_code]
        if expected_category is not self.category:
            raise ValueError(
                f"ErrorCode {resolved_code.value} belongs to category "
                f"{expected_category.value}, not {self.category.value}"
            )
        super().__init__(message)
        self.code = resolved_code
        self.message = message
        self.customer_message = (
            customer_message
            if customer_message is not None
            else _DEFAULT_CUSTOMER_MESSAGES[self.category]
        )
        self.retryable = resolved_code in RETRYABLE_ERROR_CODES
        self.stage = stage
        self.job_id = job_id
        self.execution_id = execution_id
        redacted = redact_sensitive_data(details) if details is not None else {}
        self.details: dict[str, Any] = redacted if isinstance(redacted, dict) else {}

    @property
    def platform_code(self) -> str:
        """Return the mapped WORKORA-TECH-001 §15.1 platform error code."""
        return PLATFORM_ERROR_CODE_MAP[self.code]

    def to_safe_dict(self) -> dict[str, Any]:
        """Serialize only customer-safe fields (no paths, details, or stack traces)."""
        return {
            "category": self.category.value,
            "code": self.code.value,
            "message": self.customer_message,
            "retryable": self.retryable,
            "job_id": self.job_id,
            "execution_id": self.execution_id,
        }

    def to_diagnostic_dict(self) -> dict[str, Any]:
        """Serialize redacted diagnostic fields for internal logs only."""
        return {
            "category": self.category.value,
            "code": self.code.value,
            "platform_code": self.platform_code,
            "message": str(redact_sensitive_data(self.message)),
            "customer_message": self.customer_message,
            "retryable": self.retryable,
            "stage": self.stage,
            "job_id": self.job_id,
            "execution_id": self.execution_id,
            "details": self.details,
        }


class InputError(WorkoraError):
    """Error raised when an input file or payload is invalid or unsupported."""

    category = ErrorCategory.INPUT
    default_code = ErrorCode.UNREADABLE_FILE


class DataError(WorkoraError):
    """Error raised for business-data validation or reconciliation failures."""

    category = ErrorCategory.DATA
    default_code = ErrorCode.UNEXPECTED_DATA_TYPE


class ProcessingError(WorkoraError):
    """Error raised for configuration, state-machine, or processing failures."""

    category = ErrorCategory.PROCESSING
    default_code = ErrorCode.UNEXPECTED_ERROR


class InfrastructureError(WorkoraError):
    """Error raised for storage, database, permission, or runtime-env failures."""

    category = ErrorCategory.INFRASTRUCTURE
    default_code = ErrorCode.STORAGE_UNAVAILABLE


class SecurityError(WorkoraError):
    """Error raised when a security boundary or untrusted-input control triggers."""

    category = ErrorCategory.SECURITY
    default_code = ErrorCode.ACCESS_VIOLATION

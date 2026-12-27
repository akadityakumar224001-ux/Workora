"""Thread-safe concurrency and resource-quota enforcement (Milestone E8 §11 & §16)."""

from __future__ import annotations

import threading
import time
import tracemalloc
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from workora_engine.core.exceptions import ErrorCode, InputError, ProcessingError
from workora_engine.processing.models import ResourceLimits


class ResourceManager:
    """Guards concurrent jobs/stages, input quotas, intermediate bytes, and deadlines."""

    def __init__(self, limits: ResourceLimits) -> None:
        self._limits = limits
        self._job_sem = threading.BoundedSemaphore(limits.max_concurrent_jobs)
        self._stage_sem = threading.BoundedSemaphore(limits.max_concurrent_stages)
        self._lock = threading.Lock()
        self._active_jobs = 0
        self._peak_active_jobs = 0

    @property
    def limits(self) -> ResourceLimits:
        return self._limits

    @property
    def active_jobs(self) -> int:
        with self._lock:
            return self._active_jobs

    @property
    def peak_active_jobs(self) -> int:
        with self._lock:
            return self._peak_active_jobs

    @contextmanager
    def acquire_job_slot(self, *, blocking: bool = False) -> Iterator[None]:
        """Acquire a job execution slot or fail cleanly with RESOURCE_LIMIT_EXCEEDED."""
        acquired = self._job_sem.acquire(blocking=blocking)
        if not acquired:
            raise ProcessingError(
                f"Maximum concurrent jobs limit ({self._limits.max_concurrent_jobs}) reached.",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                customer_message="Processing capacity is currently full; please retry shortly.",
            )
        with self._lock:
            self._active_jobs += 1
            if self._active_jobs > self._peak_active_jobs:
                self._peak_active_jobs = self._active_jobs
        try:
            yield
        finally:
            with self._lock:
                self._active_jobs -= 1
            self._job_sem.release()

    @contextmanager
    def acquire_stage_slot(self, *, timeout_seconds: float = 30.0) -> Iterator[None]:
        acquired = self._stage_sem.acquire(timeout=timeout_seconds)
        if not acquired:
            raise ProcessingError(
                "Timed out waiting for stage concurrency slot.",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            )
        try:
            yield
        finally:
            self._stage_sem.release()

    def validate_input_paths(self, paths: Sequence[Path]) -> tuple[int, list[int]]:
        """Validate file count, per-file size, and total input size before execution."""
        if not paths:
            raise InputError(
                "No input files supplied to pipeline.",
                code=ErrorCode.EMPTY_FILE,
                customer_message="At least one input file is required.",
            )
        if len(paths) > self._limits.max_file_count:
            raise InputError(
                f"Input file count ({len(paths)}) exceeds limit ({self._limits.max_file_count}).",
                code=ErrorCode.FILE_LIMIT_EXCEEDED,
                customer_message="Too many input files submitted for one job.",
            )
        sizes: list[int] = []
        total = 0
        for p in paths:
            if not p.exists() or not p.is_file():
                raise InputError(
                    "Input file does not exist or is not a regular file.",
                    code=ErrorCode.FILE_NOT_FOUND,
                    customer_message="One or more submitted input files could not be found.",
                )
            sz = p.stat().st_size
            if sz > self._limits.max_file_size_bytes:
                raise InputError(
                    f"Input file size ({sz}) exceeds limit ({self._limits.max_file_size_bytes}).",
                    code=ErrorCode.FILE_TOO_LARGE,
                    customer_message="An input file exceeds the maximum allowed size.",
                )
            sizes.append(sz)
            total += sz
        if total > self._limits.max_total_input_bytes:
            raise InputError(
                f"Total input bytes ({total}) exceeds limit "
                f"({self._limits.max_total_input_bytes}).",
                code=ErrorCode.FILE_LIMIT_EXCEEDED,
                customer_message="Combined input files exceed the maximum allowed total size.",
            )
        return total, sizes

    def check_intermediate_bytes(self, current_bytes: int) -> None:
        if current_bytes > self._limits.max_intermediate_bytes:
            raise ProcessingError(
                f"Intermediate storage ({current_bytes} bytes) exceeded limit "
                f"({self._limits.max_intermediate_bytes}).",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            )

    def check_temp_bytes(self, current_bytes: int) -> None:
        if current_bytes > self._limits.max_temp_storage_bytes:
            raise ProcessingError(
                f"Temporary storage ({current_bytes} bytes) exceeded limit "
                f"({self._limits.max_temp_storage_bytes}).",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            )

    def check_deadline(self, deadline_monotonic: float, *, stage_name: str) -> None:
        if time.monotonic() > deadline_monotonic:
            raise ProcessingError(
                f"Execution duration exceeded limit during stage '{stage_name}'.",
                code=ErrorCode.TIMEOUT_ERROR,
                stage=stage_name,
            )

    def check_memory(self, *, stage_name: str) -> int | None:
        """Return peak traced bytes if tracing is active and enforce optional cap."""
        if not tracemalloc.is_tracing():
            return None
        current, peak = tracemalloc.get_traced_memory()
        if (
            self._limits.max_memory_bytes is not None
            and max(current, peak) > self._limits.max_memory_bytes
        ):
            raise ProcessingError(
                f"Memory limit ({self._limits.max_memory_bytes} bytes) exceeded in '{stage_name}'.",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                stage=stage_name,
            )
        return peak

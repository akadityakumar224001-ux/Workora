"""Library-agnostic protocols for DEX-2 PDF parsing, extraction, and table detection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from workora_engine.services.document_extraction.extraction_models import (
    ImageRegion,
    PageExtractionError,
    PdfExtractionConfig,
    RulingLine,
    TableCandidate,
    TextBlock,
    WordToken,
)


@dataclass(frozen=True, slots=True)
class RawPageData:
    """Intermediate page payload produced by a `PdfDocumentHandle` before layout/quality."""

    page_number: int
    width_pt: float
    height_pt: float
    rotation_deg: int
    words: tuple[WordToken, ...]
    image_regions: tuple[ImageRegion, ...]
    ruling_lines: tuple[RulingLine, ...]
    unusual_font_encoding: bool = False
    warnings: tuple[str, ...] = ()
    error: PageExtractionError | None = None


class PdfDocumentHandle(Protocol):
    """Open handle to a validated PDF allowing controlled per-page extraction."""

    @property
    def page_count(self) -> int: ...

    @property
    def is_encrypted(self) -> bool: ...

    @property
    def library_name(self) -> str: ...

    @property
    def library_version(self) -> str: ...

    def extract_page(self, page_number: int, config: PdfExtractionConfig) -> RawPageData: ...

    def close(self) -> None: ...


class PdfDocumentLoader(Protocol):
    """Replaceable loader abstraction (e.g., stdlib parser today, pypdf/pdfplumber later)."""

    def open(self, path: Path, config: PdfExtractionConfig) -> PdfDocumentHandle: ...


class TableExtractor(Protocol):
    """Replaceable structural table candidate extractor."""

    def extract_tables(
        self,
        *,
        page_number: int,
        blocks: tuple[TextBlock, ...],
        words: tuple[WordToken, ...],
        rulings: tuple[RulingLine, ...],
        config: PdfExtractionConfig,
    ) -> tuple[TableCandidate, ...]: ...

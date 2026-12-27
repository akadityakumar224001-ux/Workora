"""Replaceable provider protocols for DEX-3 PDF rendering and OCR execution."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from workora_engine.services.document_extraction.ocr_models import (
    OcrChar,
    OcrConfig,
    OcrLanguageConfig,
    OcrWord,
)


@dataclass(frozen=True, slots=True)
class RenderedPageImage:
    """Isolated temporary page image produced by a `PdfPageRenderer`."""

    page_number: int
    image_path: Path
    width_px: int
    height_px: int
    dpi: int
    color_mode: str
    sha256: str
    byte_size: int


@dataclass(frozen=True, slots=True)
class RawOcrOutput:
    """Raw output returned by an `OcrEngine` prior to layout grouping & quality assessment."""

    provider: str
    engine_version: str
    extracted_text: str
    words: tuple[OcrWord, ...]
    chars: tuple[OcrChar, ...] = ()
    warnings: tuple[str, ...] = ()


class PdfPageRenderer(Protocol):
    """Replaceable single-page PDF renderer (never renders entire large PDFs into RAM)."""

    @property
    def renderer_name(self) -> str: ...

    def is_available(self) -> bool: ...

    def render_page(
        self,
        pdf_path: Path,
        page_number: int,
        output_path: Path,
        *,
        dpi: int,
        config: OcrConfig,
    ) -> RenderedPageImage: ...


class OcrEngine(Protocol):
    """Replaceable local OCR provider abstraction (Tesseract, RapidOCR, etc.)."""

    @property
    def provider_name(self) -> str: ...

    def is_available(self) -> bool: ...

    def get_version(self) -> str: ...

    def list_languages(self) -> frozenset[str]: ...

    def recognize(
        self,
        image_path: Path,
        *,
        language: OcrLanguageConfig,
        timeout_seconds: float,
    ) -> RawOcrOutput: ...

"""DEX-3 OCR provider adapter (Tesseract CLI), lazy PDF renderer, and temp page workspace.

Security controls:
- `TesseractOcrEngine` executes `subprocess.run` with `shell=False` and validated argv only.
- Never auto-downloads language models; verifies `--list-langs` prior to running OCR.
- `PageImageWorkspace` enforces `0o700`/`0o600` isolation, temp disk limits, SHA-256 verification,
  and deterministic cleanup without masking upstream exceptions.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess  # noqa: S404
import tempfile
import threading
import time
from pathlib import Path
from typing import Final

from workora_engine.core.security import safe_rmtree_under_root
from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
)
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.services.document_extraction.extraction_models import BoundingBox
from workora_engine.services.document_extraction.ocr_interfaces import (
    RawOcrOutput,
    RenderedPageImage,
)
from workora_engine.services.document_extraction.ocr_models import (
    OcrConfig,
    OcrLanguageConfig,
    OcrWord,
)

_TESS_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"tesseract\s+([0-9]+\.[0-9]+(?:\.[0-9]+)?)")


class TesseractOcrEngine:
    """Local-first Tesseract OCR CLI adapter implementing `OcrEngine`."""

    provider_name: Final[str] = "tesseract"

    def __init__(self, binary_path: str | None = None) -> None:
        self._explicit_binary = binary_path

    def _resolve_binary(self) -> str:
        candidate = self._explicit_binary or shutil.which("tesseract")
        if not candidate:
            raise InfrastructureError(
                "Tesseract OCR binary is not installed or not found on PATH.",
                code=ErrorCode.OCR_ENGINE_UNAVAILABLE,
                customer_message="The OCR engine is currently unavailable on this host.",
            )
        return candidate

    def is_available(self) -> bool:
        try:
            self._resolve_binary()
            return True
        except InfrastructureError:
            return False

    def get_version(self) -> str:
        binary = self._resolve_binary()
        try:
            proc = subprocess.run(  # noqa: S603
                [binary, "--version"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
                shell=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise InfrastructureError(
                f"Failed to query Tesseract version: {type(exc).__name__}",
                code=ErrorCode.OCR_ENGINE_UNAVAILABLE,
            ) from exc
        combined = f"{proc.stdout}\n{proc.stderr}"
        m = _TESS_VERSION_RE.search(combined)
        return m.group(1) if m else "unknown"

    def list_languages(self) -> frozenset[str]:
        binary = self._resolve_binary()
        try:
            proc = subprocess.run(  # noqa: S603
                [binary, "--list-langs"],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
                shell=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise InfrastructureError(
                f"Failed to list Tesseract languages: {type(exc).__name__}",
                code=ErrorCode.OCR_ENGINE_UNAVAILABLE,
            ) from exc
        langs: set[str] = set()
        for line in proc.stdout.splitlines():
            clean = line.strip()
            if not clean or clean.lower().startswith("list of available"):
                continue
            langs.add(clean)
        return frozenset(langs)

    def _parse_tsv(self, tsv_text: str) -> tuple[str, tuple[OcrWord, ...]]:
        words: list[OcrWord] = []
        lines_out: dict[tuple[int, int, int], list[str]] = {}
        for row_idx, raw_line in enumerate(tsv_text.splitlines()):
            if row_idx == 0 and raw_line.startswith("level\t"):
                continue
            parts = raw_line.split("\t")
            if len(parts) < 12:
                continue
            try:
                level = int(parts[0])
                block_num = int(parts[2])
                par_num = int(parts[3])
                line_num = int(parts[4])
                word_num = int(parts[5])
                left = float(parts[6])
                top = float(parts[7])
                width = float(parts[8])
                height = float(parts[9])
                conf_raw = float(parts[10])
            except ValueError:
                continue
            text = parts[11].strip()
            if level != 5 or not text:
                continue
            conf: float | None = conf_raw if conf_raw >= 0.0 else None
            bbox = BoundingBox(left, top, left + max(0.0, width), top + max(0.0, height))
            words.append(
                OcrWord(
                    text=text,
                    bbox=bbox,
                    confidence=conf,
                    block_num=block_num,
                    line_num=line_num,
                    word_num=word_num,
                )
            )
            key = (block_num, par_num, line_num)
            lines_out.setdefault(key, []).append(text)
        ordered_text = "\n".join(
            " ".join(lines_out[k]) for k in sorted(lines_out.keys())
        )
        return ordered_text, tuple(words)

    def recognize(
        self,
        image_path: Path,
        *,
        language: OcrLanguageConfig,
        timeout_seconds: float,
    ) -> RawOcrOutput:
        binary = self._resolve_binary()
        if not image_path.exists() or not image_path.is_file():
            raise InputError(
                "OCR input image file does not exist.",
                code=ErrorCode.OCR_IMAGE_INVALID,
                customer_message="The page image could not be opened for OCR.",
            )
        installed = self.list_languages()
        missing = [lang for lang in language.languages if lang not in installed]
        if missing:
            raise InputError(
                f"Required OCR language pack(s) not installed: {', '.join(missing)}",
                code=ErrorCode.OCR_LANGUAGE_UNAVAILABLE,
                customer_message="A required OCR language model is not installed on this host.",
                details={"missing_languages": missing},
            )
        version = self.get_version()
        argv = [
            binary,
            str(image_path),
            "stdout",
            "-l",
            language.tesseract_spec,
            "--oem",
            "1",
            "--psm",
            "3",
            "tsv",
        ]
        try:
            proc = subprocess.run(  # noqa: S603
                argv,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ProcessingError(
                f"Tesseract OCR timed out after {timeout_seconds:.1f}s.",
                code=ErrorCode.TIMEOUT_ERROR,
                customer_message="OCR processing timed out for this page.",
            ) from exc
        except OSError as exc:
            raise InfrastructureError(
                f"Failed to execute Tesseract OCR: {type(exc).__name__}",
                code=ErrorCode.OCR_ENGINE_UNAVAILABLE,
            ) from exc

        if proc.returncode != 0:
            raise ProcessingError(
                f"Tesseract exited with return code {proc.returncode}.",
                code=ErrorCode.OCR_EXECUTION_ERROR,
                customer_message="OCR execution failed for this page.",
                details={"returncode": proc.returncode},
            )

        text, words = self._parse_tsv(proc.stdout)
        return RawOcrOutput(
            provider=self.provider_name,
            engine_version=version,
            extracted_text=text,
            words=words,
        )


class PyPdfium2Renderer:
    """Lazy-import `pypdfium2` single-page PDF renderer implementing `PdfPageRenderer`."""

    renderer_name: Final[str] = "pypdfium2"

    def is_available(self) -> bool:
        import importlib.util

        return importlib.util.find_spec("pypdfium2") is not None

    def render_page(
        self,
        pdf_path: Path,
        page_number: int,
        output_path: Path,
        *,
        dpi: int,
        config: OcrConfig,
    ) -> RenderedPageImage:
        if dpi <= 0 or dpi > config.max_dpi:
            raise InputError(
                f"Requested DPI ({dpi}) exceeds max_dpi ({config.max_dpi}).",
                code=ErrorCode.IMAGE_LIMIT_EXCEEDED,
            )
        if not self.is_available():
            raise InfrastructureError(
                "pypdfium2 is not installed in this environment.",
                code=ErrorCode.OCR_RENDERER_UNAVAILABLE,
                customer_message="PDF page rendering is currently unavailable on this host.",
            )
        try:
            import pypdfium2 as pdfium  # type: ignore[import-not-found]
        except ImportError as exc:
            raise InfrastructureError(
                "Failed to import pypdfium2.",
                code=ErrorCode.OCR_RENDERER_UNAVAILABLE,
            ) from exc

        try:
            doc = pdfium.PdfDocument(str(pdf_path))
            page = doc[page_number - 1]
            width_pt, height_pt = page.get_size()
            scale = dpi / 72.0
            est_w = int(round(width_pt * scale))
            est_h = int(round(height_pt * scale))
            if (
                est_w > config.max_image_width
                or est_h > config.max_image_height
                or est_w * est_h > config.max_image_pixels
            ):
                raise InputError(
                    f"Rendered page ({est_w}x{est_h}) exceeds configured pixel limits.",
                    code=ErrorCode.IMAGE_LIMIT_EXCEEDED,
                )
            bitmap = page.render(scale=scale, grayscale=True)
            pil_img = bitmap.to_pil()
            output_path.parent.mkdir(parents=True, exist_ok=True)
            pil_img.save(output_path, format="PNG")
            os.chmod(output_path, 0o600)
            sha, size = compute_sha256_file(output_path)
            return RenderedPageImage(
                page_number=page_number,
                image_path=output_path,
                width_px=int(pil_img.width),
                height_px=int(pil_img.height),
                dpi=dpi,
                color_mode="L",
                sha256=sha,
                byte_size=size,
            )
        except (InputError, InfrastructureError):
            raise
        except Exception as exc:
            raise ProcessingError(
                f"PDF page rendering failed: {type(exc).__name__}",
                code=ErrorCode.OCR_EXECUTION_ERROR,
                customer_message="Failed to render PDF page for OCR.",
            ) from exc


class PageImageWorkspace:
    """Isolated `0o700` temp workspace tracking disk budgets and safe cleanup."""

    def __init__(self, base_dir: Path, *, max_bytes: int, preserve: bool = False) -> None:
        self._max_bytes = max_bytes
        self._preserve = preserve
        self._lock = threading.Lock()
        self._current_bytes = 0
        self.peak_bytes = 0
        base_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(base_dir, 0o700)
        self._dir = Path(tempfile.mkdtemp(prefix="dex3_pages_", dir=base_dir))
        os.chmod(self._dir, 0o700)

    @property
    def root_dir(self) -> Path:
        return self._dir

    def allocate_path(self, filename: str) -> Path:
        return self._dir / filename

    def register_file(self, path: Path) -> tuple[str, int]:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise InputError(
                "Intermediate page image is not a regular file.",
                code=ErrorCode.OCR_IMAGE_INVALID,
            )
        with self._lock:
            self._current_bytes += st.st_size
            if self._current_bytes > self._max_bytes:
                raise InfrastructureError(
                    "Temporary OCR page workspace exceeded max_temp_disk_bytes.",
                    code=ErrorCode.DISK_FULL,
                    customer_message="Insufficient temporary disk space for OCR processing.",
                )
            if self._current_bytes > self.peak_bytes:
                self.peak_bytes = self._current_bytes
        sha, size = compute_sha256_file(path)
        os.chmod(path, 0o600)
        return sha, size

    def verify_file(self, path: Path, expected_sha256: str) -> None:
        if not path.exists() or path.is_symlink():
            raise InputError(
                "Intermediate page image missing or replaced by symlink.",
                code=ErrorCode.OCR_IMAGE_INVALID,
            )
        actual, _ = compute_sha256_file(path)
        if actual != expected_sha256:
            raise InputError(
                "Intermediate page image checksum mismatch (corrupted).",
                code=ErrorCode.OCR_IMAGE_INVALID,
            )

    def remove_file(self, path: Path) -> str | None:
        if self._preserve:
            return None
        try:
            if path.exists():
                size = path.stat().st_size
                path.unlink(missing_ok=True)
                with self._lock:
                    self._current_bytes = max(0, self._current_bytes - size)
            return None
        except OSError as exc:
            return f"{ErrorCode.TEMP_CLEANUP_FAILED.value}: {type(exc).__name__}"

    def cleanup_all(self) -> str | None:
        if self._preserve:
            return None
        if self._dir.exists():
            _cnt, errs = safe_rmtree_under_root(self._dir.parent, self._dir)
            if errs:
                return f"{ErrorCode.TEMP_CLEANUP_FAILED.value}: OSError"
        return None


def sha256_bytes_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def monotonic_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)

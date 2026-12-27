"""Unit tests for DEX-3 preprocessing, orientation/deskew, Tesseract adapter, and config."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
)
from workora_engine.services.document_extraction import (
    BoundingBox,
    OcrConfig,
    OcrLanguageConfig,
    OcrWord,
    PreprocessingConfig,
    PyPdfium2Renderer,
    TesseractOcrEngine,
    load_ocr_config,
)
from workora_engine.services.document_extraction.ocr_quality import compute_confidence_summary
from workora_engine.services.document_extraction.preprocessing import (
    GrayImage,
    compute_diagnostics,
    load_png_grayscale,
    preprocess_gray_image,
    rotate_arbitrary,
    save_png_grayscale,
)


def _synthetic_text_lines_image(w: int = 120, h: int = 100) -> GrayImage:
    """Create crisp horizontal synthetic text-line bars on white background."""
    px = bytearray(b"\xff" * (w * h))
    for line_y in (18, 36, 54, 72):
        for dy in range(4):
            row = (line_y + dy) * w
            for x in range(14, w - 14):
                if (x % 9) != 0:
                    px[row + x] = 20
    return GrayImage(w, h, px)


def test_preprocessing_operations_on_synthetic_scans(tmp_path: Path) -> None:
    base = _synthetic_text_lines_image()
    png_path = tmp_path / "clean.png"
    save_png_grayscale(base, png_path)
    loaded = load_png_grayscale(png_path)
    assert (loaded.width, loaded.height) == (120, 100)

    # C: EXIF 90-degree rotation swaps dimensions and records applied rotation.
    rot_img, rot_meta = preprocess_gray_image(
        base,
        PreprocessingConfig(apply_exif_orientation=True, deskew=False),
        original_orientation=6,
    )
    assert (rot_img.width, rot_img.height) == (100, 120)
    assert rot_meta.applied_rotation_deg == 90

    # D: Slightly skewed scan (+5 deg) detected and deskewed back toward horizontal.
    skewed = rotate_arbitrary(base, 5.0)
    deskewed, sk_meta = preprocess_gray_image(
        skewed, PreprocessingConfig(deskew=True, deskew_max_angle_deg=12.0)
    )
    assert abs(sk_meta.applied_skew_correction_deg - (-5.0)) <= 1.5
    from workora_engine.services.document_extraction.preprocessing import _projection_score

    assert _projection_score(deskewed, 0.0) > _projection_score(skewed, 0.0)

    # E: Blurry image has objectively lower sharpness variance.
    blur_px = bytearray(base.pixels)
    for y in range(1, base.height - 1):
        for x in range(1, base.width - 1):
            vals = [
                base.pixels[(y + dy) * base.width + (x + dx)]
                for dy in (-1, 0, 1)
                for dx in (-1, 0, 1)
            ]
            blur_px[y * base.width + x] = sum(vals) // 9
    blurred = GrayImage(base.width, base.height, blur_px)
    assert compute_diagnostics(blurred).sharpness_variance < (
        compute_diagnostics(base).sharpness_variance
    )

    # F: Noisy image (salt-and-pepper) — 3x3 median removes isolated background specks.
    noisy_px = bytearray(base.pixels)
    injected_specks: list[int] = []
    for y in range(2, base.height - 2):
        for x in range(2, base.width - 2):
            idx = y * base.width + x
            if (x + y * 3) % 37 == 0 and all(
                base.pixels[(y + dy) * base.width + (x + dx)] == 255
                for dy in (-1, 0, 1)
                for dx in (-1, 0, 1)
            ):
                noisy_px[idx] = 0
                injected_specks.append(idx)
    assert len(injected_specks) > 50
    noisy = GrayImage(base.width, base.height, noisy_px)
    denoised, dn_meta = preprocess_gray_image(
        noisy, PreprocessingConfig(noise_reduction=True, deskew=False)
    )
    assert "median_denoise_3x3" in dn_meta.operations_applied
    rem_specks = sum(1 for idx in injected_specks if denoised.pixels[idx] < 128)
    assert rem_specks == 0

    # G: Shadowed image flattened by shadow reduction.
    sh_px = bytearray(base.pixels)
    for y in range(base.height):
        for x in range(base.width):
            factor = 0.4 + 0.6 * (x / base.width)
            sh_px[y * base.width + x] = int(sh_px[y * base.width + x] * factor)
    shadowed = GrayImage(base.width, base.height, sh_px)
    _flat, sh_meta = preprocess_gray_image(
        shadowed, PreprocessingConfig(shadow_reduction=True, deskew=False)
    )
    assert sh_meta.processed_stats.mean_brightness > sh_meta.original_stats.mean_brightness

    # H: Faded low-contrast image stretched by autocontrast + Otsu binarization.
    faded_px = bytearray(150 if v > 128 else 115 for v in base.pixels)
    faded = GrayImage(base.width, base.height, faded_px)
    enhanced, en_meta = preprocess_gray_image(
        faded,
        PreprocessingConfig(
            contrast_enhance=True, binarize_mode="OTSU", target_min_width_px=240, deskew=False
        ),
    )
    assert enhanced.width == 240
    assert en_meta.processed_stats.contrast_stddev > en_meta.original_stats.contrast_stddev
    assert any(op.startswith("binarize_otsu_") for op in en_meta.operations_applied)

    # M & N: Large dimension cap & corrupted PNG rejected.
    with pytest.raises(InputError) as exc_lim:
        load_png_grayscale(png_path, max_width=50, max_height=50)
    assert exc_lim.value.code is ErrorCode.IMAGE_LIMIT_EXCEEDED

    corrupt = tmp_path / "bad.png"
    corrupt.write_bytes(b"not a png at all")
    with pytest.raises(InputError) as exc_bad:
        load_png_grayscale(corrupt)
    assert exc_bad.value.code is ErrorCode.OCR_IMAGE_INVALID


def test_tesseract_adapter_missing_binary_missing_lang_timeout_and_tsv(tmp_path: Path) -> None:
    img = tmp_path / "page.png"
    save_png_grayscale(_synthetic_text_lines_image(), img)

    # P: Unmocked Tesseract in this offline host reports OCR_ENGINE_UNAVAILABLE.
    real_engine = TesseractOcrEngine()
    assert real_engine.is_available() is False
    with pytest.raises(InfrastructureError) as exc_unavail:
        real_engine.recognize(
            img, language=OcrLanguageConfig(languages=("eng",)), timeout_seconds=5.0
        )
    assert exc_unavail.value.code is ErrorCode.OCR_ENGINE_UNAVAILABLE

    # Unmocked PyPdfium2Renderer reports OCR_RENDERER_UNAVAILABLE.
    renderer = PyPdfium2Renderer()
    assert renderer.is_available() is False
    with pytest.raises(InfrastructureError) as exc_rend:
        renderer.render_page(
            tmp_path / "x.pdf", 1, tmp_path / "o.png", dpi=150, config=OcrConfig()
        )
    assert exc_rend.value.code is ErrorCode.OCR_RENDERER_UNAVAILABLE

    # Q: Missing language model raises OCR_LANGUAGE_UNAVAILABLE (no auto-download).
    fake_tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num"
        "\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t10\t20\t40\t12\t94.5\tINVOICE\n"
        "5\t1\t1\t1\t1\t2\t60\t20\t35\t12\t91.0\t100.00\n"
    )

    def _mock_run(argv: list[str], **kwargs: object) -> MagicMock:
        assert kwargs.get("shell") is False
        m = MagicMock(returncode=0, stderr="")
        if "--list-langs" in argv:
            m.stdout = "List of available languages (1):\neng\n"
        elif "--version" in argv:
            m.stdout = "tesseract 5.3.4\n"
        else:
            m.stdout = fake_tsv
        return m

    mock_engine = TesseractOcrEngine(binary_path="/fake/tesseract")
    with patch("workora_engine.services.document_extraction.ocr_adapters.subprocess.run", side_effect=_mock_run):  # noqa: E501
        with pytest.raises(InputError) as exc_lang:
            mock_engine.recognize(
                img, language=OcrLanguageConfig(languages=("eng", "hin")), timeout_seconds=5.0
            )
        assert exc_lang.value.code is ErrorCode.OCR_LANGUAGE_UNAVAILABLE

        out = mock_engine.recognize(
            img, language=OcrLanguageConfig(languages=("eng",)), timeout_seconds=5.0
        )
        assert out.engine_version == "5.3.4"
        assert "INVOICE 100.00" in out.extracted_text
        assert len(out.words) == 2
        assert out.words[0].confidence == 94.5

    # O: Timeout maps to retryable TIMEOUT_ERROR.
    def _mock_timeout(argv: list[str], **kwargs: object) -> MagicMock:
        if "--list-langs" in argv:
            return MagicMock(returncode=0, stdout="eng\n", stderr="")
        if "--version" in argv:
            return MagicMock(returncode=0, stdout="tesseract 5.3.4\n", stderr="")
        raise subprocess.TimeoutExpired(cmd=argv, timeout=1.0)

    with patch("workora_engine.services.document_extraction.ocr_adapters.subprocess.run", side_effect=_mock_timeout):  # noqa: E501
        with pytest.raises(ProcessingError) as exc_to:
            mock_engine.recognize(
                img, language=OcrLanguageConfig(languages=("eng",)), timeout_seconds=1.0
            )
        assert exc_to.value.code is ErrorCode.TIMEOUT_ERROR
        assert exc_to.value.retryable is True


def test_language_validation_confidence_honesty_and_config_loader(tmp_path: Path) -> None:
    # Reject shell-injection-like language code and runtime model auto-download.
    with pytest.raises(ProcessingError):
        OcrLanguageConfig(languages=("eng;rm -rf /",))
    with pytest.raises(ProcessingError):
        OcrLanguageConfig(languages=("eng",), allow_model_download=True)

    # Missing provider confidence stays None / unavailable (never invented!).
    no_conf = compute_confidence_summary(
        (OcrWord("Hello", BoundingBox(0, 0, 20, 10), confidence=None),),
        low_word_threshold=60.0,
    )
    assert no_conf.confidence_available is False
    assert no_conf.mean_word_confidence is None

    # Strict JSON config loader.
    cfg_path = tmp_path / "ocr.json"
    cfg_path.write_text(
        json.dumps({"dpi": 200, "language": {"languages": ["eng", "hin"]}}), encoding="utf-8"
    )
    loaded = load_ocr_config(cfg_path)
    assert loaded.dpi == 200
    assert loaded.language.tesseract_spec == "eng+hin"

    bad = tmp_path / "bad_ocr.json"
    bad.write_text(json.dumps({"unknown_option": True}), encoding="utf-8")
    with pytest.raises(ProcessingError):
        load_ocr_config(bad)

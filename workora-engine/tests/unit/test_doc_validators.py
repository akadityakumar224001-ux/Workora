"""Unit tests for DEX-1 format detection, models, config, and binary validators."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.fixtures.doc_builders import build_jpeg, build_pdf, build_png, build_tiff
from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, InputError, ProcessingError, SecurityError
from workora_engine.ingestion.detector import detect_document_format, detect_file_format
from workora_engine.services.document_extraction import (
    DocumentFormat,
    DocumentIngestionConfig,
    DocumentValidationStatus,
    DuplicatePolicy,
    StdlibImageInspector,
    StdlibPdfInspector,
    can_document_transition,
    load_document_ingestion_config,
    validate_document_transition,
)


def test_e3_detect_file_format_still_rejects_documents_and_tiff(tmp_path: Path) -> None:
    limits = LimitsConfig(
        max_file_size_bytes=10 * 1024 * 1024,
        max_total_input_bytes=20 * 1024 * 1024,
        max_file_count=10,
        max_archive_entries=100,
        max_archive_decompressed_bytes=10 * 1024 * 1024,
        max_archive_compression_ratio=50.0,
        max_archive_nesting_depth=2,
        max_temp_storage_bytes=50 * 1024 * 1024,
        execution_timeout_seconds=60,
        max_error_rate_percent=10.0,
        csv_chunk_size_rows=1000,
    )
    tiff_path = tmp_path / "scan.tiff"
    tiff_path.write_bytes(build_tiff())
    with pytest.raises(InputError) as exc_tiff:
        detect_file_format(tiff_path, declared_filename="scan.tiff", limits=limits)
    assert exc_tiff.value.code is ErrorCode.UNSUPPORTED_FORMAT

    spoofed_csv = tmp_path / "data.csv"
    spoofed_csv.write_bytes(build_tiff())
    with pytest.raises(SecurityError) as exc_spoof:
        detect_file_format(spoofed_csv, declared_filename="data.csv", limits=limits)
    assert exc_spoof.value.code is ErrorCode.INVALID_FILE_SIGNATURE


def test_detect_document_format_accepts_all_supported_formats(tmp_path: Path) -> None:
    cases = [
        ("invoice.PDF", build_pdf(), "pdf"),
        ("photo.JPG", build_jpeg(), "jpeg"),
        ("scan.jpeg", build_jpeg(), "jpeg"),
        ("receipt.png", build_png(), "png"),
        ("page.tif", build_tiff(little_endian=True), "tiff"),
        ("multi.TIFF", build_tiff(little_endian=False), "tiff"),
    ]
    for name, content, expected in cases:
        p = tmp_path / name
        p.write_bytes(content)
        res = detect_document_format(p, declared_filename=name)
        assert res.detected_format == expected
        assert res.extension_mismatch is False


def test_detect_document_format_rejects_spoofed_polyglot_and_office(tmp_path: Path) -> None:
    # PNG masquerading as .pdf
    png_as_pdf = tmp_path / "fake.pdf"
    png_as_pdf.write_bytes(build_png())
    with pytest.raises(SecurityError) as exc:
        detect_document_format(png_as_pdf, declared_filename="fake.pdf")
    assert exc.value.code is ErrorCode.INVALID_FILE_SIGNATURE

    # ELF executable masquerading as .jpg
    elf_as_jpg = tmp_path / "virus.jpg"
    elf_as_jpg.write_bytes(b"\x7fELF\x02\x01\x01" + b"\x00" * 64)
    with pytest.raises(SecurityError) as exc_elf:
        detect_document_format(elf_as_jpg, declared_filename="virus.jpg")
    assert exc_elf.value.code is ErrorCode.INVALID_FILE_SIGNATURE

    # PDF offset header polyglot
    poly = tmp_path / "poly.pdf"
    poly.write_bytes(b"<html>hello</html>\n" + build_pdf())
    with pytest.raises(SecurityError) as exc_poly:
        detect_document_format(poly, declared_filename="poly.pdf")
    assert exc_poly.value.code is ErrorCode.INVALID_FILE_SIGNATURE

    # ZIP/OOXML rejected
    zip_doc = tmp_path / "workbook.xlsx"
    zip_doc.write_bytes(b"PK\x03\x04" + b"\x00" * 40)
    with pytest.raises(InputError) as exc_zip:
        detect_document_format(zip_doc, declared_filename="workbook.xlsx")
    assert exc_zip.value.code is ErrorCode.UNSUPPORTED_FORMAT


def test_pdf_inspector_covers_valid_encrypted_active_objstm_and_truncated(tmp_path: Path) -> None:
    cfg = DocumentIngestionConfig()
    insp = StdlibPdfInspector()

    valid = tmp_path / "valid.pdf"
    valid.write_bytes(build_pdf(num_pages=3))
    info = insp.inspect(valid, cfg)
    assert info.pdf_version == "1.4"
    assert info.page_count == 3
    assert info.page_count_exact is True
    assert info.is_encrypted is False
    assert info.has_eof_marker is True
    assert info.has_xref is True
    assert info.active_content_flags == ()

    # Encrypted inline & indirect
    enc1 = tmp_path / "enc1.pdf"
    enc1.write_bytes(build_pdf(encrypted=True))
    assert insp.inspect(enc1, cfg).is_encrypted is True

    enc2 = tmp_path / "enc2.pdf"
    enc2.write_bytes(build_pdf(encrypt_indirect=True))
    assert insp.inspect(enc2, cfg).requires_password is True

    # Active JS content
    js_pdf = tmp_path / "js.pdf"
    js_pdf.write_bytes(build_pdf(active_token="/OpenAction << /S /JavaScript /JS (alert(1)) >>"))
    js_info = insp.inspect(js_pdf, cfg)
    assert "/JavaScript" in js_info.active_content_flags
    assert "/OpenAction" in js_info.active_content_flags

    # Truncated PDF missing %%EOF
    trunc = tmp_path / "trunc.pdf"
    trunc.write_bytes(build_pdf(include_eof=False))
    assert insp.inspect(trunc, cfg).has_eof_marker is False

    # Stream containing fake /JS bytes should NOT false-positive
    img_stream = tmp_path / "img_stream.pdf"
    img_stream.write_bytes(build_pdf(extra_stream_payload=b"binary /JS /JavaScript data"))
    assert img_stream.exists()
    assert insp.inspect(img_stream, cfg).active_content_flags == ()

    # /ObjStm warning honesty
    objstm = tmp_path / "objstm.pdf"
    objstm.write_bytes(build_pdf(num_pages=0, use_objstm=True))
    os_info = insp.inspect(objstm, cfg)
    assert os_info.has_object_streams is True
    assert os_info.page_count_exact is False
    assert any("/ObjStm" in w for w in os_info.warnings)


def test_pdf_inspector_chunk_boundary_page_count(tmp_path: Path) -> None:
    cfg = DocumentIngestionConfig()
    insp = StdlibPdfInspector()
    # Pad with comment bytes so `/Type /Page` crosses the 256 KiB read chunk boundary.
    pad = b"A" * 262_080
    pdf = tmp_path / "boundary.pdf"
    pdf.write_bytes(build_pdf(num_pages=5, extra_stream_payload=pad))
    info = insp.inspect(pdf, cfg)
    assert info.page_count == 5


def test_image_inspector_png_jpeg_tiff_and_limits(tmp_path: Path) -> None:
    cfg = DocumentIngestionConfig(
        max_image_width=1000, max_image_height=1000, max_image_pixels=50000
    )
    insp = StdlibImageInspector()

    # Valid PNG
    png_p = tmp_path / "ok.png"
    png_p.write_bytes(build_png(width=20, height=10, color_type=6))
    pinfo = insp.inspect(png_p, DocumentFormat.PNG, cfg)
    assert (pinfo.width, pinfo.height, pinfo.color_mode) == (20, 10, "RGBA")

    # Bad PNG CRC
    bad_crc = tmp_path / "bad_crc.png"
    bad_crc.write_bytes(build_png(corrupt_crc=True))
    with pytest.raises(InputError) as exc_crc:
        insp.inspect(bad_crc, DocumentFormat.PNG, cfg)
    assert exc_crc.value.code is ErrorCode.IMAGE_CORRUPTED

    # PNG missing IEND
    trunc_png = tmp_path / "trunc.png"
    trunc_png.write_bytes(build_png(include_iend=False))
    with pytest.raises(InputError) as exc_tp:
        insp.inspect(trunc_png, DocumentFormat.PNG, cfg)
    assert exc_tp.value.code is ErrorCode.IMAGE_CORRUPTED

    # Decompression bomb dimensions in tiny PNG
    bomb_png = tmp_path / "bomb.png"
    bomb_png.write_bytes(build_png(width=500, height=500))  # 250k > 50k limit
    with pytest.raises(InputError) as exc_bomb:
        insp.inspect(bomb_png, DocumentFormat.PNG, cfg)
    assert exc_bomb.value.code is ErrorCode.IMAGE_LIMIT_EXCEEDED

    # Valid JPEG with EXIF rotation
    jpg_p = tmp_path / "rot.jpg"
    jpg_p.write_bytes(build_jpeg(width=100, height=80, orientation=6))
    jinfo = insp.inspect(jpg_p, DocumentFormat.JPEG, cfg)
    assert jinfo.orientation == 6
    assert any("orientation=6" in w for w in jinfo.warnings)

    # Unsupported CMYK JPEG mode
    cmyk_jpg = tmp_path / "cmyk.jpg"
    cmyk_jpg.write_bytes(build_jpeg(width=10, height=10, components=4))
    with pytest.raises(InputError) as exc_mode:
        insp.inspect(cmyk_jpg, DocumentFormat.JPEG, cfg)
    assert exc_mode.value.code is ErrorCode.IMAGE_UNSUPPORTED_MODE

    # Truncated JPEG missing EOI
    trunc_jpg = tmp_path / "trunc.jpg"
    trunc_jpg.write_bytes(build_jpeg(include_eoi=False))
    with pytest.raises(InputError) as exc_tj:
        insp.inspect(trunc_jpg, DocumentFormat.JPEG, cfg)
    assert exc_tj.value.code is ErrorCode.IMAGE_CORRUPTED

    # Multi-frame TIFF preserved (LE & BE)
    mtiff = tmp_path / "multi.tiff"
    mtiff.write_bytes(build_tiff(frames=[(20, 20), (30, 30), (40, 40)], little_endian=False))
    tinfo = insp.inspect(mtiff, DocumentFormat.TIFF, cfg)
    assert tinfo.frame_count == 3
    assert tinfo.total_pixels == 400 + 900 + 1600
    assert len(tinfo.frames) == 3

    # TIFF IFD cycle guard
    cycle_tiff = tmp_path / "cycle.tiff"
    cycle_tiff.write_bytes(build_tiff(ifd_cycle=True))
    with pytest.raises(InputError) as exc_cyc:
        insp.inspect(cycle_tiff, DocumentFormat.TIFF, cfg)
    assert exc_cyc.value.code is ErrorCode.IMAGE_CORRUPTED

    # TIFF truncated strip
    trunc_tiff = tmp_path / "trunc.tiff"
    trunc_tiff.write_bytes(build_tiff(truncate_strip=True))
    with pytest.raises(InputError) as exc_tt:
        insp.inspect(trunc_tiff, DocumentFormat.TIFF, cfg)
    assert exc_tt.value.code is ErrorCode.IMAGE_CORRUPTED

    # TIFF unsupported compression
    bad_comp = tmp_path / "comp.tiff"
    bad_comp.write_bytes(build_tiff(compression=999))
    with pytest.raises(InputError) as exc_comp:
        insp.inspect(bad_comp, DocumentFormat.TIFF, cfg)
    assert exc_comp.value.code is ErrorCode.UNSUPPORTED_FORMAT


def test_document_status_transitions_and_config_loader(tmp_path: Path) -> None:
    assert can_document_transition(
        DocumentValidationStatus.RECEIVED, DocumentValidationStatus.VALIDATING
    )
    assert not can_document_transition(
        DocumentValidationStatus.RECEIVED, DocumentValidationStatus.ACCEPTED
    )
    with pytest.raises(ProcessingError) as exc_tr:
        validate_document_transition(
            DocumentValidationStatus.QUARANTINED, DocumentValidationStatus.ACCEPTED
        )
    assert exc_tr.value.code is ErrorCode.INVALID_STATE_TRANSITION

    good_cfg = tmp_path / "dex1.json"
    good_cfg.write_text(
        json.dumps({"max_pdf_pages": 25, "duplicate_policy": "ALLOW_WITH_WARNING"}),
        encoding="utf-8",
    )
    loaded = load_document_ingestion_config(good_cfg)
    assert loaded.max_pdf_pages == 25
    assert loaded.duplicate_policy is DuplicatePolicy.ALLOW_WITH_WARNING

    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text(json.dumps({"unknown_key": 1}), encoding="utf-8")
    with pytest.raises(ProcessingError):
        load_document_ingestion_config(bad_cfg)

    bool_int_cfg = tmp_path / "bool.json"
    bool_int_cfg.write_text(json.dumps({"max_pdf_pages": True}), encoding="utf-8")
    with pytest.raises(ProcessingError):
        load_document_ingestion_config(bool_int_cfg)

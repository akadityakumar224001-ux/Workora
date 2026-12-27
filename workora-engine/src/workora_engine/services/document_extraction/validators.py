"""Replaceable PDF and image structural validators (pure-stdlib DEX-1 defaults).

Honest limitations:
- `StdlibPdfInspector` scans PDF dictionary structure without inflating compressed
  `/ObjStm` streams or decrypting encrypted PDFs. Drop in a `pypdf` adapter implementing
  `PdfInspector` once `pypdf` is approved and installed.
- `StdlibImageInspector` verifies container signatures, chunk CRCs (PNG), segment/EXIF
  headers (JPEG), multi-frame IFD chains and strip/tile bounds (TIFF), and pixel-bomb
  limits without full pixel decompression. Drop in a `Pillow` adapter implementing
  `ImageInspector` once `Pillow` is approved and installed.
"""

from __future__ import annotations

import re
import struct
import zlib
from pathlib import Path
from typing import BinaryIO, Final, Protocol

from workora_engine.core.exceptions import ErrorCode, InputError
from workora_engine.services.document_extraction.models import (
    DocumentFormat,
    DocumentIngestionConfig,
    ImageFrameInfo,
    ImageInspectionInfo,
    PdfInspectionInfo,
)

# ---------------------------------------------------------------------------
# Protocols (replaceable adapters for approved pypdf / Pillow later)
# ---------------------------------------------------------------------------


class PdfInspector(Protocol):
    """Protocol for safe PDF structural inspection (no text extraction or execution)."""

    def inspect(self, path: Path, config: DocumentIngestionConfig) -> PdfInspectionInfo: ...


class ImageInspector(Protocol):
    """Protocol for safe image header/structure inspection (no OCR or enhancement)."""

    def inspect(
        self, path: Path, detected_format: DocumentFormat, config: DocumentIngestionConfig
    ) -> ImageInspectionInfo: ...


# ---------------------------------------------------------------------------
# Pure-stdlib PDF structural inspector
# ---------------------------------------------------------------------------

_PDF_HEADER_RE: Final[re.Pattern[bytes]] = re.compile(rb"^%PDF-([12]\.\d)")
_OBJ_RE: Final[re.Pattern[bytes]] = re.compile(rb"\b\d+\s+\d+\s+obj\b")
_PAGE_DICT_RE: Final[re.Pattern[bytes]] = re.compile(rb"/Type\s*/Page(?![A-Za-z0-9_])")
_PAGES_COUNT_RE: Final[re.Pattern[bytes]] = re.compile(
    rb"/Type\s*/Pages\b[\s\S]{0,400}?/Count\s+(\d+)"
)
_PAGES_COUNT_ALT_RE: Final[re.Pattern[bytes]] = re.compile(
    rb"/Count\s+(\d+)[\s\S]{0,400}?/Type\s*/Pages\b"
)
_ENCRYPT_RE: Final[re.Pattern[bytes]] = re.compile(rb"/Encrypt\s*(?:<<|\d+\s+\d+\s+R)")
_OBJSTM_RE: Final[re.Pattern[bytes]] = re.compile(rb"/ObjStm\b")
_STREAM_START_RE: Final[re.Pattern[bytes]] = re.compile(rb"(?:[\s>])stream(?:\r\n|\n)")
_STREAM_END_RE: Final[re.Pattern[bytes]] = re.compile(rb"endstream")
_XREF_RE: Final[re.Pattern[bytes]] = re.compile(rb"(?:\bxref\b|/Type\s*/XRef\b)")
_META_VALUE_RE: Final[re.Pattern[bytes]] = re.compile(
    rb"/(Title|Author|Subject|Keywords|Creator|Producer)\s*\(([^)]{0,4096})\)"
)
_ACTIVE_CONTENT_PATTERNS: Final[tuple[tuple[str, re.Pattern[bytes]], ...]] = (
    ("/JavaScript", re.compile(rb"/JavaScript\b")),
    ("/JS", re.compile(rb"/JS\b")),
    ("/OpenAction", re.compile(rb"/OpenAction\b")),
    ("/AA", re.compile(rb"/AA\b")),
    ("/Launch", re.compile(rb"/Launch\b")),
    ("/EmbeddedFile", re.compile(rb"/EmbeddedFile\b")),
    ("/RichMedia", re.compile(rb"/RichMedia\b")),
    ("/SubmitForm", re.compile(rb"/SubmitForm\b")),
    ("/ImportData", re.compile(rb"/ImportData\b")),
)
_PDF_SCAN_CHUNK: Final[int] = 262_144
_PDF_TAIL_BYTES: Final[int] = 65_536
_PDF_OVERLAP: Final[int] = 512


def _strip_stream_payloads(buf: bytes, *, in_stream: bool) -> tuple[bytes, bool]:
    """Keep only PDF dictionary/object bytes outside `stream ... endstream` payloads."""
    out: list[bytes] = []
    pos = 0
    length = len(buf)
    while pos < length:
        if in_stream:
            end_match = _STREAM_END_RE.search(buf, pos)
            if end_match is None:
                return b"".join(out), True
            pos = end_match.end()
            in_stream = False
        else:
            start_match = _STREAM_START_RE.search(buf, pos)
            if start_match is None:
                out.append(buf[pos:])
                return b"".join(out), False
            out_end = start_match.start() + 1
            out.append(buf[pos:out_end])
            pos = start_match.end()
            in_stream = True
    return b"".join(out), in_stream


def _scan_pdf_dicts(
    dict_bytes: bytes,
    *,
    active_flags: set[str],
    unusual_flags: set[str],
    seen_meta_keys: set[str],
) -> tuple[int, int | None, bool, bool, bool, bool]:
    page_hits = len(_PAGE_DICT_RE.findall(dict_bytes))
    declared_count: int | None = None
    for pattern in (_PAGES_COUNT_RE, _PAGES_COUNT_ALT_RE):
        for match in pattern.finditer(dict_bytes):
            val = int(match.group(1))
            if declared_count is None or val > declared_count:
                declared_count = val
    is_encrypted = bool(_ENCRYPT_RE.search(dict_bytes))
    has_objstm = bool(_OBJSTM_RE.search(dict_bytes))
    has_xref = bool(_XREF_RE.search(dict_bytes))
    has_objects = bool(_OBJ_RE.search(dict_bytes)) and b"endobj" in dict_bytes
    for label, pattern in _ACTIVE_CONTENT_PATTERNS:
        if pattern.search(dict_bytes):
            active_flags.add(label)
    for meta_match in _META_VALUE_RE.finditer(dict_bytes):
        key = meta_match.group(1).decode("ascii", errors="ignore")
        raw_val = meta_match.group(2)
        if len(raw_val) > 512:
            unusual_flags.add(f"oversized_metadata:{key}")
        if b"\x00" in raw_val and key not in seen_meta_keys:
            unusual_flags.add(f"nul_byte_in_metadata:{key}")
        seen_meta_keys.add(key)
    return page_hits, declared_count, is_encrypted, has_objstm, has_xref, has_objects


class StdlibPdfInspector:
    """Pure-stdlib bounded PDF structural validator (never executes content or cracks keys)."""

    name: Final[str] = "stdlib_pdf_inspector"

    def inspect(self, path: Path, config: DocumentIngestionConfig) -> PdfInspectionInfo:
        try:
            file_size = path.stat().st_size
        except OSError as exc:
            raise InputError(
                f"Unable to stat PDF file: {type(exc).__name__}",
                code=ErrorCode.UNREADABLE_FILE,
                customer_message="The PDF file could not be read.",
            ) from exc

        if file_size == 0:
            raise InputError(
                "PDF file is zero bytes.",
                code=ErrorCode.EMPTY_FILE,
                customer_message="The submitted PDF is empty.",
            )

        warnings: list[str] = []
        active_flags: set[str] = set()
        unusual_flags: set[str] = set()
        seen_meta_keys: set[str] = set()
        page_count_hits = 0
        declared_pages: int | None = None
        is_encrypted = False
        has_objstm = False
        has_xref = False
        has_objects = False
        has_startxref = False
        has_eof = False
        trailing_after_eof = 0
        pdf_version: str | None = None
        scan_truncated = False

        max_scan = config.pdf_inspector_max_scan_bytes
        with path.open("rb") as handle:
            first_bytes = handle.read(64)
            header_match = _PDF_HEADER_RE.match(first_bytes)
            if header_match is None:
                raise InputError(
                    "PDF header '%PDF-1.x'/'%PDF-2.x' missing at byte 0.",
                    code=ErrorCode.CORRUPTED_FILE,
                    customer_message="The file does not have a valid PDF header.",
                )
            pdf_version = header_match.group(1).decode("ascii")

            handle.seek(0)
            in_stream = False
            dict_overlap = b""
            stream_overlap = b""
            bytes_read = 0
            while bytes_read < max_scan:
                remaining = max_scan - bytes_read
                chunk = handle.read(min(_PDF_SCAN_CHUNK, remaining))
                if not chunk:
                    break
                bytes_read += len(chunk)
                # Keep a small prefix overlap only to catch split `stream`/`endstream` tokens.
                raw_window = stream_overlap + chunk
                keep_tail = 16 if len(raw_window) > 16 else 0
                if bytes_read < file_size and bytes_read < max_scan and keep_tail:
                    process_slice = raw_window[:-keep_tail]
                    stream_overlap = raw_window[-keep_tail:]
                else:
                    process_slice = raw_window
                    stream_overlap = b""
                dict_bytes, in_stream = _strip_stream_payloads(process_slice, in_stream=in_stream)
                if dict_bytes:
                    combined = dict_overlap + dict_bytes
                    (
                        _p_hits,
                        decl,
                        enc,
                        objstm,
                        xref_hit,
                        obj_hit,
                    ) = _scan_pdf_dicts(
                        combined,
                        active_flags=active_flags,
                        unusual_flags=unusual_flags,
                        seen_meta_keys=seen_meta_keys,
                    )
                    # Count only matches ending past the carried-over overlap (zero double count).
                    prefix_len = len(dict_overlap)
                    for m in _PAGE_DICT_RE.finditer(combined):
                        if m.end() > prefix_len:
                            page_count_hits += 1
                    if decl is not None and (declared_pages is None or decl > declared_pages):
                        declared_pages = decl
                    is_encrypted = is_encrypted or enc
                    has_objstm = has_objstm or objstm
                    has_xref = has_xref or xref_hit
                    has_objects = has_objects or obj_hit
                    if b"startxref" in combined:
                        has_startxref = True
                    dict_overlap = combined[-_PDF_OVERLAP:]
                elif not in_stream:
                    dict_overlap = b""

            if bytes_read < file_size:
                scan_truncated = True
                warnings.append(
                    "PDF exceeded structural scan cap; dictionary inspection covered "
                    "prefix and trailer only."
                )

            tail_len = min(file_size, _PDF_TAIL_BYTES)
            handle.seek(file_size - tail_len)
            tail = handle.read(tail_len)

        eof_pos = tail.rfind(b"%%EOF")
        if eof_pos != -1:
            has_eof = True
            tail_start = eof_pos + 5
            trailing_after_eof = len(tail) - tail_start
            stripped_trailing = tail[tail_start:].strip(b"\r\n\t \x00")
            if len(stripped_trailing) > 1024:
                unusual_flags.add("large_trailing_data_after_eof")
        if b"startxref" in tail:
            has_startxref = True
        if _XREF_RE.search(tail):
            has_xref = True
        if _ENCRYPT_RE.search(tail):
            is_encrypted = True
        if scan_truncated:
            for label, pattern in _ACTIVE_CONTENT_PATTERNS:
                if pattern.search(tail):
                    active_flags.add(label)

        has_xref_structure = has_xref and has_startxref

        if pdf_version not in {"1.0", "1.1", "1.2", "1.3", "1.4", "1.5", "1.6", "1.7", "2.0"}:
            unusual_flags.add(f"unusual_pdf_version:{pdf_version}")

        if is_encrypted:
            warnings.append(
                "PDF is encrypted; internal objects cannot be inspected without credentials. "
                "Workora never attempts password cracking or encryption removal."
            )

        page_count: int | None
        page_count_exact: bool
        if is_encrypted and page_count_hits == 0 and declared_pages is None:
            page_count = None
            page_count_exact = False
        elif has_objstm and page_count_hits == 0:
            page_count = declared_pages
            page_count_exact = False
            warnings.append(
                "PDF uses compressed object streams (/ObjStm); exact page counting requires "
                "an approved pypdf parser."
            )
        else:
            page_count = page_count_hits if page_count_hits > 0 else (declared_pages or 0)
            page_count_exact = not scan_truncated and not has_objstm and not is_encrypted
            if (
                declared_pages is not None
                and page_count_hits > 0
                and declared_pages != page_count_hits
            ):
                unusual_flags.add("page_count_mismatch")
                warnings.append(
                    f"Declared /Count ({declared_pages}) differs from observed /Type /Page "
                    f"objects ({page_count_hits})."
                )

        if scan_truncated:
            page_count_exact = False

        if has_objstm and page_count_hits > 0:
            warnings.append(
                "PDF contains compressed object streams (/ObjStm); stdlib inspector cannot "
                "inspect compressed objects for hidden active content or extra pages."
            )

        return PdfInspectionInfo(
            pdf_version=pdf_version,
            page_count=page_count,
            page_count_exact=page_count_exact,
            declared_pages_count=declared_pages,
            is_encrypted=is_encrypted,
            requires_password=is_encrypted,
            has_eof_marker=has_eof,
            has_xref=has_xref_structure,
            has_objects=has_objects,
            has_object_streams=has_objstm,
            active_content_flags=tuple(sorted(active_flags)),
            unusual_metadata_flags=tuple(sorted(unusual_flags)),
            trailing_bytes_after_eof=trailing_after_eof,
            inspector_name=self.name,
            scan_truncated=scan_truncated,
            warnings=tuple(warnings),
        )


# ---------------------------------------------------------------------------
# Pure-stdlib image structural inspectors (PNG, JPEG, TIFF)
# ---------------------------------------------------------------------------

_PNG_SIGNATURE: Final[bytes] = b"\x89PNG\r\n\x1a\n"
_PNG_COLOR_TYPES: Final[dict[int, tuple[str, frozenset[int]]]] = {
    0: ("L", frozenset({1, 2, 4, 8, 16})),
    2: ("RGB", frozenset({8, 16})),
    3: ("P", frozenset({1, 2, 4, 8})),
    4: ("LA", frozenset({8, 16})),
    6: ("RGBA", frozenset({8, 16})),
}
_MAX_PNG_CHUNKS: Final[int] = 100_000
_MAX_JPEG_SEGMENTS: Final[int] = 10_000
_MAX_TIFF_IFD_ENTRIES: Final[int] = 4_096

_TIFF_SUPPORTED_COMPRESSION: Final[dict[int, str]] = {
    1: "UNCOMPRESSED",
    2: "CCITT_1D",
    3: "CCITT_G3",
    4: "CCITT_G4",
    5: "LZW",
    7: "JPEG",
    8: "DEFLATE_ADOBE",
    32773: "PACKBITS",
    32946: "DEFLATE",
}

_TIFF_TYPE_SIZES: Final[dict[int, int]] = {
    1: 1,  # BYTE
    2: 1,  # ASCII
    3: 2,  # SHORT
    4: 4,  # LONG
    5: 8,  # RATIONAL
    6: 1,  # SBYTE
    7: 1,  # UNDEFINED
    8: 2,  # SSHORT
    9: 4,  # SLONG
    10: 8,  # SRATIONAL
    11: 4,  # FLOAT
    12: 8,  # DOUBLE
}

_JPEG_SOF_MARKERS: Final[frozenset[int]] = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)
_JPEG_STANDALONE_MARKERS: Final[frozenset[int]] = frozenset(
    {0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8}
)


def _check_dimensions(
    width: int,
    height: int,
    config: DocumentIngestionConfig,
    *,
    label: str,
    cumulative_pixels: int = 0,
) -> int:
    if width <= 0 or height <= 0:
        raise InputError(
            f"{label} reports invalid non-positive dimensions ({width}x{height}).",
            code=ErrorCode.IMAGE_CORRUPTED,
            customer_message="The image file contains invalid dimensions.",
            details={"width": width, "height": height},
        )
    pixels = width * height
    if width > config.max_image_width or height > config.max_image_height:
        raise InputError(
            f"{label} dimensions ({width}x{height}) exceed configured limits "
            f"({config.max_image_width}x{config.max_image_height}).",
            code=ErrorCode.IMAGE_LIMIT_EXCEEDED,
            customer_message="The image dimensions exceed the maximum permitted limit.",
            details={"width": width, "height": height, "pixels": pixels},
        )
    if pixels > config.max_image_pixels:
        raise InputError(
            f"{label} pixel count ({pixels}) exceeds max_image_pixels ({config.max_image_pixels}).",
            code=ErrorCode.IMAGE_LIMIT_EXCEEDED,
            customer_message="The image resolution exceeds the maximum permitted limit.",
            details={"width": width, "height": height, "pixels": pixels},
        )
    total = cumulative_pixels + pixels
    if total > config.max_total_tiff_pixels:
        raise InputError(
            f"{label} cumulative pixel count ({total}) exceeds "
            f"max_total_tiff_pixels ({config.max_total_tiff_pixels}).",
            code=ErrorCode.IMAGE_LIMIT_EXCEEDED,
            customer_message="The multi-frame image exceeds the total permitted pixel limit.",
            details={"width": width, "height": height, "total_pixels": total},
        )
    return pixels


def _check_color_mode(mode: str, config: DocumentIngestionConfig, *, label: str) -> None:
    if mode not in config.allowed_color_modes:
        raise InputError(
            f"{label} color mode '{mode}' is not permitted by configuration.",
            code=ErrorCode.IMAGE_UNSUPPORTED_MODE,
            customer_message="The image color mode is not supported.",
            details={"color_mode": mode},
        )


def _read_exact(handle: BinaryIO, count: int, *, label: str) -> bytes:
    data = handle.read(count)
    if len(data) != count:
        raise InputError(
            f"Unexpected end of file while reading {label}.",
            code=ErrorCode.IMAGE_CORRUPTED,
            customer_message="The image file is truncated or corrupted.",
        )
    return data


def _inspect_png(path: Path, config: DocumentIngestionConfig) -> ImageInspectionInfo:
    file_size = path.stat().st_size
    if file_size < 33:
        raise InputError(
            "PNG file is smaller than minimum valid header + IHDR + IEND size.",
            code=ErrorCode.IMAGE_CORRUPTED,
            customer_message="The PNG image is truncated or corrupted.",
        )

    width = height = bit_depth = 0
    color_mode = ""
    saw_ihdr = False
    saw_idat = False
    saw_iend = False
    chunk_count = 0

    with path.open("rb") as handle:
        sig = _read_exact(handle, 8, label="PNG signature")
        if sig != _PNG_SIGNATURE:
            raise InputError(
                "Invalid PNG signature.",
                code=ErrorCode.IMAGE_CORRUPTED,
                customer_message="The image does not have a valid PNG signature.",
            )

        while chunk_count < _MAX_PNG_CHUNKS:
            length_raw = handle.read(4)
            if not length_raw:
                break
            if len(length_raw) != 4:
                raise InputError(
                    "Truncated PNG chunk length.",
                    code=ErrorCode.IMAGE_CORRUPTED,
                    customer_message="The PNG image is truncated or corrupted.",
                )
            (length,) = struct.unpack(">I", length_raw)
            chunk_type = _read_exact(handle, 4, label="PNG chunk type")
            chunk_count += 1

            pos = handle.tell()
            if pos + length + 4 > file_size:
                raise InputError(
                    f"PNG chunk '{chunk_type!r}' exceeds file length (truncated).",
                    code=ErrorCode.IMAGE_CORRUPTED,
                    customer_message="The PNG image is truncated or corrupted.",
                )

            crc = zlib.crc32(chunk_type)
            if chunk_type == b"IHDR":
                if saw_ihdr or length != 13:
                    raise InputError(
                        "Invalid or duplicate PNG IHDR chunk.",
                        code=ErrorCode.IMAGE_CORRUPTED,
                        customer_message="The PNG image header is corrupted.",
                    )
                ihdr = _read_exact(handle, 13, label="PNG IHDR")
                crc = zlib.crc32(ihdr, crc)
                width, height, bit_depth, color_type, comp, filt, _interlace = struct.unpack(
                    ">IIBBBBB", ihdr
                )
                if comp != 0 or filt != 0:
                    raise InputError(
                        "Unsupported PNG compression or filter method.",
                        code=ErrorCode.IMAGE_CORRUPTED,
                        customer_message="The PNG image uses unsupported header settings.",
                    )
                if color_type not in _PNG_COLOR_TYPES:
                    raise InputError(
                        f"Unsupported PNG color type: {color_type}.",
                        code=ErrorCode.IMAGE_UNSUPPORTED_MODE,
                        customer_message="The PNG color mode is not supported.",
                        details={"color_type": color_type},
                    )
                color_mode, valid_depths = _PNG_COLOR_TYPES[color_type]
                if bit_depth not in valid_depths:
                    raise InputError(
                        f"Invalid PNG bit depth {bit_depth} for color mode {color_mode}.",
                        code=ErrorCode.IMAGE_CORRUPTED,
                        customer_message="The PNG image header is corrupted.",
                    )
                _check_dimensions(width, height, config, label="PNG")
                _check_color_mode(color_mode, config, label="PNG")
                saw_ihdr = True
            else:
                if not saw_ihdr:
                    raise InputError(
                        "PNG IHDR must be the first chunk.",
                        code=ErrorCode.IMAGE_CORRUPTED,
                        customer_message="The PNG image header is invalid.",
                    )
                if chunk_type == b"IDAT":
                    saw_idat = True
                remaining = length
                while remaining > 0:
                    part = _read_exact(
                        handle, min(config.chunk_size_bytes, remaining), label="PNG chunk data"
                    )
                    crc = zlib.crc32(part, crc)
                    remaining -= len(part)

            (stored_crc,) = struct.unpack(">I", _read_exact(handle, 4, label="PNG CRC"))
            if (crc & 0xFFFFFFFF) != stored_crc:
                raise InputError(
                    f"PNG CRC mismatch in chunk {chunk_type.decode('ascii', errors='replace')}.",
                    code=ErrorCode.IMAGE_CORRUPTED,
                    customer_message="The PNG image failed integrity verification.",
                )

            if chunk_type == b"IEND":
                saw_iend = True
                break
        else:
            raise InputError(
                "PNG exceeded maximum allowed chunk count.",
                code=ErrorCode.IMAGE_LIMIT_EXCEEDED,
                customer_message="The PNG image structure exceeds permitted limits.",
            )

    if not saw_ihdr or not saw_idat or not saw_iend:
        raise InputError(
            "PNG missing required IHDR, IDAT, or IEND chunk (truncated or invalid).",
            code=ErrorCode.IMAGE_CORRUPTED,
            customer_message="The PNG image is incomplete or corrupted.",
        )

    pixels = width * height
    frame = ImageFrameInfo(
        frame_index=0,
        width=width,
        height=height,
        pixel_count=pixels,
        color_mode=color_mode,
        bit_depth=bit_depth,
        compression="DEFLATE",
        orientation=None,
    )
    return ImageInspectionInfo(
        format=DocumentFormat.PNG,
        width=width,
        height=height,
        total_pixels=pixels,
        frame_count=1,
        color_mode=color_mode,
        orientation=None,
        is_truncated=False,
        compression="DEFLATE",
        frames=(frame,),
        inspector_name="stdlib_image_inspector",
        warnings=(
            "Stdlib inspector verified PNG chunks, CRCs, headers, and pixel limits; "
            "full pixel decompression requires approved Pillow.",
        ),
    )


def _extract_exif_orientation(payload: bytes) -> int | None:
    """Safely parse Orientation tag (0x0112) from a JPEG APP1 EXIF segment."""
    if not payload.startswith(b"Exif\x00\x00"):
        return None
    tiff = payload[6:]
    if len(tiff) < 8:
        return None
    endian = "<" if tiff[:4] == b"II*\x00" else (">" if tiff[:4] == b"MM\x00*" else None)
    if endian is None:
        return None
    (ifd_offset,) = struct.unpack(f"{endian}I", tiff[4:8])
    if ifd_offset + 2 > len(tiff):
        return None
    ifd_end = ifd_offset + 2
    (entry_count,) = struct.unpack(f"{endian}H", tiff[ifd_offset:ifd_end])
    pos = ifd_end
    for _ in range(min(entry_count, 128)):
        if pos + 12 > len(tiff):
            return None
        tag_end = pos + 8
        tag, field_type, count = struct.unpack(f"{endian}HHI", tiff[pos:tag_end])
        if tag == 0x0112 and field_type == 3 and count >= 1:
            val_end = pos + 10
            (value,) = struct.unpack(f"{endian}H", tiff[tag_end:val_end])
            return value if 1 <= value <= 8 else None
        pos += 12
    return None


def _inspect_jpeg(path: Path, config: DocumentIngestionConfig) -> ImageInspectionInfo:
    file_size = path.stat().st_size
    if file_size < 4:
        raise InputError(
            "JPEG file is too small to be valid.",
            code=ErrorCode.IMAGE_CORRUPTED,
            customer_message="The JPEG image is truncated or corrupted.",
        )

    width = height = precision = 0
    color_mode = ""
    orientation: int | None = None
    saw_sof = False
    saw_sos = False
    segments = 0

    with path.open("rb") as handle:
        soi = _read_exact(handle, 2, label="JPEG SOI")
        if soi != b"\xff\xd8":
            raise InputError(
                "Invalid JPEG SOI marker.",
                code=ErrorCode.IMAGE_CORRUPTED,
                customer_message="The image does not have a valid JPEG header.",
            )

        while segments < _MAX_JPEG_SEGMENTS:
            byte = handle.read(1)
            if not byte:
                break
            if byte != b"\xff":
                raise InputError(
                    "Invalid JPEG marker alignment.",
                    code=ErrorCode.IMAGE_CORRUPTED,
                    customer_message="The JPEG image structure is corrupted.",
                )
            while byte == b"\xff":
                byte = handle.read(1)
                if not byte:
                    raise InputError(
                        "Truncated JPEG marker.",
                        code=ErrorCode.IMAGE_CORRUPTED,
                        customer_message="The JPEG image is truncated or corrupted.",
                    )
            marker = byte[0]
            segments += 1
            if marker == 0xD9:  # EOI before SOS
                break
            if marker in _JPEG_STANDALONE_MARKERS:
                continue

            seg_len_raw = _read_exact(handle, 2, label="JPEG segment length")
            (seg_len,) = struct.unpack(">H", seg_len_raw)
            if seg_len < 2 or handle.tell() + (seg_len - 2) > file_size:
                raise InputError(
                    "JPEG segment length is invalid or truncated.",
                    code=ErrorCode.IMAGE_CORRUPTED,
                    customer_message="The JPEG image is truncated or corrupted.",
                )
            payload_len = seg_len - 2

            if marker == 0xE1 and payload_len <= 131_072:
                payload = _read_exact(handle, payload_len, label="JPEG APP1")
                if orientation is None:
                    orientation = _extract_exif_orientation(payload)
            elif marker in _JPEG_SOF_MARKERS:
                if payload_len < 6:
                    raise InputError(
                        "JPEG SOF segment is truncated.",
                        code=ErrorCode.IMAGE_CORRUPTED,
                        customer_message="The JPEG image header is corrupted.",
                    )
                sof = _read_exact(handle, 6, label="JPEG SOF header")
                precision, height, width, components = struct.unpack(">BHHB", sof)
                if components == 1:
                    color_mode = "L"
                elif components == 3:
                    color_mode = "YCbCr"
                elif components == 4:
                    color_mode = "CMYK"
                else:
                    raise InputError(
                        f"Unsupported JPEG component count: {components}.",
                        code=ErrorCode.IMAGE_UNSUPPORTED_MODE,
                        customer_message="The JPEG color mode is not supported.",
                        details={"components": components},
                    )
                _check_dimensions(width, height, config, label="JPEG")
                _check_color_mode(color_mode, config, label="JPEG")
                saw_sof = True
                if payload_len > 6:
                    handle.seek(payload_len - 6, 1)
            elif marker == 0xDA:  # Start of scan
                saw_sos = True
                break
            else:
                handle.seek(payload_len, 1)
        else:
            raise InputError(
                "JPEG exceeded maximum allowed segment count.",
                code=ErrorCode.IMAGE_LIMIT_EXCEEDED,
                customer_message="The JPEG image structure exceeds permitted limits.",
            )

        handle.seek(max(0, file_size - 2))
        tail = handle.read(2)

    if not saw_sof or not saw_sos:
        raise InputError(
            "JPEG missing required SOF or SOS marker.",
            code=ErrorCode.IMAGE_CORRUPTED,
            customer_message="The JPEG image is incomplete or corrupted.",
        )
    if tail != b"\xff\xd9":
        raise InputError(
            "JPEG missing EOI marker (0xFFD9); file appears truncated.",
            code=ErrorCode.IMAGE_CORRUPTED,
            customer_message="The JPEG image is truncated or incomplete.",
        )

    pixels = width * height
    frame = ImageFrameInfo(
        frame_index=0,
        width=width,
        height=height,
        pixel_count=pixels,
        color_mode=color_mode,
        bit_depth=precision,
        compression="JPEG",
        orientation=orientation,
    )
    warnings = [
        "Stdlib inspector verified JPEG headers, EOI, EXIF orientation, and pixel limits; "
        "full pixel decode requires approved Pillow."
    ]
    if orientation is not None and orientation != 1:
        warnings.append(f"Image carries EXIF orientation={orientation} (rotation metadata).")
    return ImageInspectionInfo(
        format=DocumentFormat.JPEG,
        width=width,
        height=height,
        total_pixels=pixels,
        frame_count=1,
        color_mode=color_mode,
        orientation=orientation,
        is_truncated=False,
        compression="JPEG",
        frames=(frame,),
        inspector_name="stdlib_image_inspector",
        warnings=tuple(warnings),
    )


def _read_tiff_values(
    handle: BinaryIO,
    endian: str,
    field_type: int,
    count: int,
    raw_value_field: bytes,
    file_size: int,
) -> list[int]:
    unit_size = _TIFF_TYPE_SIZES.get(field_type)
    if unit_size is None or count <= 0:
        return []
    total_size = unit_size * count
    if total_size > file_size:
        raise InputError(
            "TIFF tag payload exceeds file size (truncated or malformed).",
            code=ErrorCode.IMAGE_CORRUPTED,
            customer_message="The TIFF image metadata is corrupted.",
        )
    fmt_char = {1: "B", 3: "H", 4: "I", 6: "b", 8: "h", 9: "i"}.get(field_type)
    if fmt_char is None:
        return []
    read_count = min(count, 2048)
    if total_size <= 4:
        raw = raw_value_field[:unit_size * read_count]
    else:
        (offset,) = struct.unpack(f"{endian}I", raw_value_field)
        if offset + unit_size * read_count > file_size:
            raise InputError(
                "TIFF tag value offset exceeds file length (truncated).",
                code=ErrorCode.IMAGE_CORRUPTED,
                customer_message="The TIFF image is truncated or corrupted.",
            )
        prev = handle.tell()
        handle.seek(offset)
        raw = _read_exact(handle, unit_size * read_count, label="TIFF tag values")
        handle.seek(prev)
    return list(struct.unpack(f"{endian}{read_count}{fmt_char}", raw))


def _resolve_tiff_mode(
    photometric: int | None, samples_per_pixel: int, bit_depth: int | None
) -> str:
    if photometric in {0, 1}:
        if bit_depth == 1 and samples_per_pixel == 1:
            return "1"
        return "LA" if samples_per_pixel == 2 else "L"
    if photometric == 2:
        return "RGBA" if samples_per_pixel >= 4 else "RGB"
    if photometric == 3:
        return "P"
    if photometric == 5:
        return "CMYK"
    if photometric == 6:
        return "YCbCr"
    return f"UNKNOWN_{photometric}"


def _inspect_tiff(path: Path, config: DocumentIngestionConfig) -> ImageInspectionInfo:
    file_size = path.stat().st_size
    if file_size < 8:
        raise InputError(
            "TIFF file is smaller than minimum header length.",
            code=ErrorCode.IMAGE_CORRUPTED,
            customer_message="The TIFF image is truncated or corrupted.",
        )

    frames: list[ImageFrameInfo] = []
    warnings: list[str] = []
    total_pixels = 0
    visited_ifds: set[int] = set()

    with path.open("rb") as handle:
        header = _read_exact(handle, 8, label="TIFF header")
        magic = header[:4]
        if magic in {b"II+\x00", b"MM\x00+"}:
            raise InputError(
                "BigTIFF format is not supported.",
                code=ErrorCode.UNSUPPORTED_FORMAT,
                customer_message="BigTIFF images are not currently supported.",
            )
        endian = "<" if magic == b"II*\x00" else (">" if magic == b"MM\x00*" else None)
        if endian is None:
            raise InputError(
                "Invalid TIFF header magic bytes.",
                code=ErrorCode.IMAGE_CORRUPTED,
                customer_message="The image does not have a valid TIFF header.",
            )
        (ifd_offset,) = struct.unpack(f"{endian}I", header[4:8])

        while ifd_offset != 0:
            if ifd_offset in visited_ifds:
                raise InputError(
                    "TIFF IFD chain contains a cycle.",
                    code=ErrorCode.IMAGE_CORRUPTED,
                    customer_message="The TIFF image structure is corrupted.",
                )
            visited_ifds.add(ifd_offset)
            if len(frames) >= config.max_tiff_frames:
                raise InputError(
                    f"TIFF frame count exceeds max_tiff_frames ({config.max_tiff_frames}).",
                    code=ErrorCode.IMAGE_LIMIT_EXCEEDED,
                    customer_message="The TIFF document contains more frames than permitted.",
                    details={"max_tiff_frames": config.max_tiff_frames},
                )
            if ifd_offset < 8 or ifd_offset + 2 > file_size:
                raise InputError(
                    "TIFF IFD offset is out of bounds (truncated).",
                    code=ErrorCode.IMAGE_CORRUPTED,
                    customer_message="The TIFF image is truncated or corrupted.",
                )
            handle.seek(ifd_offset)
            (entry_count,) = struct.unpack(
                f"{endian}H", _read_exact(handle, 2, label="TIFF IFD entry count")
            )
            if entry_count == 0 or entry_count > _MAX_TIFF_IFD_ENTRIES:
                raise InputError(
                    f"TIFF IFD entry count ({entry_count}) is invalid.",
                    code=ErrorCode.IMAGE_CORRUPTED,
                    customer_message="The TIFF image metadata is corrupted.",
                )
            if handle.tell() + entry_count * 12 + 4 > file_size:
                raise InputError(
                    "TIFF IFD entries extend past end of file (truncated).",
                    code=ErrorCode.IMAGE_CORRUPTED,
                    customer_message="The TIFF image is truncated or corrupted.",
                )

            tags: dict[int, list[int]] = {}
            for _ in range(entry_count):
                entry = _read_exact(handle, 12, label="TIFF IFD entry")
                tag, field_type, count = struct.unpack(f"{endian}HHI", entry[:8])
                if tag in {256, 257, 258, 259, 262, 273, 274, 277, 279, 324, 325}:
                    tags[tag] = _read_tiff_values(
                        handle, endian, field_type, count, entry[8:12], file_size
                    )

            (next_ifd_offset,) = struct.unpack(
                f"{endian}I", _read_exact(handle, 4, label="TIFF next IFD offset")
            )

            width = tags.get(256, [0])[0]
            height = tags.get(257, [0])[0]
            compression_code = tags.get(259, [1])[0]
            if compression_code not in _TIFF_SUPPORTED_COMPRESSION:
                raise InputError(
                    f"Unsupported TIFF compression code: {compression_code}.",
                    code=ErrorCode.UNSUPPORTED_FORMAT,
                    customer_message="The TIFF image uses an unsupported compression method.",
                    details={"compression_code": compression_code},
                )
            compression_name = _TIFF_SUPPORTED_COMPRESSION[compression_code]
            pixels = _check_dimensions(
                width,
                height,
                config,
                label=f"TIFF frame {len(frames)}",
                cumulative_pixels=total_pixels,
            )
            samples = tags.get(277, [1])[0]
            bits_list = tags.get(258, [])
            bit_depth = bits_list[0] if bits_list else None
            photometric = tags.get(262, [None])[0]
            color_mode = _resolve_tiff_mode(photometric, samples, bit_depth)
            _check_color_mode(color_mode, config, label=f"TIFF frame {len(frames)}")
            orient_vals = tags.get(274, [])
            orientation = orient_vals[0] if orient_vals else None

            # Verify strip/tile payload bounds to catch truncated image bodies.
            strip_offsets = tags.get(273, [])
            strip_counts = tags.get(279, [])
            for off, cnt in zip(strip_offsets, strip_counts, strict=False):
                if off + cnt > file_size:
                    raise InputError(
                        "TIFF strip data extends past end of file (truncated).",
                        code=ErrorCode.IMAGE_CORRUPTED,
                        customer_message="The TIFF image data is truncated or corrupted.",
                    )
            tile_offsets = tags.get(324, [])
            tile_counts = tags.get(325, [])
            for off, cnt in zip(tile_offsets, tile_counts, strict=False):
                if off + cnt > file_size:
                    raise InputError(
                        "TIFF tile data extends past end of file (truncated).",
                        code=ErrorCode.IMAGE_CORRUPTED,
                        customer_message="The TIFF image data is truncated or corrupted.",
                    )

            total_pixels += pixels
            frames.append(
                ImageFrameInfo(
                    frame_index=len(frames),
                    width=width,
                    height=height,
                    pixel_count=pixels,
                    color_mode=color_mode,
                    bit_depth=bit_depth,
                    compression=compression_name,
                    orientation=orientation,
                )
            )
            ifd_offset = next_ifd_offset

    if not frames:
        raise InputError(
            "TIFF contains zero image frames.",
            code=ErrorCode.IMAGE_CORRUPTED,
            customer_message="The TIFF image contains no readable frames.",
        )

    warnings.append(
        "Stdlib inspector verified TIFF IFDs, strip/tile bounds, compression, and pixel limits; "
        "full pixel decode requires approved Pillow."
    )
    if len(frames) > 1:
        warnings.append(
            f"Multi-frame TIFF detected ({len(frames)} frames); all frames preserved."
        )
    first = frames[0]
    if first.orientation is not None and first.orientation != 1:
        warnings.append(
            f"TIFF frame 0 carries orientation={first.orientation} (rotation metadata)."
        )

    return ImageInspectionInfo(
        format=DocumentFormat.TIFF,
        width=first.width,
        height=first.height,
        total_pixels=total_pixels,
        frame_count=len(frames),
        color_mode=first.color_mode,
        orientation=first.orientation,
        is_truncated=False,
        compression=first.compression,
        frames=tuple(frames),
        inspector_name="stdlib_image_inspector",
        warnings=tuple(warnings),
    )


class StdlibImageInspector:
    """Pure-stdlib safe structural validator for PNG, JPEG, and TIFF images."""

    name: Final[str] = "stdlib_image_inspector"

    def inspect(
        self, path: Path, detected_format: DocumentFormat, config: DocumentIngestionConfig
    ) -> ImageInspectionInfo:
        if detected_format is DocumentFormat.PNG:
            return _inspect_png(path, config)
        if detected_format is DocumentFormat.JPEG:
            return _inspect_jpeg(path, config)
        if detected_format is DocumentFormat.TIFF:
            return _inspect_tiff(path, config)
        raise InputError(
            f"Image inspector called with unsupported format: {detected_format.value}.",
            code=ErrorCode.UNSUPPORTED_FORMAT,
            customer_message="The submitted file is not a supported image format.",
        )

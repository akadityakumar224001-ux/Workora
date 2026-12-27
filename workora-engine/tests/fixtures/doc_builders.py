"""Synthetic PDF, PNG, JPEG, and TIFF builders for DEX-1 testing (no real customer data)."""

from __future__ import annotations

import struct
import zlib


def build_pdf(
    *,
    num_pages: int = 1,
    version: str = "1.4",
    encrypted: bool = False,
    encrypt_indirect: bool = False,
    active_token: str = "",
    include_eof: bool = True,
    include_xref: bool = True,
    use_objstm: bool = False,
    declared_count_override: int | None = None,
    extra_stream_payload: bytes = b"",
    trailing_bytes: bytes = b"",
    label: str = "synthetic",
) -> bytes:
    """Build a minimal deterministic synthetic PDF document."""
    objects: list[bytes] = []
    # Obj 1: Catalog
    catalog_extra = f" {active_token}" if active_token else ""
    objects.append(f"<< /Type /Catalog /Pages 2 0 R{catalog_extra} >>".encode("latin-1"))

    # Obj 2: Pages tree
    page_obj_nums = [3 + i for i in range(num_pages)]
    kids = " ".join(f"{n} 0 R" for n in page_obj_nums)
    count_val = declared_count_override if declared_count_override is not None else num_pages
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {count_val} >>".encode("latin-1"))

    # Page objects
    for i in range(num_pages):
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Note ({label}-{i}) >>".encode(
                "latin-1"
            )
        )

    if use_objstm:
        body_s = b"100 0 << /Type /Font >>"
        objects.append(
            f"<< /Type /ObjStm /N 1 /First 6 /Length {len(body_s)} >>\nstream\n".encode("latin-1")
            + body_s
            + b"\nendstream"
        )

    if extra_stream_payload:
        objects.append(
            f"<< /Length {len(extra_stream_payload)} >>\nstream\n".encode("latin-1")
            + extra_stream_payload
            + b"\nendstream"
        )

    encrypt_obj_num: int | None = None
    if encrypt_indirect:
        encrypt_obj_num = len(objects) + 1
        objects.append(b"<< /Filter /Standard /V 2 /R 3 /Length 128 /P -3904 >>")

    buf = bytearray(f"%PDF-{version}\n%\xe2\xe3\xcf\xd3\n".encode("latin-1"))
    offsets: list[int] = [0]
    for idx, obj in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf.extend(f"{idx} 0 obj\n".encode("latin-1"))
        buf.extend(obj)
        buf.extend(b"\nendobj\n")

    xref_offset = len(buf)
    if include_xref:
        buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
        buf.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    trailer_extra = ""
    if encrypted:
        trailer_extra += " /Encrypt << /Filter /Standard /V 1 /R 2 /O (abc) /U (def) /P -4 >>"
    if encrypt_obj_num is not None:
        trailer_extra += f" /Encrypt {encrypt_obj_num} 0 R"

    if include_xref:
        buf.extend(
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R{trailer_extra} >>\n"
            f"startxref\n{xref_offset}\n".encode("latin-1")
        )
    if include_eof:
        buf.extend(b"%%EOF\n")
    buf.extend(trailing_bytes)
    return bytes(buf)


def _png_chunk(chunk_type: bytes, data: bytes, *, corrupt_crc: bool = False) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    if corrupt_crc:
        crc ^= 0x12345678
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def build_png(
    *,
    width: int = 8,
    height: int = 8,
    color_type: int = 2,
    bit_depth: int = 8,
    include_iend: bool = True,
    corrupt_crc: bool = False,
    seed_byte: int = 0xAA,
) -> bytes:
    """Build a minimal synthetic PNG (supports crafted bomb dimensions without huge payload)."""
    out = bytearray(b"\x89PNG\r\n\x1a\n")
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    out.extend(_png_chunk(b"IHDR", ihdr))
    compressed = zlib.compress(bytes([0, seed_byte]))
    out.extend(_png_chunk(b"IDAT", compressed, corrupt_crc=corrupt_crc))
    if include_iend:
        out.extend(_png_chunk(b"IEND", b""))
    return bytes(out)


def _build_exif_app1(orientation: int, *, little_endian: bool = True) -> bytes:
    endian = "<" if little_endian else ">"
    magic = b"II*\x00" if little_endian else b"MM\x00*"
    tiff = bytearray(magic + struct.pack(f"{endian}I", 8))
    tiff.extend(struct.pack(f"{endian}H", 1))
    tiff.extend(struct.pack(f"{endian}HHII", 0x0112, 3, 1, 0))
    # Patch SHORT orientation value into the value field bytes [8:10]
    struct.pack_into(f"{endian}H", tiff, len(tiff) - 4, orientation)
    tiff.extend(struct.pack(f"{endian}I", 0))
    payload = b"Exif\x00\x00" + bytes(tiff)
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def build_jpeg(
    *,
    width: int = 16,
    height: int = 12,
    components: int = 3,
    orientation: int | None = None,
    include_eoi: bool = True,
    scan_bytes: bytes = b"\x11\x22\x33\x44",
) -> bytes:
    """Build a minimal synthetic JPEG container (valid SOI/APP1/SOF0/SOS/EOI markers)."""
    out = bytearray(b"\xff\xd8")
    if orientation is not None:
        out.extend(_build_exif_app1(orientation))
    sof_body = struct.pack(">BHHB", 8, height, width, components)
    for i in range(components):
        sof_body += struct.pack(">BBB", i + 1, 0x11, 0)
    out.extend(b"\xff\xc0" + struct.pack(">H", len(sof_body) + 2) + sof_body)
    sos_body = struct.pack(">B", components)
    for i in range(components):
        sos_body += struct.pack(">BB", i + 1, 0)
    sos_body += b"\x00\x3f\x00"
    out.extend(b"\xff\xda" + struct.pack(">H", len(sos_body) + 2) + sos_body)
    out.extend(scan_bytes)
    if include_eoi:
        out.extend(b"\xff\xd9")
    return bytes(out)


def build_tiff(
    *,
    frames: list[tuple[int, int]] | None = None,
    little_endian: bool = True,
    compression: int = 1,
    photometric: int = 2,
    samples_per_pixel: int = 3,
    bit_depth: int = 8,
    orientation: int = 1,
    truncate_strip: bool = False,
    ifd_cycle: bool = False,
    bigtiff: bool = False,
    strip_payload: bytes = b"\x00" * 16,
) -> bytes:
    """Build a synthetic single- or multi-frame TIFF (LE or BE)."""
    if bigtiff:
        return b"II+\x00\x08\x00\x00\x00" + b"\x00" * 32
    frame_list = frames if frames is not None else [(16, 16)]
    endian = "<" if little_endian else ">"
    magic = b"II*\x00" if little_endian else b"MM\x00*"

    strip_byte_count = len(strip_payload) + (5000 if truncate_strip else 0)
    out_fixed = bytearray(magic + struct.pack(f"{endian}I", 8))
    ifd_size = 2 + 9 * 12 + 4
    real_strip_offset = 8 + len(frame_list) * ifd_size
    for idx, (w, h) in enumerate(frame_list):
        cur_pos = len(out_fixed)
        next_ifd = (
            cur_pos
            if ifd_cycle
            else (cur_pos + ifd_size if idx + 1 < len(frame_list) else 0)
        )
        entries = [
            (256, 4, 1, w),
            (257, 4, 1, h),
            (258, 3, 1, bit_depth),
            (259, 3, 1, compression),
            (262, 3, 1, photometric),
            (273, 4, 1, real_strip_offset),
            (274, 3, 1, orientation),
            (277, 3, 1, samples_per_pixel),
            (279, 4, 1, strip_byte_count),
        ]
        out_fixed.extend(struct.pack(f"{endian}H", len(entries)))
        for tag, ftype, count, val in entries:
            out_fixed.extend(struct.pack(f"{endian}HHI", tag, ftype, count))
            if ftype == 3:
                out_fixed.extend(struct.pack(f"{endian}H", val) + b"\x00\x00")
            else:
                out_fixed.extend(struct.pack(f"{endian}I", val))
        out_fixed.extend(struct.pack(f"{endian}I", next_ifd))
    out_fixed.extend(strip_payload)
    return bytes(out_fixed)

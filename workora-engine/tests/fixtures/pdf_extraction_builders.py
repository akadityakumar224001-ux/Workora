"""Synthetic digital, mixed, scanned, tabular, and malformed PDF builders for DEX-2."""

from __future__ import annotations

import zlib
from dataclasses import dataclass, field


@dataclass(slots=True)
class PdfPageSpec:
    """Declarative page specification used to build real parseable PDFs."""

    content_stream: bytes = b""
    width: int = 612
    height: int = 792
    rotate: int = 0
    compress: bool = False
    filter_override: str | None = None
    raw_stream_override: bytes | None = None
    include_image_xobject: bool = False
    cid_font_no_cmap: bool = False
    tounicode_cmap: bytes | None = None
    extra_xobjects: dict[str, tuple[bytes, bytes]] = field(default_factory=dict)


def build_rich_pdf(
    pages: list[PdfPageSpec],
    *,
    version: str = "1.4",
    encrypted: bool = False,
) -> bytes:
    """Assemble a valid parseable PDF with exact xref offsets and resources."""
    objects: list[bytes] = []

    def _add(obj_bytes: bytes) -> int:
        objects.append(obj_bytes)
        return len(objects)

    catalog_id = _add(b"")  # placeholder
    pages_id = _add(b"")  # placeholder
    f1_id = _add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    fbold_id = _add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")

    page_ids: list[int] = []
    for spec in pages:
        fonts_entries = [f"/F1 {f1_id} 0 R", f"/F2 {fbold_id} 0 R"]
        if spec.cid_font_no_cmap:
            cid_id = _add(
                b"<< /Type /Font /Subtype /Type0 /BaseFont /CustomCID /Encoding /Identity-H >>"
            )
            fonts_entries.append(f"/FCID {cid_id} 0 R")
        if spec.tounicode_cmap is not None:
            tu_data = spec.tounicode_cmap
            tu_id = _add(
                f"<< /Length {len(tu_data)} >>\nstream\n".encode("latin-1")
                + tu_data
                + b"\nendstream"
            )
            funi_id = _add(
                f"<< /Type /Font /Subtype /Type1 /BaseFont /MappedFont /ToUnicode {tu_id} 0 R >>"
                .encode("latin-1")
            )
            fonts_entries.append(f"/FU {funi_id} 0 R")

        xobj_entries: list[str] = []
        if spec.include_image_xobject:
            img_bytes = b"\xff\x00\x00"
            im_id = _add(
                f"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 "
                f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Length {len(img_bytes)} >>\nstream\n"
                .encode("latin-1")
                + img_bytes
                + b"\nendstream"
            )
            xobj_entries.append(f"/Im1 {im_id} 0 R")
        for xname, (xdict, xdata) in spec.extra_xobjects.items():
            xid = _add(
                xdict
                + b"\nstream\n"
                + xdata
                + b"\nendstream"
            )
            xobj_entries.append(f"{xname} {xid} 0 R")

        if spec.raw_stream_override is not None:
            payload = spec.raw_stream_override
            flt_clause = f" /Filter {spec.filter_override}" if spec.filter_override else ""
        elif spec.filter_override:
            payload = spec.content_stream
            flt_clause = f" /Filter {spec.filter_override}"
        elif spec.compress:
            payload = zlib.compress(spec.content_stream)
            flt_clause = " /Filter /FlateDecode"
        else:
            payload = spec.content_stream
            flt_clause = ""

        contents_id = _add(
            f"<< /Length {len(payload)}{flt_clause} >>\nstream\n".encode("latin-1")
            + payload
            + b"\nendstream"
        )
        res_parts = [f"/Font << {' '.join(fonts_entries)} >>"]
        if xobj_entries:
            res_parts.append(f"/XObject << {' '.join(xobj_entries)} >>")
        rot_clause = f" /Rotate {spec.rotate}" if spec.rotate else ""
        page_dict = (
            f"<< /Type /Page /Parent {pages_id} 0 R "
            f"/MediaBox [0 0 {spec.width} {spec.height}]{rot_clause} "
            f"/Resources << {' '.join(res_parts)} >> "
            f"/Contents {contents_id} 0 R >>"
        ).encode("latin-1")
        page_ids.append(_add(page_dict))

    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("latin-1")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_id - 1] = (
        f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("latin-1")
    )

    buf = bytearray(f"%PDF-{version}\n%\xe2\xe3\xcf\xd3\n".encode("latin-1"))
    offsets: list[int] = [0]
    for idx, obj in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf.extend(f"{idx} 0 obj\n".encode("latin-1"))
        buf.extend(obj)
        buf.extend(b"\nendobj\n")

    xref_off = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    enc_clause = (
        " /Encrypt << /Filter /Standard /V 1 /R 2 /O (abc) /U (def) /P -4 >>"
        if encrypted
        else ""
    )
    buf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R{enc_clause} >>\n"
        f"startxref\n{xref_off}\n%%EOF\n".encode("latin-1")
    )
    return bytes(buf)


def text_cmd(x: float, y: float, text: str, *, font: str = "/F1", size: int = 12) -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return f"BT {font} {size} Tf 1 0 0 1 {x:.1f} {y:.1f} Tm ({escaped}) Tj ET\n".encode("latin-1")


def rotated_text_cmd(x: float, y: float, text: str, *, size: int = 12) -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    # 90-degree counterclockwise rotation: [0 1 -1 0 x y]
    return f"BT /F1 {size} Tf 0 1 -1 0 {x:.1f} {y:.1f} Tm ({escaped}) Tj ET\n".encode("latin-1")


def image_cmd(x: float, y: float, w: float, h: float, name: str = "/Im1") -> bytes:
    return f"q {w:.1f} 0 0 {h:.1f} {x:.1f} {y:.1f} cm {name} Do Q\n".encode("latin-1")


def hline_cmd(x0: float, y: float, x1: float) -> bytes:
    return f"{x0:.1f} {y:.1f} m {x1:.1f} {y:.1f} l S\n".encode("latin-1")


def vline_cmd(x: float, y0: float, y1: float) -> bytes:
    return f"{x:.1f} {y0:.1f} m {x:.1f} {y1:.1f} l S\n".encode("latin-1")


SAMPLE_TOUNICODE_CMAP: bytes = (
    b"/CIDInit /ProcSet findresource begin\n"
    b"12 dict begin\n"
    b"begincmap\n"
    b"1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
    b"2 beginbfchar\n<01> <0049>\n<02> <004E>\nendbfchar\n"
    b"1 beginbfrange\n<03> <05> <0056>\nendbfrange\n"
    b"endcmap\n"
)

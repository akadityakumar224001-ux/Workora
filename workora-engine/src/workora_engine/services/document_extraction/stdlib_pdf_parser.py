"""Pure-stdlib native PDF content-stream parser (DEX-2 default adapter).

Implements `PdfDocumentLoader` / `PdfDocumentHandle` with zero external packages.
Drop in a `pypdf` / `pdfplumber` adapter implementing the same protocols once approved.

Security controls:
- Refuses encrypted PDFs (`PDF_ENCRYPTED`); never attempts password cracking.
- Never executes PDF JavaScript, actions, or embedded attachments.
- Uses bounded `zlib.decompressobj().decompress(data, max_length=cap + 1)` decompression.
- Enforces page count, recursion depth, block count, cumulative decompression, and timeout caps.
- Isolates per-page parse failures so valid sibling pages are preserved.
"""

from __future__ import annotations

import base64
import math
import re
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Final

from workora_engine.core.exceptions import ErrorCode, InputError, ProcessingError
from workora_engine.services.document_extraction.extraction_interfaces import RawPageData
from workora_engine.services.document_extraction.extraction_models import (
    BoundingBox,
    FontInfo,
    ImageRegion,
    PageExtractionError,
    PdfExtractionConfig,
    RulingLine,
    WordToken,
)

_OBJ_HDR_RE: Final[re.Pattern[bytes]] = re.compile(rb"(?:^|[\r\n])(\d+)\s+(\d+)\s+obj\b")
_XREF_ENTRY_RE: Final[re.Pattern[bytes]] = re.compile(rb"(\d{10})\s+(\d{5})\s+([nf])")
_BFCHAR_RE: Final[re.Pattern[bytes]] = re.compile(
    rb"beginbfchar(.*?)endbfchar", re.DOTALL
)
_BFRANGE_RE: Final[re.Pattern[bytes]] = re.compile(
    rb"beginbfrange(.*?)endbfrange", re.DOTALL
)
_HEX_TOKEN_RE: Final[re.Pattern[bytes]] = re.compile(rb"<([0-9A-Fa-f\s]+)>")
_BFRANGE_LINE_ARR_RE: Final[re.Pattern[bytes]] = re.compile(
    rb"<([0-9A-Fa-f\s]+)>\s*<([0-9A-Fa-f\s]+)>\s*\[(.*?)\]", re.DOTALL
)
_BFRANGE_LINE_SIMPLE_RE: Final[re.Pattern[bytes]] = re.compile(
    rb"<([0-9A-Fa-f\s]+)>\s*<([0-9A-Fa-f\s]+)>\s*<([0-9A-Fa-f\s]+)>"
)
_MAX_DICT_DEPTH: Final[int] = 16
_MAX_PAGE_TREE_DEPTH: Final[int] = 32
_MAX_GSTATE_DEPTH: Final[int] = 64
_MAX_OPS_PER_PAGE: Final[int] = 200_000


@dataclass(frozen=True, slots=True)
class _IndirectRef:
    obj_num: int
    gen_num: int


# ---------------------------------------------------------------------------
# Minimal PDF object tokenizer & parser
# ---------------------------------------------------------------------------

def _skip_ws_and_comments(data: bytes, pos: int) -> int:
    n = len(data)
    while pos < n:
        ch = data[pos]
        if ch in (0, 9, 10, 12, 13, 32):
            pos += 1
        elif ch == 37:  # '%' comment to EOL
            while pos < n and data[pos] not in (10, 13):
                pos += 1
        else:
            break
    return pos


def _parse_literal_string(data: bytes, pos: int) -> tuple[bytes, int]:
    # data[pos] == ord('(')
    pos += 1
    n = len(data)
    depth = 1
    out = bytearray()
    escapes = {
        ord("n"): 10,
        ord("r"): 13,
        ord("t"): 9,
        ord("b"): 8,
        ord("f"): 12,
        ord("("): 40,
        ord(")"): 41,
        ord("\\"): 92,
    }
    while pos < n and depth > 0:
        ch = data[pos]
        if ch == 92:  # '\\'
            pos += 1
            if pos >= n:
                break
            nxt = data[pos]
            if nxt in escapes:
                out.append(escapes[nxt])
                pos += 1
            elif nxt == 13:
                pos += 1
                if pos < n and data[pos] == 10:
                    pos += 1
            elif nxt == 10:
                pos += 1
            elif 48 <= nxt <= 55:
                oct_digits = bytes([nxt])
                pos += 1
                for _ in range(2):
                    if pos < n and 48 <= data[pos] <= 55:
                        oct_digits += bytes([data[pos]])
                        pos += 1
                    else:
                        break
                out.append(int(oct_digits, 8) & 0xFF)
            else:
                out.append(nxt)
                pos += 1
        elif ch == 40:  # '('
            depth += 1
            out.append(ch)
            pos += 1
        elif ch == 41:  # ')'
            depth -= 1
            if depth > 0:
                out.append(ch)
            pos += 1
        else:
            out.append(ch)
            pos += 1
    return bytes(out), pos


def _parse_hex_string(data: bytes, pos: int) -> tuple[bytes, int]:
    # data[pos] == ord('<')
    end = data.find(b">", pos + 1)
    if end == -1:
        return b"", len(data)
    start = pos + 1
    hex_body = re.sub(rb"\s+", b"", data[start:end])
    if len(hex_body) % 2 == 1:
        hex_body += b"0"
    try:
        return bytes.fromhex(hex_body.decode("ascii")), end + 1
    except ValueError:
        return b"", end + 1


def _parse_name(data: bytes, pos: int) -> tuple[str, int]:
    # data[pos] == ord('/')
    pos += 1
    n = len(data)
    delims = b"\x00\t\n\f\r ()<>[]{}/%"
    out = bytearray()
    while pos < n and data[pos] not in delims:
        if data[pos] == 35 and pos + 2 < n:  # '#xx'
            try:
                hex_end = pos + 3
                out.append(int(data[pos + 1:hex_end].decode("ascii"), 16))
                pos += 3
                continue
            except ValueError:
                pass
        out.append(data[pos])
        pos += 1
    return "/" + out.decode("latin-1"), pos


def _parse_pdf_value(data: bytes, pos: int, depth: int = 0) -> tuple[Any, int]:
    if depth > _MAX_DICT_DEPTH:
        return None, len(data)
    pos = _skip_ws_and_comments(data, pos)
    n = len(data)
    if pos >= n:
        return None, pos
    ch = data[pos]
    if ch == 60:  # '<'
        if pos + 1 < n and data[pos + 1] == 60:
            return _parse_dict(data, pos + 2, depth + 1)
        return _parse_hex_string(data, pos)
    if ch == 40:  # '('
        return _parse_literal_string(data, pos)
    if ch == 47:  # '/'
        return _parse_name(data, pos)
    if ch == 91:  # '['
        pos += 1
        arr: list[Any] = []
        while True:
            pos = _skip_ws_and_comments(data, pos)
            if pos >= n or data[pos] == 93:  # ']'
                return arr, min(pos + 1, n)
            val, next_pos = _parse_pdf_value(data, pos, depth + 1)
            if next_pos <= pos:
                return arr, n
            arr.append(val)
            pos = next_pos
    # Atom (number, ref, bool, null, keyword)
    delims = b"\x00\t\n\f\r ()<>[]{}/%"
    end = pos
    while end < n and data[end] not in delims:
        end += 1
    token = data[pos:end]
    if token == b"true":
        return True, end
    if token == b"false":
        return False, end
    if token == b"null":
        return None, end
    if re.fullmatch(rb"[+-]?\d+", token):
        val_int = int(token)
        # Look ahead for indirect reference `obj gen R`.
        p2 = _skip_ws_and_comments(data, end)
        e2 = p2
        while e2 < n and data[e2] not in delims:
            e2 += 1
        tok2 = data[p2:e2]
        if re.fullmatch(rb"\d+", tok2):
            p3 = _skip_ws_and_comments(data, e2)
            if p3 < n and data[p3] == 82:  # 'R'
                p4 = p3 + 1
                if p4 >= n or data[p4] in delims:
                    return _IndirectRef(val_int, int(tok2)), p4
        return val_int, end
    if re.fullmatch(rb"[+-]?(?:\d+\.\d*|\.\d+)", token):
        return float(token), end
    return token.decode("latin-1"), end


def _parse_dict(data: bytes, pos: int, depth: int = 0) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    n = len(data)
    while True:
        pos = _skip_ws_and_comments(data, pos)
        if pos >= n:
            return result, n
        if data[pos] == 62 and pos + 1 < n and data[pos + 1] == 62:
            return result, pos + 2
        if data[pos] != 47:
            return result, pos + 1
        key, pos = _parse_name(data, pos)
        val, next_pos = _parse_pdf_value(data, pos, depth + 1)
        if next_pos <= pos:
            return result, n
        result[key] = val
        pos = next_pos


def _tokenize_content_stream(data: bytes) -> list[tuple[str, Any]]:
    """Tokenize PDF page content stream into typed `(kind, value)` tokens."""
    tokens: list[tuple[str, Any]] = []
    pos = 0
    n = len(data)
    delims = b"\x00\t\n\f\r ()<>[]{}/%"
    while pos < n:
        pos = _skip_ws_and_comments(data, pos)
        if pos >= n:
            break
        ch = data[pos]
        if ch == 40:
            raw, pos = _parse_literal_string(data, pos)
            tokens.append(("str", raw))
        elif ch == 60:
            if pos + 1 < n and data[pos + 1] == 60:
                dval, pos = _parse_dict(data, pos + 2, 1)
                tokens.append(("dict", dval))
            else:
                raw, pos = _parse_hex_string(data, pos)
                tokens.append(("hex", raw))
        elif ch == 47:
            name, pos = _parse_name(data, pos)
            tokens.append(("name", name))
        elif ch == 91:
            pos += 1
            arr: list[tuple[str, Any]] = []
            while pos < n:
                pos = _skip_ws_and_comments(data, pos)
                if pos >= n:
                    break
                if data[pos] == 93:
                    pos += 1
                    break
                ach = data[pos]
                if ach == 40:
                    sr, pos = _parse_literal_string(data, pos)
                    arr.append(("str", sr))
                elif ach == 60:
                    hr, pos = _parse_hex_string(data, pos)
                    arr.append(("hex", hr))
                else:
                    end = pos
                    while end < n and data[end] not in delims:
                        end += 1
                    if end == pos:
                        pos += 1
                        continue
                    atom = data[pos:end]
                    pos = end
                    try:
                        arr.append(("num", float(atom)))
                    except ValueError:
                        arr.append(("op", atom.decode("latin-1")))
            tokens.append(("arr", arr))
        else:
            end = pos
            while end < n and data[end] not in delims:
                end += 1
            if end == pos:
                pos += 1
                continue
            atom = data[pos:end]
            pos = end
            if re.fullmatch(rb"[+-]?(?:\d+\.?\d*|\.\d+)", atom):
                tokens.append(("num", float(atom)))
            else:
                tokens.append(("op", atom.decode("latin-1")))
    return tokens


# ---------------------------------------------------------------------------
# Bounded stream decompression
# ---------------------------------------------------------------------------

def _decode_stream_bytes(
    raw: bytes,
    filters: list[str],
    *,
    max_output_bytes: int,
) -> bytes:
    data = raw
    for flt in filters:
        if flt in {"/FlateDecode", "/Fl"}:
            decomp = zlib.decompressobj()
            try:
                out = decomp.decompress(data, max_length=max_output_bytes + 1)
                if len(out) > max_output_bytes or decomp.unconsumed_tail:
                    raise ProcessingError(
                        "Decompressed PDF stream exceeded max_decompressed_stream_bytes.",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                        customer_message="A PDF stream exceeded safe decompression limits.",
                    )
                if not decomp.eof:
                    tail = decomp.flush(max_output_bytes + 1 - len(out))
                    out += tail
                    if len(out) > max_output_bytes:
                        raise ProcessingError(
                            "Decompressed PDF stream exceeded limit on flush.",
                            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                            customer_message="A PDF stream exceeded safe decompression limits.",
                        )
                data = out
            except zlib.error as exc:
                raise InputError(
                    f"Failed to decompress FlateDecode stream: {exc}",
                    code=ErrorCode.PDF_PARSE_ERROR,
                    customer_message="A compressed PDF stream is corrupted.",
                ) from exc
        elif flt in {"/ASCIIHexDecode", "/AHx"}:
            cleaned = re.sub(rb"\s+", b"", data.split(b">", 1)[0])
            if len(cleaned) % 2 == 1:
                cleaned += b"0"
            try:
                data = bytes.fromhex(cleaned.decode("ascii"))
            except ValueError as exc:
                raise InputError(
                    "Invalid ASCIIHexDecode stream content.",
                    code=ErrorCode.PDF_PARSE_ERROR,
                    customer_message="A PDF stream could not be decoded.",
                ) from exc
            if len(data) > max_output_bytes:
                raise ProcessingError(
                    "Decoded ASCIIHexDecode stream exceeded size limit.",
                    code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                )
        elif flt in {"/ASCII85Decode", "/A85"}:
            stripped = data.split(b"~>", 1)[0]
            try:
                data = base64.a85decode(stripped, adobe=False, ignorechars=b" \t\r\n\f")
            except ValueError as exc:
                raise InputError(
                    f"Invalid ASCII85Decode stream content: {exc}",
                    code=ErrorCode.PDF_PARSE_ERROR,
                    customer_message="A PDF stream could not be decoded.",
                ) from exc
            if len(data) > max_output_bytes:
                raise ProcessingError(
                    "Decoded ASCII85Decode stream exceeded size limit.",
                    code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                )
        else:
            raise InputError(
                f"Unsupported PDF stream filter: {flt}",
                code=ErrorCode.PDF_UNSUPPORTED_FILTER,
                customer_message="The PDF uses a stream encoding that is not supported.",
                details={"filter": flt},
            )
    return data


# ---------------------------------------------------------------------------
# Font & ToUnicode CMap decoding
# ---------------------------------------------------------------------------

def _hex_to_utf16(hex_bytes: bytes) -> str:
    raw = bytes.fromhex(re.sub(rb"\s+", b"", hex_bytes).decode("ascii"))
    if len(raw) >= 2 and len(raw) % 2 == 0:
        return raw.decode("utf-16-be", errors="replace")
    return raw.decode("latin-1", errors="replace")


def _parse_to_unicode_cmap(cmap_bytes: bytes) -> tuple[dict[bytes, str], int]:
    mapping: dict[bytes, str] = {}
    code_len = 1
    for block in _BFCHAR_RE.finditer(cmap_bytes):
        tokens = _HEX_TOKEN_RE.findall(block.group(1))
        for idx in range(0, len(tokens) - 1, 2):
            src = bytes.fromhex(re.sub(rb"\s+", b"", tokens[idx]).decode("ascii"))
            dst = _hex_to_utf16(tokens[idx + 1])
            mapping[src] = dst
            code_len = max(code_len, len(src))
    for block in _BFRANGE_RE.finditer(cmap_bytes):
        body = block.group(1)
        for m_arr in _BFRANGE_LINE_ARR_RE.finditer(body):
            lo = bytes.fromhex(re.sub(rb"\s+", b"", m_arr.group(1)).decode("ascii"))
            hi = bytes.fromhex(re.sub(rb"\s+", b"", m_arr.group(2)).decode("ascii"))
            arr_vals = _HEX_TOKEN_RE.findall(m_arr.group(3))
            lo_int = int.from_bytes(lo, "big")
            hi_int = int.from_bytes(hi, "big")
            code_len = max(code_len, len(lo))
            if hi_int - lo_int > 4096:
                continue
            for offset, dst_hex in enumerate(arr_vals):
                if lo_int + offset > hi_int:
                    break
                key = (lo_int + offset).to_bytes(len(lo), "big")
                mapping[key] = _hex_to_utf16(dst_hex)
        for m_simple in _BFRANGE_LINE_SIMPLE_RE.finditer(body):
            lo = bytes.fromhex(re.sub(rb"\s+", b"", m_simple.group(1)).decode("ascii"))
            hi = bytes.fromhex(re.sub(rb"\s+", b"", m_simple.group(2)).decode("ascii"))
            dst_raw = bytes.fromhex(re.sub(rb"\s+", b"", m_simple.group(3)).decode("ascii"))
            lo_int = int.from_bytes(lo, "big")
            hi_int = int.from_bytes(hi, "big")
            code_len = max(code_len, len(lo))
            if hi_int - lo_int > 4096 or not dst_raw:
                continue
            dst_int = int.from_bytes(dst_raw, "big")
            dst_len = len(dst_raw)
            for offset in range(hi_int - lo_int + 1):
                key = (lo_int + offset).to_bytes(len(lo), "big")
                target_bytes = (dst_int + offset).to_bytes(dst_len, "big", signed=False)
                if dst_len >= 2 and dst_len % 2 == 0:
                    mapping[key] = target_bytes.decode("utf-16-be", errors="replace")
                else:
                    mapping[key] = target_bytes.decode("latin-1", errors="replace")
    return mapping, code_len


@dataclass(frozen=True, slots=True)
class _ParsedFont:
    info: FontInfo
    cmap: dict[bytes, str]
    code_len: int
    unusual_encoding: bool


def _decode_pdf_text(raw: bytes, font: _ParsedFont | None) -> tuple[str, bool]:
    if not raw:
        return "", False
    if font is not None and font.cmap:
        out: list[str] = []
        clen = font.code_len
        missing = False
        pos = 0
        while pos < len(raw):
            c_end = pos + clen
            chunk = raw[pos:c_end]
            if chunk in font.cmap:
                out.append(font.cmap[chunk])
                pos += clen
            elif len(chunk) > 1 and raw[pos:pos + 1] in font.cmap:
                single_end = pos + 1
                out.append(font.cmap[raw[pos:single_end]])
                pos += 1
            else:
                out.append("\ufffd")
                missing = True
                pos += clen if len(chunk) == clen else 1
        return "".join(out), missing
    if font is not None and font.info.is_cid and not font.info.has_to_unicode:
        # Unmapped CID/Identity-H font: honestly emit replacement chars instead of Latin-1 garbage.
        count = max(1, len(raw) // 2)
        return "\ufffd" * count, True
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace"), False
    if font is not None and font.info.encoding == "/MacRomanEncoding":
        return raw.decode("mac_roman", errors="replace"), False
    return raw.decode("cp1252", errors="replace"), False


def _estimate_text_width(
    text: str, font_size: float, tz_scale: float, tc: float, tw: float
) -> float:
    narrow = set("il.,:;|!'`()[]{} ")
    wide = set("MW@#%&")
    em = 0.0
    for ch in text:
        if ch in narrow:
            em += 0.28
        elif ch in wide:
            em += 0.85
        else:
            em += 0.52
    width = em * abs(font_size) + tc * len(text) + tw * text.count(" ")
    return max(0.0, width * (tz_scale / 100.0))


# ---------------------------------------------------------------------------
# 2D affine matrix helpers (row-vector [x y 1] * [a b 0; c d 0; e f 1])
# ---------------------------------------------------------------------------

Matrix = tuple[float, float, float, float, float, float]
_IDENTITY: Final[Matrix] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _mat_mul(m1: Matrix, m2: Matrix) -> Matrix:
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def _mat_apply(m: Matrix, x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = m
    return a * x + c * y + e, b * x + d * y + f


def _mat_rotation_deg(m: Matrix) -> float:
    a, b = m[0], m[1]
    if abs(a) < 1e-9 and abs(b) < 1e-9:
        return 0.0
    deg = math.degrees(math.atan2(b, a))
    if abs(deg) < 0.05:
        return 0.0
    return deg


# ---------------------------------------------------------------------------
# PDF Handle & Loader
# ---------------------------------------------------------------------------

class StdlibPdfDocumentHandle:
    """Open handle to an unencrypted PDF backed by bounded random-access file reads."""

    library_name: Final[str] = "workora_stdlib_pdf_parser"
    library_version: Final[str] = "1.0.0"

    def __init__(self, path: Path, config: PdfExtractionConfig) -> None:
        self._path = path
        self._config = config
        self._file_size = path.stat().st_size
        if self._file_size == 0:
            raise InputError(
                "PDF file is empty.",
                code=ErrorCode.EMPTY_FILE,
                customer_message="The PDF document is empty.",
            )
        if self._file_size > config.max_file_size_bytes:
            raise InputError(
                f"PDF size ({self._file_size}) exceeds max_file_size_bytes.",
                code=ErrorCode.FILE_TOO_LARGE,
                customer_message="The PDF exceeds the maximum permitted file size.",
            )
        self._handle: BinaryIO = path.open("rb")
        self._offsets: dict[int, int] = {}
        self._obj_cache: dict[int, tuple[Any, bytes | None]] = {}
        self._trailer: dict[str, Any] = {}
        self._pages: list[tuple[dict[str, Any], list[float], int, dict[str, Any]]] = []
        self._total_decompressed = 0
        self.is_encrypted = False
        try:
            self._init_index()
        except Exception:
            self.close()
            raise

    @property
    def page_count(self) -> int:
        return len(self._pages)

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.close()

    def _read_slice(self, offset: int, length: int) -> bytes:
        if offset < 0 or offset >= self._file_size:
            return b""
        self._handle.seek(offset)
        return self._handle.read(min(length, self._file_size - offset))

    def _init_index(self) -> None:
        head = self._read_slice(0, 64)
        if not head.startswith(b"%PDF-"):
            raise InputError(
                "Missing %PDF- header at byte 0.",
                code=ErrorCode.CORRUPTED_FILE,
                customer_message="The file is not a valid PDF document.",
            )
        tail_len = min(self._file_size, 65_536)
        tail = self._read_slice(self._file_size - tail_len, tail_len)
        if b"%%EOF" not in tail:
            raise InputError(
                "PDF is missing %%EOF marker.",
                code=ErrorCode.CORRUPTED_FILE,
                customer_message="The PDF document is truncated or corrupted.",
            )
        if re.search(rb"/Encrypt\s*(?:<<|\d+\s+\d+\s+R)", tail):
            self.is_encrypted = True
            raise InputError(
                "PDF is encrypted or password-protected.",
                code=ErrorCode.PDF_ENCRYPTED,
                customer_message="Encrypted or password-protected PDFs cannot be parsed.",
            )

        # Parse classic trailer + xref chain.
        trailer_match = None
        for m in re.finditer(rb"trailer\s*<<", tail):
            trailer_match = m
        if trailer_match is not None:
            parsed_t, _ = _parse_dict(tail, trailer_match.end(), 1)
            self._trailer = parsed_t
            if "/Encrypt" in self._trailer:
                self.is_encrypted = True
                raise InputError(
                    "PDF trailer declares /Encrypt.",
                    code=ErrorCode.PDF_ENCRYPTED,
                    customer_message="Encrypted or password-protected PDFs cannot be parsed.",
                )

        m_sx = None
        for m in re.finditer(rb"startxref\s+(\d+)", tail):
            m_sx = m
        if m_sx is not None:
            self._parse_xref_chain(int(m_sx.group(1)))

        # Fallback scan for missing/offset objects (bounded to file size).
        if not self._offsets or "/Root" not in self._trailer:
            self._scan_object_offsets()

        root_ref = self._trailer.get("/Root")
        if root_ref is None:
            # Find /Type /Catalog object as fallback.
            for obj_num in sorted(self._offsets):
                obj_val, _ = self._get_object(obj_num)
                if isinstance(obj_val, dict) and obj_val.get("/Type") == "/Catalog":
                    root_ref = _IndirectRef(obj_num, 0)
                    break
        if root_ref is None:
            raise InputError(
                "Could not locate PDF /Catalog root object.",
                code=ErrorCode.CORRUPTED_FILE,
                customer_message="The PDF document structure is unreadable.",
            )

        catalog = self._deref(root_ref)
        if not isinstance(catalog, dict) or "/Pages" not in catalog:
            raise InputError(
                "PDF /Catalog is missing /Pages tree.",
                code=ErrorCode.CORRUPTED_FILE,
                customer_message="The PDF document is missing its page tree.",
            )
        if "/Encrypt" in catalog:
            self.is_encrypted = True
            raise InputError(
                "PDF is encrypted.",
                code=ErrorCode.PDF_ENCRYPTED,
                customer_message="Encrypted PDFs cannot be parsed.",
            )

        visited: set[int] = set()
        self._collect_pages(
            catalog["/Pages"],
            inherited_box=[0.0, 0.0, 612.0, 792.0],
            inherited_rotate=0,
            inherited_resources={},
            visited=visited,
            depth=0,
        )
        if not self._pages:
            raise InputError(
                "PDF contains zero extractable pages.",
                code=ErrorCode.PDF_ZERO_PAGES,
                customer_message="The PDF document contains zero pages.",
            )

    def _parse_xref_chain(self, start_offset: int) -> None:
        visited: set[int] = set()
        offset = start_offset
        while offset > 0 and offset not in visited and offset < self._file_size:
            visited.add(offset)
            chunk = self._read_slice(offset, 262_144)
            if not chunk.lstrip().startswith(b"xref"):
                break
            lines_start = chunk.find(b"xref") + 4
            pos = lines_start
            n = len(chunk)
            while pos < n:
                pos = _skip_ws_and_comments(chunk, pos)
                t_end = pos + 7
                if chunk[pos:t_end] == b"trailer":
                    t_open = chunk.find(b"<<", pos)
                    if t_open != -1:
                        t_dict, _ = _parse_dict(chunk, t_open + 2, 1)
                        if not self._trailer:
                            self._trailer = t_dict
                        if "/Encrypt" in t_dict:
                            self.is_encrypted = True
                            raise InputError(
                                "PDF xref trailer declares /Encrypt.",
                                code=ErrorCode.PDF_ENCRYPTED,
                                customer_message="Encrypted PDFs cannot be parsed.",
                            )
                        prev = t_dict.get("/Prev")
                        offset = int(prev) if isinstance(prev, int) else 0
                    else:
                        offset = 0
                    break
                hdr = re.match(rb"(\d+)\s+(\d+)", chunk[pos:])
                if not hdr:
                    offset = 0
                    break
                first_num = int(hdr.group(1))
                count = int(hdr.group(2))
                pos += hdr.end()
                for i in range(count):
                    pos = _skip_ws_and_comments(chunk, pos)
                    e_end = pos + 20
                    entry = _XREF_ENTRY_RE.match(chunk[pos:e_end])
                    if not entry:
                        break
                    pos += entry.end()
                    if entry.group(3) == b"n":
                        obj_num = first_num + i
                        self._offsets.setdefault(obj_num, int(entry.group(1)))

    def _scan_object_offsets(self) -> None:
        chunk_size = 262_144
        overlap = 64
        offset = 0
        while offset < self._file_size:
            data = self._read_slice(offset, chunk_size + overlap)
            if not data:
                break
            for m in _OBJ_HDR_RE.finditer(data):
                obj_start = m.start(1)
                if obj_start < chunk_size or offset + chunk_size >= self._file_size:
                    self._offsets.setdefault(int(m.group(1)), offset + obj_start)
            offset += chunk_size

    def _get_object(self, obj_num: int) -> tuple[Any, bytes | None]:
        if obj_num in self._obj_cache:
            return self._obj_cache[obj_num]
        off = self._offsets.get(obj_num)
        if off is None:
            return None, None
        # Read bounded prefix for object header + dict; extend if stream length demands it.
        header_buf = self._read_slice(off, 65_536)
        m = re.match(rb"\s*\d+\s+\d+\s+obj\b", header_buf)
        if not m:
            return None, None
        val, pos = _parse_pdf_value(header_buf, m.end())
        stream_bytes: bytes | None = None
        if isinstance(val, dict):
            ws_pos = _skip_ws_and_comments(header_buf, pos)
            st_end = ws_pos + 6
            if header_buf[ws_pos:st_end] == b"stream":
                s_start = st_end
                if header_buf[s_start:s_start + 2] == b"\r\n":
                    s_start += 2
                elif header_buf[s_start:s_start + 1] in {b"\n", b"\r"}:
                    s_start += 1
                length_val = self._deref(val.get("/Length")) if "/Length" in val else None
                abs_start = off + s_start
                max_len = self._config.max_file_size_bytes
                if isinstance(length_val, int) and 0 <= length_val <= max_len:
                    stream_bytes = self._read_slice(abs_start, length_val)
                else:
                    rest = self._read_slice(
                        abs_start, min(self._config.max_decompressed_stream_bytes, self._file_size)
                    )
                    end_idx = rest.find(b"endstream")
                    stream_bytes = rest[:end_idx].rstrip(b"\r\n") if end_idx != -1 else rest
        self._obj_cache[obj_num] = (val, stream_bytes)
        return val, stream_bytes

    def _deref(self, value: Any) -> Any:
        seen: set[int] = set()
        cur = value
        while isinstance(cur, _IndirectRef) and cur.obj_num not in seen:
            seen.add(cur.obj_num)
            obj_val, _ = self._get_object(cur.obj_num)
            cur = obj_val
        return cur

    def _decode_obj_stream(self, obj_dict: dict[str, Any], raw: bytes | None) -> bytes:
        if raw is None:
            return b""
        flt_raw = self._deref(obj_dict.get("/Filter"))
        filters: list[str] = []
        if isinstance(flt_raw, str):
            filters = [flt_raw]
        elif isinstance(flt_raw, list):
            filters = [str(self._deref(item)) for item in flt_raw]
        remaining = self._config.max_total_decompressed_bytes - self._total_decompressed
        if remaining <= 0:
            raise ProcessingError(
                "Document exceeded max_total_decompressed_bytes limit.",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                customer_message="The PDF exceeded safe total decompression limits.",
            )
        cap = min(self._config.max_decompressed_stream_bytes, remaining)
        decoded = _decode_stream_bytes(raw, filters, max_output_bytes=cap)
        self._total_decompressed += len(decoded)
        return decoded

    def _merge_resources(self, parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
        merged = dict(parent)
        for key in ("/Font", "/XObject"):
            c_sub = self._deref(child.get(key))
            if isinstance(c_sub, dict):
                p_sub = dict(self._deref(merged.get(key)) or {})
                p_sub.update(c_sub)
                merged[key] = p_sub
        return merged

    def _collect_pages(
        self,
        node_ref: Any,
        *,
        inherited_box: list[float],
        inherited_rotate: int,
        inherited_resources: dict[str, Any],
        visited: set[int],
        depth: int,
    ) -> None:
        if depth > _MAX_PAGE_TREE_DEPTH:
            raise InputError(
                "PDF /Pages tree exceeded maximum safe recursion depth.",
                code=ErrorCode.CORRUPTED_FILE,
                customer_message="The PDF page tree is malformed or deeply nested.",
            )
        if isinstance(node_ref, _IndirectRef):
            if node_ref.obj_num in visited:
                raise InputError(
                    "Cycle detected in PDF /Pages tree.",
                    code=ErrorCode.CORRUPTED_FILE,
                    customer_message="The PDF page tree contains an invalid loop.",
                )
            visited.add(node_ref.obj_num)
        node = self._deref(node_ref)
        if not isinstance(node, dict):
            return
        box_raw = self._deref(node.get("/CropBox")) or self._deref(node.get("/MediaBox"))
        box = (
            [float(self._deref(v)) for v in box_raw[:4]]
            if isinstance(box_raw, list) and len(box_raw) >= 4
            else inherited_box
        )
        rot_raw = self._deref(node.get("/Rotate"))
        rotate = int(rot_raw) % 360 if isinstance(rot_raw, (int, float)) else inherited_rotate
        res_raw = self._deref(node.get("/Resources"))
        resources = (
            self._merge_resources(inherited_resources, res_raw)
            if isinstance(res_raw, dict)
            else inherited_resources
        )
        node_type = node.get("/Type")
        if node_type == "/Pages" or "/Kids" in node:
            kids = self._deref(node.get("/Kids"))
            if not isinstance(kids, list):
                return
            for kid in kids:
                self._collect_pages(
                    kid,
                    inherited_box=box,
                    inherited_rotate=rotate,
                    inherited_resources=resources,
                    visited=visited,
                    depth=depth + 1,
                )
        else:
            if len(self._pages) >= self._config.max_pdf_pages:
                raise InputError(
                    f"PDF page count exceeds max_pdf_pages ({self._config.max_pdf_pages}).",
                    code=ErrorCode.PDF_PAGE_LIMIT_EXCEEDED,
                    customer_message="The PDF exceeds the maximum permitted page count.",
                )
            self._pages.append((node, box, rotate, resources))

    def _load_fonts(self, resources: dict[str, Any]) -> dict[str, _ParsedFont]:
        fonts: dict[str, _ParsedFont] = {}
        font_dict = self._deref(resources.get("/Font"))
        if not isinstance(font_dict, dict):
            return fonts
        for name, ref in font_dict.items():
            fdict = self._deref(ref)
            if not isinstance(fdict, dict):
                continue
            base_font = str(self._deref(fdict.get("/BaseFont")) or "").lstrip("/") or None
            subtype = str(self._deref(fdict.get("/Subtype")) or "")
            enc_raw = self._deref(fdict.get("/Encoding"))
            encoding = enc_raw if isinstance(enc_raw, str) else None
            is_cid = subtype == "/Type0" or encoding in {"/Identity-H", "/Identity-V"}
            cmap: dict[bytes, str] = {}
            code_len = 2 if is_cid else 1
            has_tounicode = False
            tu_ref = fdict.get("/ToUnicode")
            if isinstance(tu_ref, _IndirectRef):
                tu_dict, tu_raw = self._get_object(tu_ref.obj_num)
                if isinstance(tu_dict, dict) and tu_raw is not None:
                    try:
                        cmap_data = self._decode_obj_stream(tu_dict, tu_raw)
                        cmap, code_len = _parse_to_unicode_cmap(cmap_data)
                        has_tounicode = bool(cmap)
                    except (InputError, ProcessingError):
                        has_tounicode = False
            unusual = is_cid and not has_tounicode
            bf_low = (base_font or "").lower()
            info = FontInfo(
                font_name=base_font,
                font_size=None,
                is_bold=("bold" in bf_low) or bf_low.endswith("-b"),
                is_italic=("italic" in bf_low) or ("oblique" in bf_low),
                encoding=encoding,
                has_to_unicode=has_tounicode,
                is_cid=is_cid,
            )
            fonts[name] = _ParsedFont(
                info=info, cmap=cmap, code_len=code_len, unusual_encoding=unusual
            )
        return fonts

    def _get_page_content_bytes(self, page_dict: dict[str, Any]) -> bytes:
        contents_raw = page_dict.get("/Contents")
        if contents_raw is None:
            return b""
        refs = contents_raw if isinstance(contents_raw, list) else [contents_raw]
        parts: list[bytes] = []
        for item in refs:
            if isinstance(item, _IndirectRef):
                obj_dict, raw = self._get_object(item.obj_num)
            else:
                obj_dict, raw = item, None
            if isinstance(obj_dict, list):
                for sub in obj_dict:
                    if isinstance(sub, _IndirectRef):
                        sd, sr = self._get_object(sub.obj_num)
                        if isinstance(sd, dict):
                            parts.append(self._decode_obj_stream(sd, sr))
            elif isinstance(obj_dict, dict):
                parts.append(self._decode_obj_stream(obj_dict, raw))
        return b"\n".join(parts)

    def extract_page(self, page_number: int, config: PdfExtractionConfig) -> RawPageData:
        if page_number < 1 or page_number > len(self._pages):
            return RawPageData(
                page_number=page_number,
                width_pt=0.0,
                height_pt=0.0,
                rotation_deg=0,
                words=(),
                image_regions=(),
                ruling_lines=(),
                error=PageExtractionError(
                    code=ErrorCode.PDF_PARSE_ERROR,
                    message=f"Invalid page number {page_number}.",
                    diagnostic=f"Requested page {page_number} outside 1..{len(self._pages)}.",
                ),
            )
        page_dict, box, rotate, resources = self._pages[page_number - 1]
        x0_b, y0_b, x1_b, y1_b = box
        width_pt = max(1.0, abs(x1_b - x0_b))
        height_pt = max(1.0, abs(y1_b - y0_b))
        page_area = width_pt * height_pt
        deadline = time.monotonic() + config.page_timeout_seconds

        try:
            content = self._get_page_content_bytes(page_dict)
            fonts = self._load_fonts(resources)
            words: list[WordToken] = []
            images: list[ImageRegion] = []
            rulings: list[RulingLine] = []
            warnings: list[str] = []
            unusual_font_holder = [any(f.unusual_encoding for f in fonts.values())]
            source_order = [0]
            self._interpret_stream(
                content,
                resources=resources,
                fonts=fonts,
                page_width=width_pt,
                page_height=height_pt,
                page_area=page_area,
                page_rotate=rotate,
                box_origin=(min(x0_b, x1_b), min(y0_b, y1_b)),
                initial_ctm=_IDENTITY,
                words=words,
                images=images,
                rulings=rulings,
                warnings=warnings,
                unusual_font_holder=unusual_font_holder,
                source_order=source_order,
                deadline=deadline,
                config=config,
                visited_forms=set(),
                depth=0,
            )
            return RawPageData(
                page_number=page_number,
                width_pt=width_pt,
                height_pt=height_pt,
                rotation_deg=rotate,
                words=tuple(words),
                image_regions=tuple(images),
                ruling_lines=tuple(rulings),
                unusual_font_encoding=unusual_font_holder[0],
                warnings=tuple(dict.fromkeys(warnings)),
            )
        except (InputError, ProcessingError) as exc:
            return RawPageData(
                page_number=page_number,
                width_pt=width_pt,
                height_pt=height_pt,
                rotation_deg=rotate,
                words=(),
                image_regions=(),
                ruling_lines=(),
                error=PageExtractionError(
                    code=exc.code,
                    message=exc.customer_message,
                    diagnostic=exc.message,
                    retryable=exc.retryable,
                ),
            )
        except Exception as exc:
            return RawPageData(
                page_number=page_number,
                width_pt=width_pt,
                height_pt=height_pt,
                rotation_deg=rotate,
                words=(),
                image_regions=(),
                ruling_lines=(),
                error=PageExtractionError(
                    code=ErrorCode.PDF_PARSE_ERROR,
                    message="An unexpected parser error occurred on this page.",
                    diagnostic=f"{type(exc).__name__}",
                    retryable=False,
                ),
            )

    def _interpret_stream(
        self,
        stream_bytes: bytes,
        *,
        resources: dict[str, Any],
        fonts: dict[str, _ParsedFont],
        page_width: float,
        page_height: float,
        page_area: float,
        page_rotate: int,
        box_origin: tuple[float, float],
        initial_ctm: Matrix,
        words: list[WordToken],
        images: list[ImageRegion],
        rulings: list[RulingLine],
        warnings: list[str],
        unusual_font_holder: list[bool],
        source_order: list[int],
        deadline: float,
        config: PdfExtractionConfig,
        visited_forms: set[int],
        depth: int,
    ) -> None:
        if not stream_bytes:
            return
        tokens = _tokenize_content_stream(stream_bytes)
        ctm = initial_ctm
        tm: Matrix = _IDENTITY
        tlm: Matrix = _IDENTITY
        font_name: str | None = None
        font_size = 12.0
        leading = 0.0
        tc = 0.0
        tw = 0.0
        tz = 100.0
        gstack: list[tuple[Matrix, str | None, float, float, float, float, float]] = []
        operands: list[tuple[str, Any]] = []
        path_start: tuple[float, float] | None = None
        path_cur: tuple[float, float] | None = None
        pending_lines: list[RulingLine] = []
        xobjects = self._deref(resources.get("/XObject"))
        ox, oy = box_origin

        def _to_top_left(px: float, py: float) -> tuple[float, float]:
            return px - ox, page_height - (py - oy)

        def _emit_run(raw_bytes: bytes) -> None:
            nonlocal tm
            if len(words) >= config.max_blocks_per_page:
                return
            parsed_font = fonts.get(font_name) if font_name is not None else None
            decoded, missing = _decode_pdf_text(raw_bytes, parsed_font)
            if missing:
                unusual_font_holder[0] = True
            if not decoded:
                return
            effective_m = _mat_mul(tm, ctm)
            rot = (_mat_rotation_deg(effective_m) + page_rotate) % 360.0
            if rot > 180.0:
                rot -= 360.0
            finfo = (
                FontInfo(
                    font_name=parsed_font.info.font_name,
                    font_size=font_size * math.hypot(effective_m[0], effective_m[1]),
                    is_bold=parsed_font.info.is_bold,
                    is_italic=parsed_font.info.is_italic,
                    encoding=parsed_font.info.encoding,
                    has_to_unicode=parsed_font.info.has_to_unicode,
                    is_cid=parsed_font.info.is_cid,
                )
                if parsed_font is not None
                else FontInfo(font_name=font_name, font_size=abs(font_size))
            )
            # Split run into whitespace-delimited tokens with proportional x positions.
            cursor_x = 0.0
            for part_match in re.finditer(r"(\S+)|(\s+)", decoded):
                tok_text = part_match.group(0)
                w_local = _estimate_text_width(tok_text, font_size, tz, tc, tw)
                if part_match.group(1) is not None:
                    sx, sy = _mat_apply(effective_m, cursor_x, 0.0)
                    ex, ey = _mat_apply(effective_m, cursor_x + w_local, abs(font_size) * 0.85)
                    tx0, ty0 = _to_top_left(sx, sy)
                    tx1, ty1 = _to_top_left(ex, ey)
                    bbox = BoundingBox(
                        x0=min(tx0, tx1),
                        y0=min(ty0, ty1),
                        x1=max(tx0, tx1),
                        y1=max(ty0, ty1),
                    )
                    words.append(
                        WordToken(
                            text=tok_text,
                            bbox=bbox,
                            font=finfo,
                            rotation_deg=rot,
                            source_order_index=source_order[0],
                        )
                    )
                    source_order[0] += 1
                cursor_x += w_local
            tm = _mat_mul((1.0, 0.0, 0.0, 1.0, cursor_x, 0.0), tm)

        op_count = 0
        for kind, value in tokens:
            if kind != "op":
                operands.append((kind, value))
                continue
            op_count += 1
            if op_count > _MAX_OPS_PER_PAGE:
                raise ProcessingError(
                    "PDF page exceeded maximum operator count.",
                    code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    customer_message="A PDF page exceeded safe processing complexity.",
                )
            if op_count % 256 == 0 and time.monotonic() > deadline:
                raise ProcessingError(
                    "PDF page extraction timed out.",
                    code=ErrorCode.TIMEOUT_ERROR,
                    customer_message="Processing this PDF page exceeded the time limit.",
                )
            op = value
            nums = [v for k, v in operands if k == "num"]

            if op == "q":
                if len(gstack) < _MAX_GSTATE_DEPTH:
                    gstack.append((ctm, font_name, font_size, leading, tc, tw, tz))
            elif op == "Q":
                if gstack:
                    ctm, font_name, font_size, leading, tc, tw, tz = gstack.pop()
            elif op == "cm" and len(nums) >= 6:
                ctm = _mat_mul(
                    (nums[-6], nums[-5], nums[-4], nums[-3], nums[-2], nums[-1]), ctm
                )
            elif op == "BT":
                tm = _IDENTITY
                tlm = _IDENTITY
            elif op == "ET":
                pass
            elif op == "Tf" and len(operands) >= 2 and operands[-2][0] == "name":
                font_name = str(operands[-2][1])
                if nums:
                    font_size = float(nums[-1])
            elif op == "TL" and nums:
                leading = float(nums[-1])
            elif op == "Tc" and nums:
                tc = float(nums[-1])
            elif op == "Tw" and nums:
                tw = float(nums[-1])
            elif op == "Tz" and nums:
                tz = float(nums[-1])
            elif op == "Tm" and len(nums) >= 6:
                tm = (nums[-6], nums[-5], nums[-4], nums[-3], nums[-2], nums[-1])
                tlm = tm
            elif op == "Td" and len(nums) >= 2:
                tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, nums[-2], nums[-1]), tlm)
                tm = tlm
            elif op == "TD" and len(nums) >= 2:
                leading = -float(nums[-1])
                tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, nums[-2], nums[-1]), tlm)
                tm = tlm
            elif op == "T*":
                tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -leading), tlm)
                tm = tlm
            elif op == "Tj" and operands and operands[-1][0] in {"str", "hex"}:
                _emit_run(operands[-1][1])
            elif op == "TJ" and operands and operands[-1][0] == "arr":
                for ak, av in operands[-1][1]:
                    if ak in {"str", "hex"}:
                        _emit_run(av)
                    elif ak == "num":
                        shift = -(float(av) / 1000.0) * abs(font_size) * (tz / 100.0)
                        tm = _mat_mul((1.0, 0.0, 0.0, 1.0, shift, 0.0), tm)
            elif op == "'" and operands and operands[-1][0] in {"str", "hex"}:
                tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -leading), tlm)
                tm = tlm
                _emit_run(operands[-1][1])
            elif op == '"' and len(operands) >= 3 and operands[-1][0] in {"str", "hex"}:
                if len(nums) >= 2:
                    tw, tc = float(nums[-2]), float(nums[-1])
                tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -leading), tlm)
                tm = tlm
                _emit_run(operands[-1][1])
            elif op == "m" and len(nums) >= 2:
                pt = _mat_apply(ctm, nums[-2], nums[-1])
                path_start = path_cur = _to_top_left(pt[0], pt[1])
            elif op == "l" and len(nums) >= 2 and path_cur is not None:
                pt = _mat_apply(ctm, nums[-2], nums[-1])
                nxt_pt = _to_top_left(pt[0], pt[1])
                if abs(nxt_pt[1] - path_cur[1]) < 1.0 and abs(nxt_pt[0] - path_cur[0]) >= 10.0:
                    pending_lines.append(
                        RulingLine(
                            min(path_cur[0], nxt_pt[0]),
                            path_cur[1],
                            max(path_cur[0], nxt_pt[0]),
                            nxt_pt[1],
                            "H",
                        )
                    )
                elif abs(nxt_pt[0] - path_cur[0]) < 1.0 and abs(nxt_pt[1] - path_cur[1]) >= 10.0:
                    pending_lines.append(
                        RulingLine(
                            path_cur[0],
                            min(path_cur[1], nxt_pt[1]),
                            nxt_pt[0],
                            max(path_cur[1], nxt_pt[1]),
                            "V",
                        )
                    )
                path_cur = nxt_pt
            elif op == "re" and len(nums) >= 4:
                rx, ry, rw, rh = nums[-4], nums[-3], nums[-2], nums[-1]
                p0 = _to_top_left(*_mat_apply(ctm, rx, ry))
                p1 = _to_top_left(*_mat_apply(ctm, rx + rw, ry + rh))
                lx0, lx1 = min(p0[0], p1[0]), max(p0[0], p1[0])
                ly0, ly1 = min(p0[1], p1[1]), max(p0[1], p1[1])
                if lx1 - lx0 >= 10.0 and ly1 - ly0 <= 2.0:
                    pending_lines.append(RulingLine(lx0, ly0, lx1, ly1, "H"))
                elif ly1 - ly0 >= 10.0 and lx1 - lx0 <= 2.0:
                    pending_lines.append(RulingLine(lx0, ly0, lx1, ly1, "V"))
                elif lx1 - lx0 >= 10.0 and ly1 - ly0 >= 10.0:
                    pending_lines.extend(
                        [
                            RulingLine(lx0, ly0, lx1, ly0, "H"),
                            RulingLine(lx0, ly1, lx1, ly1, "H"),
                            RulingLine(lx0, ly0, lx0, ly1, "V"),
                            RulingLine(lx1, ly0, lx1, ly1, "V"),
                        ]
                    )
            elif op in {"S", "s", "B", "b", "f", "F", "f*"}:
                if op == "s" and path_start is not None and path_cur is not None:
                    dy_close = abs(path_start[1] - path_cur[1])
                    dx_close = abs(path_start[0] - path_cur[0])
                    if dy_close < 1.0 and dx_close >= 10.0:
                        pending_lines.append(
                            RulingLine(
                                min(path_start[0], path_cur[0]),
                                path_cur[1],
                                max(path_start[0], path_cur[0]),
                                path_start[1],
                                "H",
                            )
                        )
                rulings.extend(pending_lines)
                pending_lines.clear()
                path_start = path_cur = None
            elif op == "n":
                pending_lines.clear()
                path_start = path_cur = None
            elif op == "Do" and operands and operands[-1][0] == "name":
                obj_name = str(operands[-1][1])
                if isinstance(xobjects, dict) and obj_name in xobjects:
                    x_ref = xobjects[obj_name]
                    if isinstance(x_ref, _IndirectRef):
                        x_dict, x_raw = self._get_object(x_ref.obj_num)
                    else:
                        x_dict, x_raw = x_ref, None
                    if isinstance(x_dict, dict):
                        subtype = x_dict.get("/Subtype")
                        if subtype == "/Image":
                            p0 = _to_top_left(*_mat_apply(ctm, 0.0, 0.0))
                            p1 = _to_top_left(*_mat_apply(ctm, 1.0, 1.0))
                            bbox = BoundingBox(
                                x0=min(p0[0], p1[0]),
                                y0=min(p0[1], p1[1]),
                                x1=max(p0[0], p1[0]),
                                y1=max(p0[1], p1[1]),
                            )
                            images.append(
                                ImageRegion(
                                    bbox=bbox,
                                    width_pt=bbox.width,
                                    height_pt=bbox.height,
                                    area_ratio=min(1.0, bbox.area / max(page_area, 1.0)),
                                    object_name=obj_name.lstrip("/"),
                                )
                            )
                        elif subtype == "/Form" and isinstance(x_ref, _IndirectRef):
                            if depth >= config.max_form_recursion_depth:
                                warnings.append("Form XObject recursion cap reached.")
                            elif x_ref.obj_num in visited_forms:
                                warnings.append("Cyclic Form XObject reference skipped.")
                            else:
                                visited_forms.add(x_ref.obj_num)
                                form_bytes = self._decode_obj_stream(x_dict, x_raw)
                                form_res_raw = self._deref(x_dict.get("/Resources"))
                                form_res = (
                                    self._merge_resources(resources, form_res_raw)
                                    if isinstance(form_res_raw, dict)
                                    else resources
                                )
                                f_mat_raw = self._deref(x_dict.get("/Matrix"))
                                if isinstance(f_mat_raw, list) and len(f_mat_raw) >= 6:
                                    f_mat: Matrix = (
                                        float(f_mat_raw[0]),
                                        float(f_mat_raw[1]),
                                        float(f_mat_raw[2]),
                                        float(f_mat_raw[3]),
                                        float(f_mat_raw[4]),
                                        float(f_mat_raw[5]),
                                    )
                                    form_ctm = _mat_mul(f_mat, ctm)
                                else:
                                    form_ctm = ctm
                                self._interpret_stream(
                                    form_bytes,
                                    resources=form_res,
                                    fonts=self._load_fonts(form_res),
                                    page_width=page_width,
                                    page_height=page_height,
                                    page_area=page_area,
                                    page_rotate=page_rotate,
                                    box_origin=box_origin,
                                    initial_ctm=form_ctm,
                                    words=words,
                                    images=images,
                                    rulings=rulings,
                                    warnings=warnings,
                                    unusual_font_holder=unusual_font_holder,
                                    source_order=source_order,
                                    deadline=deadline,
                                    config=config,
                                    visited_forms=visited_forms,
                                    depth=depth + 1,
                                )
                                visited_forms.discard(x_ref.obj_num)
            operands.clear()


class StdlibPdfDocumentLoader:
    """Default pure-stdlib `PdfDocumentLoader` for DEX-2."""

    def open(self, path: Path, config: PdfExtractionConfig) -> StdlibPdfDocumentHandle:
        return StdlibPdfDocumentHandle(path, config)

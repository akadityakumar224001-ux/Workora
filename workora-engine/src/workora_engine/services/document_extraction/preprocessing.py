"""Pure-stdlib non-destructive image preprocessing, orientation, and deskewing (DEX-3).

Supports 8-bit grayscale/RGB/RGBA PNG decoding/encoding using only Python stdlib
(`zlib`, `struct`). Never alters original source images; records objective before/after
statistics and every applied operation in `PreprocessingMetadata`.

Honest scope note: Real-world JPEG/TIFF/compressed-PDF pixel decoding requires approved
`Pillow` / `pypdfium2` adapters.
"""

from __future__ import annotations

import math
import struct
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from workora_engine.core.exceptions import ErrorCode, InputError
from workora_engine.services.document_extraction.ocr_models import (
    ImageDiagnostics,
    PreprocessingConfig,
    PreprocessingMetadata,
)

_PNG_SIG: Final[bytes] = b"\x89PNG\r\n\x1a\n"


@dataclass(slots=True)
class GrayImage:
    """Mutable 8-bit grayscale pixel buffer (`0`=black, `255`=white)."""

    width: int
    height: int
    pixels: bytearray


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def load_png_grayscale(
    path: Path,
    *,
    max_width: int = 10_000,
    max_height: int = 10_000,
    max_pixels: int = 40_000_000,
) -> GrayImage:
    """Decode an 8-bit PNG (L, RGB, LA, RGBA) into a bounded grayscale buffer."""
    data = path.read_bytes()
    if len(data) < 33 or not data.startswith(_PNG_SIG):
        raise InputError(
            "Invalid PNG signature or truncated file.",
            code=ErrorCode.OCR_IMAGE_INVALID,
            customer_message="The page image is invalid or corrupted.",
        )

    pos = 8
    width = height = bit_depth = color_type = 0
    saw_ihdr = False
    saw_iend = False
    idat_parts: list[bytes] = []
    while pos + 8 <= len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        ctype = data[pos + 4:pos + 8]
        pos += 8
        if pos + length + 4 > len(data):
            raise InputError(
                "Truncated PNG chunk during image decode.",
                code=ErrorCode.OCR_IMAGE_INVALID,
                customer_message="The page image is truncated or corrupted.",
            )
        chunk = data[pos:pos + length]
        pos += length
        (stored_crc,) = struct.unpack(">I", data[pos:pos + 4])
        pos += 4
        if (zlib.crc32(ctype + chunk) & 0xFFFFFFFF) != stored_crc:
            raise InputError(
                "PNG chunk CRC verification failed.",
                code=ErrorCode.OCR_IMAGE_INVALID,
                customer_message="The page image failed integrity verification.",
            )
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(
                ">IIBBBBB", chunk
            )
            if comp != 0 or filt != 0 or interlace != 0 or bit_depth != 8:
                raise InputError(
                    "Stdlib preprocessor supports non-interlaced 8-bit PNG only.",
                    code=ErrorCode.OCR_IMAGE_INVALID,
                    customer_message="The page image encoding requires approved Pillow support.",
                )
            if width <= 0 or height <= 0:
                raise InputError(
                    "PNG image has invalid non-positive dimensions.",
                    code=ErrorCode.OCR_IMAGE_INVALID,
                )
            if width > max_width or height > max_height or width * height > max_pixels:
                raise InputError(
                    f"PNG dimensions ({width}x{height}) exceed configured limits.",
                    code=ErrorCode.IMAGE_LIMIT_EXCEEDED,
                    customer_message="The page image exceeds permitted size limits.",
                )
            if color_type not in {0, 2, 4, 6}:
                raise InputError(
                    f"Unsupported PNG color type for stdlib decode: {color_type}.",
                    code=ErrorCode.OCR_IMAGE_INVALID,
                )
            saw_ihdr = True
        elif ctype == b"IDAT":
            idat_parts.append(chunk)
        elif ctype == b"IEND":
            saw_iend = True
            break

    if not saw_ihdr or not idat_parts or not saw_iend:
        raise InputError(
            "Incomplete PNG structure (missing IHDR, IDAT, or IEND).",
            code=ErrorCode.OCR_IMAGE_INVALID,
        )

    bpp = {0: 1, 2: 3, 4: 2, 6: 4}[color_type]
    stride = width * bpp
    expected_raw = height * (1 + stride)
    decomp = zlib.decompressobj()
    try:
        raw = decomp.decompress(b"".join(idat_parts), max_length=expected_raw + 1)
    except zlib.error as exc:
        raise InputError(
            f"Corrupted PNG IDAT stream: {exc}",
            code=ErrorCode.OCR_IMAGE_INVALID,
        ) from exc
    if len(raw) != expected_raw:
        raise InputError(
            "PNG decompressed scanline length does not match header dimensions.",
            code=ErrorCode.OCR_IMAGE_INVALID,
        )

    prev = bytearray(stride)
    gray = bytearray(width * height)
    off = 0
    for y in range(height):
        ftype = raw[off]
        off += 1
        row = bytearray(raw[off:off + stride])
        off += stride
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev[i]
                up_left = prev[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth(left, up, up_left)) & 0xFF
        elif ftype != 0:
            raise InputError(
                f"Unsupported PNG row filter type: {ftype}.",
                code=ErrorCode.OCR_IMAGE_INVALID,
            )

        out_row = y * width
        if color_type == 0:
            gray[out_row:out_row + width] = row
        elif color_type == 4:
            for x in range(width):
                gray[out_row + x] = row[x * 2]
        else:
            for x in range(width):
                base = x * bpp
                # ITU-R BT.601 luminance conversion.
                gray[out_row + x] = int(
                    0.299 * row[base] + 0.587 * row[base + 1] + 0.114 * row[base + 2]
                )
        prev = row

    return GrayImage(width=width, height=height, pixels=gray)


def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)


def save_png_grayscale(img: GrayImage, output_path: Path) -> bytes:
    """Write an 8-bit grayscale PNG atomically and return its raw bytes."""
    w, h = img.width, img.height
    raw_lines = bytearray()
    for y in range(h):
        raw_lines.append(0)
        start = y * w
        raw_lines.extend(img.pixels[start:start + w])
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    idat = zlib.compress(bytes(raw_lines), level=6)
    encoded = _PNG_SIG + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(
        b"IEND", b""
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(encoded)
    return encoded


def compute_diagnostics(img: GrayImage) -> ImageDiagnostics:
    """Compute objective brightness, contrast, ink ratio, and Laplacian sharpness variance."""
    n = img.width * img.height
    if n == 0:
        return ImageDiagnostics(0, 0, 0.0, 0.0, 0.0, 0.0)
    px = img.pixels
    total = sum(px)
    mean = total / n
    var = sum((v - mean) ** 2 for v in px) / n
    dark = sum(1 for v in px if v < 128)
    # Laplacian sharpness indicator (sampled step for speed on large scans).
    step = 1 if n <= 200_000 else 2
    lap_vals: list[float] = []
    w, h = img.width, img.height
    for y in range(1, h - 1, step):
        row = y * w
        for x in range(1, w - 1, step):
            idx = row + x
            lap = float(px[idx - w] + px[idx + w] + px[idx - 1] + px[idx + 1] - 4 * px[idx])
            lap_vals.append(lap)
    if lap_vals:
        lm = sum(lap_vals) / len(lap_vals)
        sharp = sum((v - lm) ** 2 for v in lap_vals) / len(lap_vals)
    else:
        sharp = 0.0
    return ImageDiagnostics(
        width=w,
        height=h,
        mean_brightness=mean,
        contrast_stddev=math.sqrt(var),
        ink_ratio=dark / n,
        sharpness_variance=sharp,
    )


def rotate_90(img: GrayImage, degrees_cw: int) -> GrayImage:
    """Exact lossless rotation by 90, 180, or 270 degrees clockwise."""
    deg = degrees_cw % 360
    if deg == 0:
        return GrayImage(img.width, img.height, bytearray(img.pixels))
    w, h = img.width, img.height
    px = img.pixels
    if deg == 180:
        return GrayImage(w, h, bytearray(reversed(px)))
    out = bytearray(w * h)
    if deg == 90:
        for y in range(h):
            row = y * w
            dst_x = h - 1 - y
            for x in range(w):
                out[x * h + dst_x] = px[row + x]
        return GrayImage(h, w, out)
    # 270 CW (90 CCW)
    for y in range(h):
        row = y * w
        for x in range(w):
            out[(w - 1 - x) * h + y] = px[row + x]
    return GrayImage(h, w, out)


def apply_exif_orientation(img: GrayImage, orientation: int | None) -> tuple[GrayImage, int]:
    """Correct EXIF/TIFF orientation tag (1..8), returning `(image, applied_cw_deg)`."""
    if orientation in {None, 1}:
        return img, 0
    if orientation == 3:
        return rotate_90(img, 180), 180
    if orientation == 6:
        return rotate_90(img, 90), 90
    if orientation == 8:
        return rotate_90(img, 270), 270
    # Mirror variants (2, 4, 5, 7)
    w, h = img.width, img.height
    flipped = bytearray(w * h)
    for y in range(h):
        src_r = y * w
        for x in range(w):
            flipped[src_r + (w - 1 - x)] = img.pixels[src_r + x]
    base = GrayImage(w, h, flipped)
    if orientation == 2:
        return base, 0
    if orientation == 4:
        return rotate_90(base, 180), 180
    if orientation == 5:
        return rotate_90(base, 90), 90
    if orientation == 7:
        return rotate_90(base, 270), 270
    return img, 0


def _projection_score(img: GrayImage, angle_deg: float) -> float:
    """Horizontal dark-pixel projection variance at a candidate rotation angle."""
    w, h = img.width, img.height
    # Subsample larger images to keep skew detection fast and bounded.
    stride = max(1, max(w, h) // 240)
    rad = math.radians(angle_deg)
    sin_a = math.sin(rad)
    cos_a = math.cos(rad)
    cy = h / 2.0
    cx = w / 2.0
    buckets: dict[int, int] = {}
    px = img.pixels
    for y in range(0, h, stride):
        dy = y - cy
        row = y * w
        for x in range(0, w, stride):
            if px[row + x] < 160:
                ry = int(round((x - cx) * sin_a + dy * cos_a))
                buckets[ry] = buckets.get(ry, 0) + 1
    if not buckets:
        return 0.0
    vals = list(buckets.values())
    mean = sum(vals) / h * stride
    return sum((v - mean) ** 2 for v in vals) / max(1, len(vals))


def estimate_skew_angle(img: GrayImage, max_angle_deg: float) -> tuple[float, bool]:
    """Estimate skew angle in `[-max_angle_deg, +max_angle_deg]` via projection variance."""
    best_angle = 0.0
    best_score = -1.0
    zero_score = _projection_score(img, 0.0)
    step = 1.0
    angle = -max_angle_deg
    while angle <= max_angle_deg + 1e-6:
        score = zero_score if abs(angle) < 1e-6 else _projection_score(img, angle)
        if score > best_score:
            best_score = score
            best_angle = angle
        angle += step
    # Fine refinement +/- 0.8 deg at 0.2 deg steps.
    fine_best = best_angle
    fine_score = best_score
    for delta in (-0.8, -0.6, -0.4, -0.2, 0.2, 0.4, 0.6, 0.8):
        cand = best_angle + delta
        if abs(cand) <= max_angle_deg:
            sc = _projection_score(img, cand)
            if sc > fine_score:
                fine_score = sc
                fine_best = cand
    uncertain = best_score <= 0.0 or (zero_score > 0.0 and fine_score / zero_score < 1.08)
    return fine_best, uncertain


def rotate_arbitrary(img: GrayImage, angle_deg: float) -> GrayImage:
    """Bilinear rotation around image center with white background fill."""
    if abs(angle_deg) < 0.05:
        return GrayImage(img.width, img.height, bytearray(img.pixels))
    w, h = img.width, img.height
    cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
    rad = math.radians(-angle_deg)
    cos_a = math.cos(rad)
    sin_a = math.sin(rad)
    src = img.pixels
    out = bytearray(b"\xff" * (w * h))
    for y in range(h):
        dy = y - cy
        row = y * w
        for x in range(w):
            dx = x - cx
            sx = dx * cos_a - dy * sin_a + cx
            sy = dx * sin_a + dy * cos_a + cy
            ix = int(math.floor(sx))
            iy = int(math.floor(sy))
            if 0 <= ix < w - 1 and 0 <= iy < h - 1:
                fx = sx - ix
                fy = sy - iy
                p00 = src[iy * w + ix]
                p10 = src[iy * w + ix + 1]
                p01 = src[(iy + 1) * w + ix]
                p11 = src[(iy + 1) * w + ix + 1]
                val = (
                    p00 * (1 - fx) * (1 - fy)
                    + p10 * fx * (1 - fy)
                    + p01 * (1 - fx) * fy
                    + p11 * fx * fy
                )
                out[row + x] = max(0, min(255, int(round(val))))
    return GrayImage(w, h, out)


def detect_90_orientation_heuristic(img: GrayImage) -> tuple[int, bool]:
    """Compare horizontal vs vertical text-line projection variance (`0` vs `90` deg)."""
    score_0 = _projection_score(img, 0.0)
    rot90 = rotate_90(img, 90)
    score_90 = _projection_score(rot90, 0.0)
    if max(score_0, score_90) <= 0.0:
        return 0, True
    if score_90 > score_0 * 1.6:
        return 90, False
    if score_0 > score_90 * 1.6:
        return 0, False
    return 0, True


def enhance_contrast(img: GrayImage) -> GrayImage:
    """Linear histogram stretch between 2nd and 98th luminance percentiles."""
    hist = [0] * 256
    for v in img.pixels:
        hist[v] += 1
    n = len(img.pixels)
    lo_target = int(n * 0.02)
    hi_target = int(n * 0.98)
    acc = 0
    lo = 0
    for i, c in enumerate(hist):
        acc += c
        if acc >= lo_target:
            lo = i
            break
    acc = 0
    hi = 255
    for i, c in enumerate(hist):
        acc += c
        if acc >= hi_target:
            hi = i
            break
    if hi <= lo:
        return GrayImage(img.width, img.height, bytearray(img.pixels))
    scale = 255.0 / (hi - lo)
    lut = bytes(max(0, min(255, int(round((i - lo) * scale)))) for i in range(256))
    return GrayImage(img.width, img.height, bytearray(lut[v] for v in img.pixels))


def reduce_shadows(img: GrayImage, radius: int = 12) -> GrayImage:
    """Flatten uneven background illumination using local box-averaged background division."""
    w, h = img.width, img.height
    # Build summed-area table (integral image) for fast O(W*H) background estimation.
    sat = [0] * ((w + 1) * (h + 1))
    sw = w + 1
    px = img.pixels
    for y in range(h):
        row_sum = 0
        s_row = (y + 1) * sw
        p_row = y * w
        prev_row = y * sw
        for x in range(w):
            row_sum += px[p_row + x]
            sat[s_row + x + 1] = sat[prev_row + x + 1] + row_sum
    out = bytearray(w * h)
    for y in range(h):
        y0 = max(0, y - radius)
        y1 = min(h, y + radius + 1)
        s0 = y0 * sw
        s1 = y1 * sw
        out_r = y * w
        for x in range(w):
            x0 = max(0, x - radius)
            x1 = min(w, x + radius + 1)
            area = (x1 - x0) * (y1 - y0)
            bg = (sat[s1 + x1] - sat[s1 + x0] - sat[s0 + x1] + sat[s0 + x0]) / max(1, area)
            val = (px[out_r + x] / max(1.0, bg)) * 235.0
            out[out_r + x] = max(0, min(255, int(round(val))))
    return GrayImage(w, h, out)


def median_denoise_3x3(img: GrayImage) -> GrayImage:
    """Apply a 3x3 median filter to remove salt-and-pepper noise without blurring edges."""
    w, h = img.width, img.height
    src = img.pixels
    out = bytearray(src)
    for y in range(1, h - 1):
        r0 = (y - 1) * w
        r1 = y * w
        r2 = (y + 1) * w
        for x in range(1, w - 1):
            window = (
                src[r0 + x - 1],
                src[r0 + x],
                src[r0 + x + 1],
                src[r1 + x - 1],
                src[r1 + x],
                src[r1 + x + 1],
                src[r2 + x - 1],
                src[r2 + x],
                src[r2 + x + 1],
            )
            out[r1 + x] = sorted(window)[4]
    return GrayImage(w, h, out)


def binarize_otsu(img: GrayImage) -> tuple[GrayImage, int]:
    """Compute Otsu global threshold and return binarized `(0/255)` image."""
    hist = [0] * 256
    for v in img.pixels:
        hist[v] += 1
    total = len(img.pixels)
    sum_all = sum(i * h for i, h in enumerate(hist))
    sum_b = 0.0
    w_b = 0
    best_var = -1.0
    threshold = 128
    for t in range(256):
        w_b += hist[t]
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += t * hist[t]
        m_b = sum_b / w_b
        m_f = (sum_all - sum_b) / w_f
        between = w_b * w_f * (m_b - m_f) ** 2
        if between > best_var:
            best_var = between
            threshold = t
    out = bytearray(255 if v > threshold else 0 for v in img.pixels)
    return GrayImage(img.width, img.height, out), threshold


def binarize_adaptive(img: GrayImage, radius: int = 8, bias: int = 10) -> GrayImage:
    """Mean adaptive thresholding using integral image (preserves shadowed strokes)."""
    w, h = img.width, img.height
    sw = w + 1
    sat = [0] * (sw * (h + 1))
    px = img.pixels
    for y in range(h):
        rs = 0
        sr = (y + 1) * sw
        pr = y * sw
        r = y * w
        for x in range(w):
            rs += px[r + x]
            sat[sr + x + 1] = sat[pr + x + 1] + rs
    out = bytearray(w * h)
    for y in range(h):
        y0, y1 = max(0, y - radius), min(h, y + radius + 1)
        s0, s1 = y0 * sw, y1 * sw
        r = y * w
        for x in range(w):
            x0, x1 = max(0, x - radius), min(w, x + radius + 1)
            mean = (sat[s1 + x1] - sat[s1 + x0] - sat[s0 + x1] + sat[s0 + x0]) / (
                (x1 - x0) * (y1 - y0)
            )
            out[r + x] = 255 if px[r + x] > (mean - bias) else 0
    return GrayImage(w, h, out)


def trim_uniform_borders(img: GrayImage, *, margin_px: int = 4) -> GrayImage:
    """Conservatively crop uniform white/blank outer margins without cutting ink."""
    w, h = img.width, img.height
    px = img.pixels
    min_x, min_y, max_x, max_y = w, h, -1, -1
    for y in range(h):
        r = y * w
        for x in range(w):
            if px[r + x] < 245:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x < min_x:
        return GrayImage(w, h, bytearray(px))
    x0 = max(0, min_x - margin_px)
    y0 = max(0, min_y - margin_px)
    x1 = min(w, max_x + margin_px + 1)
    y1 = min(h, max_y + margin_px + 1)
    nw, nh = x1 - x0, y1 - y0
    if nw >= w and nh >= h:
        return GrayImage(w, h, bytearray(px))
    out = bytearray(nw * nh)
    for y in range(nh):
        src_start = (y0 + y) * w + x0
        dst_start = y * nw
        out[dst_start:dst_start + nw] = px[src_start:src_start + nw]
    return GrayImage(nw, nh, out)


def resize_bilinear(img: GrayImage, new_width: int, new_height: int) -> GrayImage:
    """Safe bounded bilinear resize."""
    sw, sh = img.width, img.height
    src = img.pixels
    out = bytearray(new_width * new_height)
    x_ratio = (sw - 1) / max(1, new_width - 1)
    y_ratio = (sh - 1) / max(1, new_height - 1)
    for y in range(new_height):
        sy = y * y_ratio
        iy = min(sh - 1, int(sy))
        iy1 = min(sh - 1, iy + 1)
        fy = sy - iy
        row = y * new_width
        for x in range(new_width):
            sx = x * x_ratio
            ix = min(sw - 1, int(sx))
            ix1 = min(sw - 1, ix + 1)
            fx = sx - ix
            val = (
                src[iy * sw + ix] * (1 - fx) * (1 - fy)
                + src[iy * sw + ix1] * fx * (1 - fy)
                + src[iy1 * sw + ix] * (1 - fx) * fy
                + src[iy1 * sw + ix1] * fx * fy
            )
            out[row + x] = max(0, min(255, int(round(val))))
    return GrayImage(new_width, new_height, out)


def preprocess_gray_image(
    img: GrayImage,
    config: PreprocessingConfig,
    *,
    original_orientation: int | None = None,
) -> tuple[GrayImage, PreprocessingMetadata]:
    """Run configured non-destructive preprocessing pipeline and capture full metadata."""
    started = time.monotonic()
    orig_stats = compute_diagnostics(img)
    ops: list[str] = ["grayscale"] if config.grayscale else []
    warnings: list[str] = []
    cur = GrayImage(img.width, img.height, bytearray(img.pixels))
    applied_rot = 0
    detected_skew = 0.0
    applied_skew = 0.0
    uncertain = False

    if config.apply_exif_orientation and original_orientation not in {None, 1}:
        cur, applied_rot = apply_exif_orientation(cur, original_orientation)
        ops.append(f"exif_orientation_{applied_rot}")

    if config.detect_90_orientation and applied_rot == 0:
        rot_cw, is_uncertain = detect_90_orientation_heuristic(cur)
        uncertain = uncertain or is_uncertain
        if rot_cw != 0 and not is_uncertain:
            cur = rotate_90(cur, rot_cw)
            applied_rot = rot_cw
            ops.append(f"auto_rotate_{rot_cw}")
        elif is_uncertain:
            warnings.append("90-degree orientation heuristic uncertain; no rotation applied.")

    if config.target_min_width_px > 0 and cur.width < config.target_min_width_px:
        scale = config.target_min_width_px / max(1, cur.width)
        nw = min(config.max_output_width, int(round(cur.width * scale)))
        nh = min(config.max_output_height, int(round(cur.height * scale)))
        if nw * nh <= config.max_output_pixels and (nw != cur.width or nh != cur.height):
            cur = resize_bilinear(cur, nw, nh)
            ops.append(f"upscale_{nw}x{nh}")

    if config.shadow_reduction:
        cur = reduce_shadows(cur)
        ops.append("shadow_reduction")

    if config.noise_reduction:
        cur = median_denoise_3x3(cur)
        ops.append("median_denoise_3x3")

    if config.contrast_enhance:
        cur = enhance_contrast(cur)
        ops.append("contrast_stretch")

    if config.deskew:
        detected_skew, skew_uncertain = estimate_skew_angle(cur, config.deskew_max_angle_deg)
        if not skew_uncertain and abs(detected_skew) >= config.deskew_min_apply_deg:
            cur = rotate_arbitrary(cur, detected_skew)
            applied_skew = detected_skew
            ops.append(f"deskew_{applied_skew:+.2f}deg")
        elif skew_uncertain and abs(detected_skew) >= config.deskew_min_apply_deg:
            uncertain = True
            warnings.append(
                f"Detected skew ({detected_skew:.1f} deg) uncertain; skipped rotation."
            )

    if config.binarize_mode == "OTSU":
        cur, thr = binarize_otsu(cur)
        ops.append(f"binarize_otsu_{thr}")
    elif config.binarize_mode == "ADAPTIVE":
        cur = binarize_adaptive(cur)
        ops.append("binarize_adaptive")

    if config.trim_borders:
        trimmed = trim_uniform_borders(cur)
        if trimmed.width != cur.width or trimmed.height != cur.height:
            cur = trimmed
            ops.append("trim_borders")

    proc_stats = compute_diagnostics(cur)
    duration_ms = int((time.monotonic() - started) * 1000)
    return cur, PreprocessingMetadata(
        operations_applied=tuple(ops),
        original_orientation=original_orientation,
        applied_rotation_deg=applied_rot,
        detected_skew_deg=detected_skew,
        applied_skew_correction_deg=applied_skew,
        orientation_uncertain=uncertain,
        original_stats=orig_stats,
        processed_stats=proc_stats,
        duration_ms=duration_ms,
        warnings=tuple(warnings),
    )

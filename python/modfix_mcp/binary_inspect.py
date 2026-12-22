"""Pure-MIT binary buffer inspectors for Position, Blend (VG), Index (.ib), VertexColor, and EFMI 560B ShapeKeys."""

from __future__ import annotations

import math
import struct
from typing import Any


def inspect_position_buffer(data: bytes, stride: int = 40) -> dict[str, Any]:
    """Inspect Position.buf xyz f32 triples for AABB, centroid, extent, NaN/Inf, and degenerate zero vertices."""
    if stride < 12 or len(data) < stride:
        return {
            "vertex_count": 0,
            "aabb_min": None,
            "aabb_max": None,
            "centroid": None,
            "extent": None,
            "nan_or_inf_count": 0,
            "zero_position_count": 0,
        }

    count = len(data) // stride
    min_x = min_y = min_z = math.inf
    max_x = max_y = max_z = -math.inf
    sum_x = sum_y = sum_z = 0.0
    valid = 0
    nan_inf = 0
    zeros = 0

    for i in range(count):
        x, y, z = struct.unpack_from("<fff", data, i * stride)
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            nan_inf += 1
            continue
        if x == 0.0 and y == 0.0 and z == 0.0:
            zeros += 1
        min_x = min(min_x, x)
        min_y = min(min_y, y)
        min_z = min(min_z, z)
        max_x = max(max_x, x)
        max_y = max(max_y, y)
        max_z = max(max_z, z)
        sum_x += x
        sum_y += y
        sum_z += z
        valid += 1

    if valid == 0:
        return {
            "vertex_count": count,
            "aabb_min": None,
            "aabb_max": None,
            "centroid": None,
            "extent": None,
            "nan_or_inf_count": nan_inf,
            "zero_position_count": zeros,
        }

    return {
        "vertex_count": count,
        "aabb_min": [round(min_x, 6), round(min_y, 6), round(min_z, 6)],
        "aabb_max": [round(max_x, 6), round(max_y, 6), round(max_z, 6)],
        "centroid": [round(sum_x / valid, 6), round(sum_y / valid, 6), round(sum_z / valid, 6)],
        "extent": [
            round(max_x - min_x, 6),
            round(max_y - min_y, 6),
            round(max_z - min_z, 6),
        ],
        "nan_or_inf_count": nan_inf,
        "zero_position_count": zeros,
    }


def inspect_blend_buffer(
    data: bytes,
    stride: int = 32,
    *,
    max_bones: int = 256,
) -> dict[str, Any]:
    """Inspect Blend.buf Vertex Group indices and weights (supports 32B f32x4+u32x4, 16B u16x4+u16x4, 8B u8x4+u8x4)."""
    if stride <= 0 or len(data) < stride:
        return {
            "vertex_count": 0,
            "layout": "unknown",
            "min_vg": None,
            "max_vg": None,
            "unique_vg_count": 0,
            "exceeds_bone_palette": False,
            "bad_weight_sum_count": 0,
            "nan_or_inf_count": 0,
        }

    count = len(data) // stride
    unique_vgs: set[int] = set()
    bad_weights = 0
    nan_inf = 0

    if stride >= 32:
        layout = "f32x4_u32x4"
        for i in range(count):
            off = i * stride
            w0, w1, w2, w3, i0, i1, i2, i3 = struct.unpack_from("<4f4I", data, off)
            ws = (w0, w1, w2, w3)
            if not all(math.isfinite(w) for w in ws):
                nan_inf += 1
                continue
            wsum = w0 + w1 + w2 + w3
            if wsum > 1e-4 and abs(wsum - 1.0) > 0.05:
                bad_weights += 1
            for w, idx in zip(ws, (i0, i1, i2, i3)):
                if w > 0.0:
                    unique_vgs.add(idx)
    elif stride == 16:
        layout = "u16x4_unorm_u16x4"
        for i in range(count):
            w0, w1, w2, w3, i0, i1, i2, i3 = struct.unpack_from("<4H4H", data, i * 16)
            ws = (w0 / 65535.0, w1 / 65535.0, w2 / 65535.0, w3 / 65535.0)
            wsum = sum(ws)
            if wsum > 1e-4 and abs(wsum - 1.0) > 0.05:
                bad_weights += 1
            for w, idx in zip(ws, (i0, i1, i2, i3)):
                if w > 0.0:
                    unique_vgs.add(idx)
    elif stride == 8:
        layout = "u8x4_unorm_u8x4"
        for i in range(count):
            w0, w1, w2, w3, i0, i1, i2, i3 = struct.unpack_from("<4B4B", data, i * 8)
            ws = (w0 / 255.0, w1 / 255.0, w2 / 255.0, w3 / 255.0)
            wsum = sum(ws)
            if wsum > 1e-4 and abs(wsum - 1.0) > 0.05:
                bad_weights += 1
            for w, idx in zip(ws, (i0, i1, i2, i3)):
                if w > 0.0:
                    unique_vgs.add(idx)
    else:
        return {
            "vertex_count": count,
            "layout": f"unsupported_stride_{stride}",
            "min_vg": None,
            "max_vg": None,
            "unique_vg_count": 0,
            "exceeds_bone_palette": False,
            "bad_weight_sum_count": 0,
            "nan_or_inf_count": 0,
        }

    max_vg = max(unique_vgs) if unique_vgs else None
    min_vg = min(unique_vgs) if unique_vgs else None
    return {
        "vertex_count": count,
        "layout": layout,
        "min_vg": min_vg,
        "max_vg": max_vg,
        "unique_vg_count": len(unique_vgs),
        "exceeds_bone_palette": max_vg is not None and max_vg >= max_bones,
        "bad_weight_sum_count": bad_weights,
        "nan_or_inf_count": nan_inf,
    }


def inspect_index_buffer(
    data: bytes,
    stride: int = 4,
    *,
    vertex_count: int | None = None,
) -> dict[str, Any]:
    """Inspect .ib triangle index buffer (R32_UINT stride=4 or R16_UINT stride=2)."""
    if stride not in (2, 4) or len(data) < stride:
        return {
            "index_count": 0,
            "triangle_count": 0,
            "triangle_aligned": False,
            "min_index": None,
            "max_index": None,
            "degenerate_triangles": 0,
            "out_of_bounds_count": 0,
        }

    fmt_char = "<I" if stride == 4 else "<H"
    count = len(data) // stride
    indices = [struct.unpack_from(fmt_char, data, i * stride)[0] for i in range(count)]
    tri_count = count // 3
    degen = 0
    for t in range(tri_count):
        a, b, c = indices[t * 3], indices[t * 3 + 1], indices[t * 3 + 2]
        if a == b or b == c or a == c:
            degen += 1
    oob = (
        sum(1 for idx in indices if idx >= vertex_count)
        if vertex_count is not None
        else 0
    )
    return {
        "index_count": count,
        "triangle_count": tri_count,
        "triangle_aligned": count % 3 == 0,
        "min_index": min(indices) if indices else None,
        "max_index": max(indices) if indices else None,
        "degenerate_triangles": degen,
        "out_of_bounds_count": oob,
    }


def inspect_vertex_color_buffer(
    data: bytes,
    stride: int = 12,
    *,
    color_offset: int = 0,
    game_id: str | None = None,
    outline_range: list[int] | None = None,
) -> dict[str, Any]:
    """Inspect RGBA u8x4 vertex color channel distribution and game-specific outline channel health."""
    if stride < color_offset + 4 or len(data) < stride:
        return {
            "vertex_count": 0,
            "channels": {},
            "outline_channel": None,
            "outline_warning": "buffer_too_small",
        }

    count = len(data) // stride
    mins = [255, 255, 255, 255]
    maxs = [0, 0, 0, 0]
    sums = [0, 0, 0, 0]
    for i in range(count):
        off = i * stride + color_offset
        r, g, b, a = data[off], data[off + 1], data[off + 2], data[off + 3]
        for ci, val in enumerate((r, g, b, a)):
            mins[ci] = min(mins[ci], val)
            maxs[ci] = max(maxs[ci], val)
            sums[ci] += val

    names = ("R", "G", "B", "A")
    channels = {
        names[ci]: {
            "min": mins[ci],
            "max": maxs[ci],
            "mean": round(sums[ci] / count, 2),
        }
        for ci in range(4)
    }

    gid = (game_id or "").lower()
    outline_ch: str | None = None
    warning: str | None = None
    if gid == "gimi":
        outline_ch = "A"
        lo, hi = (outline_range[0], outline_range[1]) if outline_range and len(outline_range) == 2 else (80, 130)
        mean_a = channels["A"]["mean"]
        if channels["A"]["max"] == 0:
            warning = "GIMI vertex color A channel (outline thickness) is all-zero; outlines will vanish."
        elif mean_a < lo or mean_a > hi:
            warning = f"GIMI vertex color A mean ({mean_a}) is outside typical outline range [{lo}, {hi}]."
    elif gid == "zzmi":
        outline_ch = "R"
        if channels["R"]["max"] == 0:
            warning = "ZZMI vertex color R channel (outline) is all-zero."

    return {
        "vertex_count": count,
        "channels": channels,
        "outline_channel": outline_ch,
        "outline_warning": warning,
    }


def enrich_efmi_shapekeys(
    batch_configs: bytes,
    vertex_ids: bytes,
    vertex_offsets: bytes,
    base: dict[str, Any],
) -> dict[str, Any]:
    """Validate EFMI 560B range table (bytes 48..560), max vertex id, and FP16 offset finiteness."""
    out = dict(base)
    non_zero_ranges = 0
    if len(batch_configs) >= 560:
        ranges = struct.unpack_from("<128I", batch_configs, 48)
        non_zero_ranges = sum(1 for v in ranges if v != 0)

    ids_count = len(vertex_ids) // 4
    max_vid = max(struct.unpack_from(f"<{ids_count}I", vertex_ids, 0)) if ids_count > 0 else None

    fp16_count = len(vertex_offsets) // 2
    nan_inf_fp16 = 0
    for i in range(fp16_count):
        val = struct.unpack_from("<e", vertex_offsets, i * 2)[0]
        if not math.isfinite(val):
            nan_inf_fp16 += 1

    out["non_zero_range_entries"] = non_zero_ranges
    out["max_vertex_id"] = max_vid
    out["offsets_nan_or_inf_fp16"] = nan_inf_fp16
    return out

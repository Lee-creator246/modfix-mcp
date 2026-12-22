"""Pure-MIT zero-GPU-dependency headless 3D multi-view mesh renderer for offline visual verification.

Reads 3DMigoto/XXMI Position (.buf) + Index (.ib) binary buffers, rasterizes 4 canonical
orthographic views (front, back, left, right) with a Z-buffer and face-normal directional shading,
and encodes standard 8-bit RGB PNG files directly usable by `verify_visual_offline` or VLM inspection.
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path
from typing import Any

VIEW_NAMES: tuple[str, ...] = ("front", "back", "left", "right")


def _encode_png_rgb(width: int, height: int, rgb: bytes) -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = bytearray()
    stride = width * 3
    for y in range(height):
        rows.append(0)  # Filter None
        rows.extend(rgb[y * stride : (y + 1) * stride])
    idat = zlib.compress(bytes(rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _load_mesh(
    pos_bytes: bytes,
    ib_bytes: bytes,
    *,
    pos_stride: int = 40,
    ib_stride: int | None = None,
) -> dict[str, Any]:
    if pos_stride < 12:
        raise ValueError(f"Position stride must be >= 12, got {pos_stride}")
    vcount = len(pos_bytes) // pos_stride
    vertices: list[tuple[float, float, float]] = []
    nan_count = 0
    min_x = min_y = min_z = math.inf
    max_x = max_y = max_z = -math.inf

    for i in range(vcount):
        x, y, z = struct.unpack_from("<fff", pos_bytes, i * pos_stride)
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            nan_count += 1
            vertices.append((0.0, 0.0, 0.0))
            continue
        vertices.append((x, y, z))
        min_x = min(min_x, x)
        min_y = min(min_y, y)
        min_z = min(min_z, z)
        max_x = max(max_x, x)
        max_y = max(max_y, y)
        max_z = max(max_z, z)

    eff_ib_stride = ib_stride if ib_stride in (2, 4) else (4 if len(ib_bytes) % 4 == 0 else 2)
    fmt = "<I" if eff_ib_stride == 4 else "<H"
    icount = len(ib_bytes) // eff_ib_stride
    tcount = icount // 3
    triangles: list[tuple[int, int, int]] = []
    oob_count = 0
    degen_count = 0
    for t in range(tcount):
        base = t * 3 * eff_ib_stride
        a = struct.unpack_from(fmt, ib_bytes, base)[0]
        b = struct.unpack_from(fmt, ib_bytes, base + eff_ib_stride)[0]
        c = struct.unpack_from(fmt, ib_bytes, base + 2 * eff_ib_stride)[0]
        if a >= vcount or b >= vcount or c >= vcount:
            oob_count += 1
            continue
        if a == b or b == c or a == c:
            degen_count += 1
            continue
        triangles.append((a, b, c))

    if math.isfinite(min_x):
        cx = 0.5 * (min_x + max_x)
        cy = 0.5 * (min_y + max_y)
        cz = 0.5 * (min_z + max_z)
        ext = (max_x - min_x, max_y - min_y, max_z - min_z)
        max_span = max(ext[0], ext[1], ext[2], 1e-5)
        bounds = {
            "aabb_min": [round(min_x, 6), round(min_y, 6), round(min_z, 6)],
            "aabb_max": [round(max_x, 6), round(max_y, 6), round(max_z, 6)],
            "center": (cx, cy, cz),
            "scale": max_span,
        }
    else:
        bounds = {
            "aabb_min": None,
            "aabb_max": None,
            "center": (0.0, 0.0, 0.0),
            "scale": 1.0,
        }

    return {
        "vertices": vertices,
        "triangles": triangles,
        "vertex_count": vcount,
        "triangle_count": tcount,
        "valid_triangle_count": len(triangles),
        "nan_vertex_count": nan_count,
        "oob_triangle_count": oob_count,
        "degenerate_triangle_count": degen_count,
        "bounds": bounds,
    }


def _project_point(
    x: float, y: float, z: float, view_name: str
) -> tuple[float, float, float]:
    """Orthographic camera transform returning (cam_x, cam_y, cam_depth_toward_camera)."""
    if view_name == "front":
        return x, y, z
    if view_name == "back":
        return -x, y, -z
    if view_name == "left":
        return z, y, -x
    # right
    return -z, y, x


def _edge_fn(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> float:
    return (px - ax) * (by - ay) - (py - ay) * (bx - ax)


def _rasterize_view(
    vertices: list[tuple[float, float, float]],
    triangles: list[tuple[int, int, int]],
    center: tuple[float, float, float],
    scale: float,
    view_name: str,
    width: int,
    height: int,
    *,
    max_triangles: int = 100000,
) -> tuple[bytes, float]:
    """Rasterize normalized triangles with Z-buffer & face-normal shading, returning (rgb_bytes, coverage)."""
    bg = (18, 22, 28)
    rgb = bytearray(width * height * 3)
    for idx in range(0, len(rgb), 3):
        rgb[idx] = bg[0]
        rgb[idx + 1] = bg[1]
        rgb[idx + 2] = bg[2]

    zbuf = [-math.inf] * (width * height)
    cx, cy, cz = center
    inv_scale = 1.6 / max(scale, 1e-6)  # Fits object into [-0.8, +0.8] NDC
    half_w = 0.5 * width
    half_h = 0.5 * height

    step = max(1, len(triangles) // max_triangles) if len(triangles) > max_triangles else 1
    sampled = triangles[::step]

    # Directional key light in camera space
    lx, ly, lz = 0.35, 0.55, 0.76

    for a, b, c in sampled:
        vx0, vy0, vz0 = vertices[a]
        vx1, vy1, vz1 = vertices[b]
        vx2, vy2, vz2 = vertices[c]

        p0x, p0y, p0z = _project_point((vx0 - cx) * inv_scale, (vy0 - cy) * inv_scale, (vz0 - cz) * inv_scale, view_name)
        p1x, p1y, p1z = _project_point((vx1 - cx) * inv_scale, (vy1 - cy) * inv_scale, (vz1 - cz) * inv_scale, view_name)
        p2x, p2y, p2z = _project_point((vx2 - cx) * inv_scale, (vy2 - cy) * inv_scale, (vz2 - cz) * inv_scale, view_name)

        # Face normal in camera space for normal-tinted directional shading
        e1x, e1y, e1z = p1x - p0x, p1y - p0y, p1z - p0z
        e2x, e2y, e2z = p2x - p0x, p2y - p0y, p2z - p0z
        nx = e1y * e2z - e1z * e2y
        ny = e1z * e2x - e1x * e2z
        nz = e1x * e2y - e1y * e2x
        nlen = math.sqrt(nx * nx + ny * ny + nz * nz)
        if nlen <= 1e-10:
            continue
        nx, ny, nz = nx / nlen, ny / nlen, nz / nlen
        # Double-sided illumination with distinct tint if back-facing (helps spot flipped normals!)
        ndotl = abs(nx * lx + ny * ly + nz * lz)
        shade = 0.25 + 0.75 * ndotl
        if nz >= 0.0:
            r_col = int(max(0, min(255, (0.5 + 0.45 * nx) * 255.0 * shade)))
            g_col = int(max(0, min(255, (0.5 + 0.45 * ny) * 255.0 * shade)))
            b_col = int(max(0, min(255, (0.55 + 0.40 * nz) * 255.0 * shade)))
        else:
            # Back-facing triangles rendered in muted warm magenta to flag inverted winding
            r_col = int(max(0, min(255, 210.0 * shade)))
            g_col = int(max(0, min(255, 75.0 * shade)))
            b_col = int(max(0, min(255, 160.0 * shade)))

        sx0, sy0 = (p0x + 1.0) * half_w, (1.0 - p0y) * half_h
        sx1, sy1 = (p1x + 1.0) * half_w, (1.0 - p1y) * half_h
        sx2, sy2 = (p2x + 1.0) * half_w, (1.0 - p2y) * half_h

        area = _edge_fn(sx0, sy0, sx1, sy1, sx2, sy2)
        if abs(area) <= 1e-6:
            continue
        inv_area = 1.0 / area

        min_px = max(0, math.floor(min(sx0, sx1, sx2)))
        max_px = min(width - 1, math.ceil(max(sx0, sx1, sx2)))
        min_py = max(0, math.floor(min(sy0, sy1, sy2)))
        max_py = min(height - 1, math.ceil(max(sy0, sy1, sy2)))
        if min_px > max_px or min_py > max_py:
            continue

        painted = False
        for py in range(min_py, max_py + 1):
            cy_px = py + 0.5
            row_off = py * width
            for px in range(min_px, max_px + 1):
                cx_px = px + 0.5
                w0 = _edge_fn(sx1, sy1, sx2, sy2, cx_px, cy_px) * inv_area
                if w0 < 0.0:
                    continue
                w1 = _edge_fn(sx2, sy2, sx0, sy0, cx_px, cy_px) * inv_area
                if w1 < 0.0:
                    continue
                w2 = 1.0 - w0 - w1
                if w2 < 0.0:
                    continue
                z = w0 * p0z + w1 * p1z + w2 * p2z
                zi = row_off + px
                if z > zbuf[zi]:
                    zbuf[zi] = z
                    pi = zi * 3
                    rgb[pi] = r_col
                    rgb[pi + 1] = g_col
                    rgb[pi + 2] = b_col
                painted = True

        # Sub-pixel triangle splat so high-poly character meshes render solid instead of speckled
        if not painted:
            cpx = int((sx0 + sx1 + sx2) / 3.0)
            cpy = int((sy0 + sy1 + sy2) / 3.0)
            if 0 <= cpx < width and 0 <= cpy < height:
                z = (p0z + p1z + p2z) / 3.0
                zi = cpy * width + cpx
                if z > zbuf[zi]:
                    zbuf[zi] = z
                    pi = zi * 3
                    rgb[pi] = r_col
                    rgb[pi + 1] = g_col
                    rgb[pi + 2] = b_col

    covered = sum(1 for z in zbuf if z > -math.inf)
    coverage = round(covered / max(width * height, 1), 4)
    return bytes(rgb), coverage


def render_mesh_multiview(
    pos_path: Path,
    ib_path: Path,
    out_dir: Path,
    *,
    pos_stride: int = 40,
    ib_stride: int | None = None,
    width: int = 128,
    height: int = 128,
    camera_bounds: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Render 4 canonical views (front/back/left/right) of a mesh into out_dir and return metadata."""
    mesh = _load_mesh(
        pos_path.read_bytes(),
        ib_path.read_bytes(),
        pos_stride=pos_stride,
        ib_stride=ib_stride,
    )
    bounds = camera_bounds or mesh["bounds"]
    out_dir.mkdir(parents=True, exist_ok=True)

    rendered_views: dict[str, dict[str, Any]] = {}
    for vname in VIEW_NAMES:
        rgb, coverage = _rasterize_view(
            mesh["vertices"],
            mesh["triangles"],
            bounds["center"],
            bounds["scale"],
            vname,
            width,
            height,
        )
        png_path = out_dir / f"{vname}.png"
        png_path.write_bytes(_encode_png_rgb(width, height, rgb))
        rendered_views[vname] = {
            "image_path": str(png_path.resolve()),
            "width": width,
            "height": height,
            "coverage_ratio": coverage,
        }

    geometry_healthy = (
        mesh["vertex_count"] > 0
        and mesh["valid_triangle_count"] > 0
        and mesh["nan_vertex_count"] == 0
        and mesh["oob_triangle_count"] == 0
    )
    return {
        "position_buf": str(pos_path.resolve()),
        "index_buf": str(ib_path.resolve()),
        "vertex_count": mesh["vertex_count"],
        "triangle_count": mesh["triangle_count"],
        "valid_triangle_count": mesh["valid_triangle_count"],
        "nan_vertex_count": mesh["nan_vertex_count"],
        "oob_triangle_count": mesh["oob_triangle_count"],
        "degenerate_triangle_count": mesh["degenerate_triangle_count"],
        "aabb_min": mesh["bounds"]["aabb_min"],
        "aabb_max": mesh["bounds"]["aabb_max"],
        "geometry_healthy": geometry_healthy,
        "camera_bounds": {
            "center": list(bounds["center"]),
            "scale": bounds["scale"],
        },
        "rendered_views": rendered_views,
    }

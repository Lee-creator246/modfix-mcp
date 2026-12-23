"""Pure-MIT 3D Mod Scene Assembler, Base-Character Merger, 3-Map DDS Decoder & Game-Native WebGL2 Before/After Viewer."""

from __future__ import annotations

import base64
import json
import math
import re
import struct
import zlib
from io import BytesIO
from pathlib import Path
from typing import Any

from .dds_inspect import inspect_dds_header_fast
from .native_bridge import parse_ini_cst
from .text_codec import read_text_lenient

try:
    from PIL import Image

    _HAS_PILLOW = True
except ImportError:
    Image = None  # type: ignore[assignment]
    _HAS_PILLOW = False

_EFMI_COMP_RE = re.compile(r"component[_\-]?(\d+)", re.IGNORECASE)
_EFMI_TEX_COMPS_RE = re.compile(r"components\-((?:\d+\-)*\d+)", re.IGNORECASE)
_PART_SUFFIX_RE = re.compile(r"(?:ib|aib|bib|cib|dib|eib|position|texcoord|blend|cs)$", re.IGNORECASE)


def _load_json_safe(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def decode_texture_to_data_uri(
    tex_path: Path,
    *,
    max_size: int = 768,
    quality: int = 86,
    prefer_alpha: bool = False,
    is_linear_map: bool = False,
) -> dict[str, Any]:
    """Decode DDS (BC1/BC3/BC4/BC5/BC7/RGBA8) or PNG/JPG into a compact base64 data URI via Pillow."""
    if not tex_path.exists() or not tex_path.is_file():
        return {"ok": False, "missing": True, "path": str(tex_path), "data_uri": None}

    header_info: dict[str, Any] = {}
    if tex_path.suffix.lower() == ".dds":
        header_info = inspect_dds_header_fast(tex_path)
        # Skip BC6H float HDR textures in Pillow (Hard Invariant #7)
        if "BC6H" in str(header_info.get("dxgi_format_name", "")).upper():
            return {
                "ok": False,
                "missing": False,
                "path": str(tex_path),
                "data_uri": None,
                "format": header_info.get("dxgi_format_name"),
                "error": "BC6H skipped in Pillow decoder",
            }

    if not _HAS_PILLOW or Image is None:
        return {
            "ok": False,
            "missing": False,
            "path": str(tex_path),
            "data_uri": None,
            "error": "Pillow not installed",
            "header": header_info,
        }

    try:
        with Image.open(tex_path) as im:
            im.load()
            orig_w, orig_h = im.size
            has_alpha = im.mode in ("RGBA", "LA")
            if max(orig_w, orig_h) > max_size:
                scale = max_size / float(max(orig_w, orig_h))
                new_w = max(1, round(orig_w * scale))
                new_h = max(1, round(orig_h * scale))
                im = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
            buf = BytesIO()
            if (prefer_alpha and has_alpha) or is_linear_map:
                # Keep linear LightMap/NormalMap channels clean without aggressive chroma subsampling
                if is_linear_map:
                    im.convert("RGB").save(buf, format="JPEG", quality=90, subsampling=0)
                    mime = "image/jpeg"
                else:
                    im.convert("RGBA").save(buf, format="PNG", optimize=True)
                    mime = "image/png"
            else:
                if has_alpha:
                    rgba = im.convert("RGBA")
                    low_name = tex_path.name.lower()
                    bg_rgb = (242, 222, 208) if ("head" in low_name or "face" in low_name) else (205, 210, 218)
                    bg = Image.new("RGBA", rgba.size, (*bg_rgb, 255))
                    rgb_im = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    rgb_im = im.convert("RGB")
                rgb_im.save(buf, format="JPEG", quality=quality, optimize=True)
                mime = "image/jpeg"
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return {
                "ok": True,
                "missing": False,
                "path": str(tex_path),
                "width": im.size[0],
                "height": im.size[1],
                "orig_width": orig_w,
                "orig_height": orig_h,
                "format": header_info.get("dxgi_format_name", tex_path.suffix.upper().lstrip(".")),
                "is_srgb": header_info.get("is_srgb", not is_linear_map),
                "byte_len": len(buf.getvalue()),
                "data_uri": f"data:{mime};base64,{b64}",
            }
    except (OSError, ValueError, RuntimeError, NotImplementedError) as exc:
        return {
            "ok": False,
            "missing": False,
            "path": str(tex_path),
            "data_uri": None,
            "error": str(exc),
            "header": header_info,
        }


def _detect_uv_layout(raw: bytes, stride: int, vert_count: int) -> tuple[int, str, bool]:
    """Auto-detect (byte_offset, fmt '<ff'|'<ee', has_vertex_color_at_0) for Texcoord/VB1 buffers."""
    if stride < 4 or vert_count <= 0:
        return 0, "<ee", False

    sample_n = min(vert_count, 256)
    step = max(1, vert_count // sample_n)
    candidates: list[tuple[int, str, int]] = []
    for off in (4, 0, 8, 12):
        if off + 8 <= stride:
            candidates.append((off, "<ff", 8))
        if off + 4 <= stride:
            candidates.append((off, "<ee", 4))

    best_score = -1.0
    best_cfg = (0, "<ee")
    for off, fmt, _size in candidates:
        us: list[float] = []
        vs: list[float] = []
        good = 0
        total = 0
        for idx in range(0, vert_count, step):
            base = idx * stride + off
            if base + (8 if fmt == "<ff" else 4) > len(raw):
                break
            u, v = struct.unpack_from(fmt, raw, base)
            total += 1
            if math.isfinite(u) and math.isfinite(v) and -2.0 <= u <= 3.0 and -2.0 <= v <= 3.0:
                good += 1
                us.append(u)
                vs.append(v)
        if total == 0 or len(us) < max(4, total // 2):
            continue
        frac_good = good / total
        u_span = max(us) - min(us)
        v_span = max(vs) - min(vs)
        mean_abs = (sum(abs(x) for x in us) + sum(abs(y) for y in vs)) / (2.0 * len(us))
        in_unit = sum(1 for u, v in zip(us, vs) if -0.05 <= u <= 1.05 and -0.05 <= v <= 1.05) / len(us)
        if mean_abs < 0.01 or (u_span < 0.005 and v_span < 0.005):
            continue
        score = frac_good * 2.0 + in_unit * 2.5 + min(u_span, 1.0) * 0.5 + min(v_span, 1.0) * 0.5
        if off == 4 and stride >= 8:
            score += 0.15
        if score > best_score:
            best_score = score
            best_cfg = (off, fmt)

    uv_off, uv_fmt = best_cfg
    return uv_off, uv_fmt, uv_off >= 4


def _compute_smooth_normals(
    positions: list[float],
    indices: list[int],
    vert_count: int,
) -> list[float]:
    nx = [0.0] * vert_count
    ny = [0.0] * vert_count
    nz = [0.0] * vert_count
    tri_limit = (len(indices) // 3) * 3
    for i in range(0, tri_limit, 3):
        a, b, c = indices[i], indices[i + 1], indices[i + 2]
        if a >= vert_count or b >= vert_count or c >= vert_count:
            continue
        ax, ay, az = positions[3 * a], positions[3 * a + 1], positions[3 * a + 2]
        bx, by, bz = positions[3 * b], positions[3 * b + 1], positions[3 * b + 2]
        cx, cy, cz = positions[3 * c], positions[3 * c + 1], positions[3 * c + 2]
        e1x, e1y, e1z = bx - ax, by - ay, bz - az
        e2x, e2y, e2z = cx - ax, cy - ay, cz - az
        fx = e1y * e2z - e1z * e2y
        fy = e1z * e2x - e1x * e2z
        fz = e1x * e2y - e1y * e2x
        nx[a] += fx
        ny[a] += fy
        nz[a] += fz
        nx[b] += fx
        ny[b] += fy
        nz[b] += fz
        nx[c] += fx
        ny[c] += fy
        nz[c] += fz

    out = [0.0] * (vert_count * 3)
    for i in range(vert_count):
        x, y, z = nx[i], ny[i], nz[i]
        ln = math.sqrt(x * x + y * y + z * z)
        if ln > 1e-8:
            inv = 1.0 / ln
            out[3 * i] = x * inv
            out[3 * i + 1] = y * inv
            out[3 * i + 2] = z * inv
        else:
            out[3 * i + 1] = 1.0
    return out


def _merge_unique_draw_spans(
    draw_calls: list[tuple[int, int]],
    max_indices: int,
) -> tuple[list[tuple[int, int]], dict[str, Any] | None]:
    """Deduplicate & merge overlapping [start, end) draw spans from multi-branch toggle INIs, tracking worst IB OOB."""
    ib_oob_info: dict[str, Any] | None = None
    raw_spans: list[tuple[int, int]] = []
    seen_calls: set[tuple[int, int]] = set()
    for d_count, d_start in draw_calls:
        if (d_count, d_start) in seen_calls:
            continue
        seen_calls.add((d_count, d_start))
        if d_start < 0 or d_start + d_count > max_indices:
            overflow = max(0, (d_start + d_count) - max_indices) if d_start >= 0 else d_count
            if ib_oob_info is None or overflow > ib_oob_info["overflow_indices"]:
                ib_oob_info = {
                    "requested_count": d_count,
                    "start_index": d_start,
                    "capacity": max_indices,
                    "overflow_indices": overflow,
                    "overflow_triangles": overflow // 3,
                }
        s = max(0, min(d_start, max_indices))
        e = max(s, min(d_start + d_count, max_indices))
        if e > s:
            raw_spans.append((s, e))

    if not raw_spans:
        return [(0, max_indices)], ib_oob_info

    raw_spans.sort()
    merged: list[tuple[int, int]] = [raw_spans[0]]
    for s, e in raw_spans[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged, ib_oob_info


def _extract_part_geometry(
    pos_path: Path,
    pos_stride: int,
    ib_path: Path,
    ib_bytes_per_idx: int,
    *,
    tc_path: Path | None = None,
    tc_stride: int | None = None,
    draw_calls: list[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Extract compact vertex/normal/UV/color/index arrays + geometry defect stats for a mesh part."""
    pos_raw = pos_path.read_bytes()
    ib_raw = ib_path.read_bytes()
    stride = pos_stride if pos_stride >= 12 else 40
    vert_count = len(pos_raw) // stride
    if vert_count <= 0:
        return {"ok": False, "error": f"Empty position buffer {pos_path.name}"}

    max_indices = len(ib_raw) // ib_bytes_per_idx
    if max_indices < 3:
        return {"ok": False, "error": f"Empty index buffer {ib_path.name}"}
    all_indices = list(
        struct.unpack(
            f"<{max_indices}{'H' if ib_bytes_per_idx == 2 else 'I'}",
            ib_raw[: max_indices * ib_bytes_per_idx],
        )
    )

    ib_oob_info: dict[str, Any] | None = None
    active_indices: list[int] = []
    if draw_calls:
        spans, ib_oob_info = _merge_unique_draw_spans(draw_calls, max_indices)
        for s, e in spans:
            active_indices.extend(all_indices[s:e])
    if len(active_indices) < 3:
        active_indices = all_indices

    used_remap: dict[int, int] = {}
    remapped_indices: list[int] = []
    oob_tri_count = 0
    tri_limit = (len(active_indices) // 3) * 3
    for i in range(0, tri_limit, 3):
        a, b, c = active_indices[i], active_indices[i + 1], active_indices[i + 2]
        if a >= vert_count or b >= vert_count or c >= vert_count:
            oob_tri_count += 1
            continue
        if a == b or b == c or a == c:
            continue
        for orig_v in (a, b, c):
            nv = used_remap.get(orig_v)
            if nv is None:
                nv = len(used_remap)
                used_remap[orig_v] = nv
            remapped_indices.append(nv)

    if not remapped_indices:
        return {"ok": False, "error": f"No valid triangles in {ib_path.name} (oob_tris={oob_tri_count})"}

    orig_verts_ordered = [0] * len(used_remap)
    for orig_v, nv in used_remap.items():
        orig_verts_ordered[nv] = orig_v

    n_used = len(orig_verts_ordered)
    positions: list[float] = [0.0] * (n_used * 3)
    normals: list[float] = [0.0] * (n_used * 3)
    nan_count = 0
    has_unit_normals = stride >= 24
    unit_norm_checks = 0
    unit_norm_ok = 0

    min_x = min_y = min_z = math.inf
    max_x = max_y = max_z = -math.inf

    for nv, ov in enumerate(orig_verts_ordered):
        off = ov * stride
        x, y, z = struct.unpack_from("<fff", pos_raw, off)
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            nan_count += 1
            x = y = z = 0.0
        else:
            min_x = min(min_x, x)
            min_y = min(min_y, y)
            min_z = min(min_z, z)
            max_x = max(max_x, x)
            max_y = max(max_y, y)
            max_z = max(max_z, z)
        positions[3 * nv] = x
        positions[3 * nv + 1] = y
        positions[3 * nv + 2] = z

        if has_unit_normals:
            nx, ny, nz = struct.unpack_from("<fff", pos_raw, off + 12)
            if math.isfinite(nx) and math.isfinite(ny) and math.isfinite(nz):
                ln = math.sqrt(nx * nx + ny * ny + nz * nz)
                if unit_norm_checks < 64:
                    unit_norm_checks += 1
                    if 0.65 <= ln <= 1.35:
                        unit_norm_ok += 1
                if ln > 1e-6:
                    normals[3 * nv] = nx / ln
                    normals[3 * nv + 1] = ny / ln
                    normals[3 * nv + 2] = nz / ln
                else:
                    normals[3 * nv + 1] = 1.0
            else:
                normals[3 * nv + 1] = 1.0

    if not has_unit_normals or (unit_norm_checks > 0 and unit_norm_ok < unit_norm_checks * 0.6):
        normals = _compute_smooth_normals(positions, remapped_indices, n_used)

    uvs_u16: list[int] = [0] * (n_used * 2)
    vcols_u8: list[int] = [255] * (n_used * 4)
    has_uv = False
    has_vcol = False

    if tc_path and tc_path.exists():
        tc_raw = tc_path.read_bytes()
        eff_tc_stride = tc_stride or (
            len(tc_raw) // vert_count if vert_count > 0 and len(tc_raw) % vert_count == 0 else 0
        )
        if eff_tc_stride >= 4 and len(tc_raw) >= vert_count * eff_tc_stride:
            uv_off, uv_fmt, has_vcol = _detect_uv_layout(tc_raw, eff_tc_stride, vert_count)
            has_uv = True
            for nv, ov in enumerate(orig_verts_ordered):
                base = ov * eff_tc_stride
                u, v = struct.unpack_from(uv_fmt, tc_raw, base + uv_off)
                if not math.isfinite(u):
                    u = 0.0
                if not math.isfinite(v):
                    v = 0.0
                u_clamped = max(-2.0, min(2.0, u))
                v_clamped = max(-2.0, min(2.0, v))
                uvs_u16[2 * nv] = round((u_clamped + 2.0) / 4.0 * 65535.0)
                uvs_u16[2 * nv + 1] = round((v_clamped + 2.0) / 4.0 * 65535.0)
                if has_vcol:
                    vcols_u8[4 * nv] = tc_raw[base]
                    vcols_u8[4 * nv + 1] = tc_raw[base + 1]
                    vcols_u8[4 * nv + 2] = tc_raw[base + 2]
                    vcols_u8[4 * nv + 3] = tc_raw[base + 3]

    norm_i8 = [max(-127, min(127, round(v * 127.0))) for v in normals]

    pos_b = struct.pack(f"<{len(positions)}f", *positions)
    norm_b = struct.pack(f"<{len(norm_i8)}b", *norm_i8)
    uv_b = struct.pack(f"<{len(uvs_u16)}H", *uvs_u16)
    vcol_b = bytes(vcols_u8)
    use_u16_idx = n_used < 65535
    idx_b = struct.pack(f"<{len(remapped_indices)}{'H' if use_u16_idx else 'I'}", *remapped_indices)

    def _zb64(raw_b: bytes) -> str:
        return base64.b64encode(zlib.compress(raw_b, level=6)).decode("ascii")

    return {
        "ok": True,
        "vertex_count": n_used,
        "source_vertex_count": vert_count,
        "triangle_count": len(remapped_indices) // 3,
        "index_type": "u16" if use_u16_idx else "u32",
        "has_uv": has_uv,
        "has_vcol": has_vcol,
        "nan_vertex_count": nan_count,
        "oob_triangle_count": oob_tri_count,
        "ib_oob": ib_oob_info,
        "aabb_min": [round(min_x, 5), round(min_y, 5), round(min_z, 5)] if math.isfinite(min_x) else [0.0, 0.0, 0.0],
        "aabb_max": [round(max_x, 5), round(max_y, 5), round(max_z, 5)] if math.isfinite(max_x) else [0.0, 0.0, 0.0],
        "buffers": {
            "pos_z": _zb64(pos_b),
            "norm_z": _zb64(norm_b),
            "uv_z": _zb64(uv_b),
            "vcol_z": _zb64(vcol_b),
            "idx_z": _zb64(idx_b),
        },
        "_raw_positions": positions,
        "_raw_indices": remapped_indices,
    }


def _find_best_matching_resource(
    target_stem: str,
    candidates: dict[str, dict[str, Any]],
    *,
    required_min_verts: int = 0,
) -> dict[str, Any] | None:
    """Match an IB resource/section stem to its Position, Texcoord, or Texture resource."""
    t_low = target_stem.lower()
    t_norm = re.sub(r"^resource[_\-]?", "", t_low)
    t_norm = _PART_SUFFIX_RE.sub("", t_norm)
    t_base = re.sub(r"[a-e]$", "", t_norm)

    scored: list[tuple[float, dict[str, Any]]] = []
    for rkey, rmeta in candidates.items():
        r_norm = re.sub(r"^resource[_\-]?", "", rkey.lower())
        r_norm = _PART_SUFFIX_RE.sub("", r_norm)
        pref = 0
        for ch1, ch2 in zip(t_norm, r_norm):
            if ch1 == ch2:
                pref += 1
            else:
                break
        if pref < 3:
            continue
        exact_subpart_bonus = 35.0 if (t_norm and (r_norm == t_norm or r_norm.startswith(t_norm))) else 0.0
        exact_bonus = 20.0 if (r_norm == t_base) else 0.0
        contain_bonus = 10.0 if (r_norm in t_norm or t_norm in r_norm) else 0.0
        fit_bonus = 0.0
        vcount = rmeta.get("_vert_count")
        if required_min_verts > 0 and isinstance(vcount, int):
            if vcount >= required_min_verts:
                fit_bonus = 15.0 - min(5.0, (vcount - required_min_verts) / max(required_min_verts, 1))
            else:
                fit_bonus = -50.0
        score = pref + exact_subpart_bonus + exact_bonus + contain_bonus + fit_bonus
        scored.append((score, rmeta))

    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1] if scored[0][0] > 0 else None


def _efmi_tex_covers_component(filename: str, comp_id: str) -> bool:
    m = _EFMI_TEX_COMPS_RE.search(filename)
    if not m:
        return False
    return comp_id in m.group(1).split("-")


def _part_slot_key(part_name: str, game_id: str) -> str:
    """Normalize a part name to a canonical character-anatomy slot for base-model completion."""
    low = part_name.lower()
    m_comp = _EFMI_COMP_RE.search(low)
    if game_id == "efmi" and m_comp:
        return f"component{m_comp.group(1)}"
    for slot in ("face", "head", "hair", "body", "dress", "legs", "horns", "cape", "mantle", "ear", "tail", "hat", "neck"):
        if slot in low:
            # Preserve subpart A/B/C on head/body for SRMI (HeadA vs HeadB, BodyA vs BodyC)
            m_sub = re.search(rf"{slot}([a-d])$", low)
            return f"{slot}_{m_sub.group(1)}" if m_sub else slot
    return low


def assemble_mod_scene(
    mod_root: str | Path,
    game_id: str,
    rules_root: Path,
    *,
    max_tex_size: int = 768,
    max_parts: int = 14,
    include_raw_geometry: bool = False,
    base_model_root: str | Path | None = None,
) -> dict[str, Any]:
    """Assemble a multi-part textured 3D Mod scene (Diffuse + LightMap + NormalMap) with optional base-model completion."""
    root_p = Path(mod_root).resolve()
    if not root_p.exists():
        raise FileNotFoundError(f"mod_root does not exist: {mod_root}")

    game_rules = _load_json_safe(rules_root / "games" / f"{game_id.lower()}.json")
    color_contract = game_rules.get("texture_color_space_contract", {})
    markers = _load_json_safe(rules_root / "managers" / "known_markers.json").get(
        "ignored_markers",
        [".JASM_", "nhd.json", "_emm_notes.json", "EFMI-MCP", "manager_group.ini"],
    )

    ini_docs: list[tuple[Path, str, dict[str, Any]]] = []
    all_res_files: dict[str, dict[str, Any]] = {}
    legacy_pos_parts: set[str] = set()
    cond_vlr_sections: list[str] = []

    for p in sorted(root_p.rglob("*.ini")):
        rel_parts = p.relative_to(root_p).parts
        rel_posix = p.relative_to(root_p).as_posix()
        if any(part.upper().startswith("DISABLED") for part in rel_parts):
            continue
        if any(m.lower() in rel_posix.lower() for m in markers):
            continue
        if re.search(r"lod[1-9]", p.stem, re.IGNORECASE):
            continue
        try:
            src = read_text_lenient(p)
        except OSError:
            continue
        doc = parse_ini_cst(src)
        ini_docs.append((p, rel_posix, doc))
        for rkey, rmeta in doc.get("symbols", {}).get("resource_files", {}).items():
            all_res_files[rkey] = {**rmeta, "ini_dir": str(p.parent), "ini_rel": rel_posix}

        for sec in doc.get("sections", []):
            if sec.get("is_raw_shader_regex"):
                continue
            s_low = sec["name"].lower()
            s_lines = doc["lines"][sec["start_line"] - 1 : sec["end_line"]]
            if (
                game_id.lower() == "srmi"
                and sec.get("kind") == "texture_override"
                and "position" in s_low
                and "positioncs" not in s_low
                and any(ln["kind"] == "key_value" and ln["key"].lower() in ("hash", "vb0") for ln in s_lines)
            ):
                stem = re.sub(r"^textureoverride", "", s_low)
                stem = re.sub(r"position.*$", "", stem)
                legacy_pos_parts.add(stem)
            if "vertexlimitraise" in s_low and any(
                ln["kind"] == "control_flow" and ln["raw"].strip().lower().startswith("if")
                for ln in s_lines
            ):
                cond_vlr_sections.append(sec["name"])

    pos_resources: dict[str, dict[str, Any]] = {}
    tc_resources: dict[str, dict[str, Any]] = {}
    ib_resources: dict[str, dict[str, Any]] = {}
    tex_resources: dict[str, dict[str, Any]] = {}

    for rkey, rmeta in all_res_files.items():
        fname = str(rmeta.get("filename") or "")
        if not fname:
            continue
        full = Path(rmeta["ini_dir"]) / fname.replace("\\", "/")
        rmeta["_full_path"] = full
        rmeta["_exists"] = full.exists() and full.is_file()
        ext = full.suffix.lower()
        name_low = (rkey + " " + fname).lower()

        if ext in (".dds", ".png", ".jpg", ".jpeg", ".tga"):
            tex_resources[rkey] = rmeta
        elif ext == ".ib" or ("_ib" in rkey.lower() or "index" in name_low):
            ib_resources[rkey] = rmeta
        elif ext == ".buf":
            stride = rmeta.get("stride")
            if "position" in name_low or "_vb0" in rkey.lower():
                eff_s = stride if isinstance(stride, int) and stride >= 12 else (16 if "_vb0" in rkey.lower() else 40)
                rmeta["_eff_stride"] = eff_s
                rmeta["_vert_count"] = (full.stat().st_size // eff_s) if rmeta["_exists"] else 0
                pos_resources[rkey] = rmeta
            elif "texcoord" in name_low or "_vb1" in rkey.lower():
                rmeta["_eff_stride"] = stride if isinstance(stride, int) and stride >= 4 else None
                tc_resources[rkey] = rmeta

    srgb_mismatches: list[dict[str, Any]] = []
    oversized_textures: list[str] = []
    for rmeta in tex_resources.values():
        full = rmeta["_full_path"]
        if not rmeta["_exists"] or full.suffix.lower() != ".dds":
            continue
        ti = inspect_dds_header_fast(full, color_space_contract=color_contract)
        rmeta["_dds_info"] = ti
        if ti.get("oversized_32mb"):
            oversized_textures.append(full.name)
        if ti.get("color_space_violations"):
            v0 = ti["color_space_violations"][0]
            if ti.get("header_kind") == "dx10" and v0.get("srgb_mismatch") == "true":
                srgb_mismatches.append(
                    {
                        "resource": rmeta["section"],
                        "filename": rmeta["filename"],
                        "role": v0["role"],
                        "actual_format": v0["actual_format"],
                        "expected_format": v0["expected_format"],
                    }
                )

    raw_parts: list[dict[str, Any]] = []
    seen_pos_ib_pairs: set[tuple[str, str]] = set()
    tex_cache: dict[tuple[str, bool], dict[str, Any]] = {}

    def _get_decoded_tex(rkey: str | None, *, is_linear: bool = False) -> dict[str, Any] | None:
        if not rkey or rkey.lower() not in tex_resources:
            return None
        rm = tex_resources[rkey.lower()]
        fp = rm["_full_path"]
        key = (str(fp), is_linear)
        if key not in tex_cache:
            if not rm["_exists"]:
                tex_cache[key] = {
                    "ok": False,
                    "missing": True,
                    "filename": rm["filename"],
                    "resource": rm["section"],
                    "data_uri": None,
                }
            else:
                t_max = min(max_tex_size, 512) if is_linear else max_tex_size
                dec = decode_texture_to_data_uri(fp, max_size=t_max, is_linear_map=is_linear)
                dec["filename"] = rm["filename"]
                dec["resource"] = rm["section"]
                tex_cache[key] = dec
        return tex_cache[key]

    for _ini_p, ini_rel, doc in ini_docs:
        lines = doc["lines"]
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex") or sec.get("kind") not in ("texture_override", "command_list"):
                continue
            sec_name = sec["name"]
            if re.search(r"lod[1-9]", sec_name, re.IGNORECASE):
                continue

            cur_ib: str | None = None
            cur_vb0: str | None = None
            cur_vb1: str | None = None
            cur_diff: str | None = None
            cur_light: str | None = None
            cur_norm: str | None = None
            ib_draws: dict[str, list[tuple[int, int]]] = {}
            ib_tex_map: dict[str, tuple[str | None, str | None, str | None]] = {}
            ib_vb_map: dict[str, tuple[str | None, str | None]] = {}

            for ln in lines[sec["start_line"] - 1 : sec["end_line"]]:
                if ln["kind"] != "key_value":
                    continue
                k_low = ln["key"].lower()
                val_nc = ln["value"].split(";", 1)[0].strip()
                v_low = val_nc.lower()
                if v_low.startswith("ref "):
                    v_low = v_low[4:].strip()
                v_low = v_low.split("->", 1)[0].strip()

                if k_low == "ib":
                    cur_ib = v_low if (v_low.startswith("resource") and "\\" not in v_low) else None
                    if cur_ib:
                        ib_draws.setdefault(cur_ib, [])
                        ib_tex_map.setdefault(cur_ib, (cur_diff, cur_light, cur_norm))
                        ib_vb_map.setdefault(cur_ib, (cur_vb0, cur_vb1))
                elif k_low == "vb0" and v_low.startswith("resource") and "\\" not in v_low:
                    cur_vb0 = v_low
                elif k_low == "vb1" and v_low.startswith("resource") and "\\" not in v_low:
                    cur_vb1 = v_low
                elif k_low in ("resource\\zzmi\\diffuse", "ps-t0", "ps-t1", "ps-t2", "ps-t3", "this"):
                    if v_low.startswith("resource") and "\\" not in v_low and v_low in tex_resources:
                        t_name = (v_low + " " + str(tex_resources[v_low].get("filename") or "")).lower()
                        if "normal" in t_name or "bc5" in t_name:
                            cur_norm = v_low
                        elif "light" in t_name:
                            cur_light = v_low
                        elif (
                            "material" not in t_name
                            and (cur_diff is None or "diffuse" in t_name or "srgb" in t_name)
                        ):
                            cur_diff = v_low
                        if cur_ib:
                            ib_tex_map[cur_ib] = (cur_diff, cur_light, cur_norm)
                elif k_low in ("resource\\zzmi\\lightmap",) and v_low in tex_resources:
                    cur_light = v_low
                    if cur_ib:
                        ib_tex_map[cur_ib] = (cur_diff, cur_light, cur_norm)
                elif k_low in ("resource\\zzmi\\normalmap",) and v_low in tex_resources:
                    cur_norm = v_low
                    if cur_ib:
                        ib_tex_map[cur_ib] = (cur_diff, cur_light, cur_norm)
                elif k_low in ("drawindexed", "drawindexedinstanced") and cur_ib:
                    if not val_nc or val_nc.lower() == "auto" or "$" in val_nc:
                        ib_draws.setdefault(cur_ib, [])
                        continue
                    parts_tok = [x.strip() for x in val_nc.split(",")]
                    try:
                        d_count = int(parts_tok[0])
                        d_start = int(parts_tok[1]) if (k_low == "drawindexed" and len(parts_tok) >= 2) else (
                            int(parts_tok[2]) if (k_low == "drawindexedinstanced" and len(parts_tok) >= 3) else 0
                        )
                    except ValueError:
                        continue
                    if d_count > 0:
                        ib_draws.setdefault(cur_ib, []).append((d_count, d_start))
                    ib_tex_map[cur_ib] = (cur_diff, cur_light, cur_norm)
                    ib_vb_map[cur_ib] = (cur_vb0, cur_vb1)

            for ib_key, draws in ib_draws.items():
                if ib_key not in ib_resources:
                    continue
                ib_meta = ib_resources[ib_key]
                if not ib_meta["_exists"]:
                    continue

                ib_fmt = str(ib_meta.get("format") or "").lower()
                ib_bpi = 2 if "r16" in ib_fmt else 4
                ib_fp: Path = ib_meta["_full_path"]
                ib_raw = ib_fp.read_bytes()
                max_i = len(ib_raw) // ib_bpi
                if max_i < 3:
                    continue
                sample_idxs = struct.unpack(
                    f"<{min(max_i, 4096)}{'H' if ib_bpi == 2 else 'I'}",
                    ib_raw[: min(max_i, 4096) * ib_bpi],
                )
                req_verts = (max(sample_idxs) + 1) if sample_idxs else 0

                vb0_key, vb1_key = ib_vb_map.get(ib_key, (None, None))
                pos_meta = pos_resources.get(vb0_key) if vb0_key else None
                if pos_meta is None:
                    pos_meta = _find_best_matching_resource(ib_key, pos_resources, required_min_verts=req_verts)
                if pos_meta is None or not pos_meta["_exists"]:
                    continue

                pair_sig = (str(pos_meta["_full_path"]).lower(), str(ib_fp).lower())
                if pair_sig in seen_pos_ib_pairs:
                    continue
                seen_pos_ib_pairs.add(pair_sig)

                tc_meta = tc_resources.get(vb1_key) if vb1_key else None
                if tc_meta is None:
                    tc_meta = _find_best_matching_resource(pos_meta["section"], tc_resources)

                # Resolve Diffuse, LightMap, NormalMap (explicit binding -> EFMI Components-N-M -> stem fallback)
                diff_key, light_key, norm_key = ib_tex_map.get(ib_key, (None, None, None))
                m_comp = _EFMI_COMP_RE.search(ib_key)
                if m_comp:
                    comp_id = m_comp.group(1)
                    for tk, tm in tex_resources.items():
                        fn_low = str(tm.get("filename") or "").lower()
                        ti = tm.get("_dds_info") or {}
                        if not _efmi_tex_covers_component(fn_low, comp_id):
                            continue
                        fmt_u = str(ti.get("dxgi_format_name", "")).upper()
                        if diff_key is None and (ti.get("is_srgb") or "srgb" in fn_low or "diffuse" in fn_low):
                            diff_key = tk
                        elif norm_key is None and ("bc5" in fmt_u.lower() or "ati2" in fmt_u.lower() or "normal" in fn_low):
                            norm_key = tk
                        elif light_key is None and ("linear" in fn_low or "light" in fn_low) and "bc5" not in fmt_u.lower():
                            light_key = tk
                if diff_key is None:
                    diff_cands = {
                        tk: tm
                        for tk, tm in tex_resources.items()
                        if (
                            "diffuse" in (tk + " " + str(tm.get("filename") or "")).lower()
                            or (tm.get("_dds_info") or {}).get("is_srgb")
                        )
                        and "light" not in (tk + " " + str(tm.get("filename") or "")).lower()
                        and "normal" not in (tk + " " + str(tm.get("filename") or "")).lower()
                    }
                    matched_diff = _find_best_matching_resource(ib_key, diff_cands)
                    if matched_diff:
                        diff_key = matched_diff["section"].lower()
                if light_key is None:
                    lm_cands = {
                        tk: tm
                        for tk, tm in tex_resources.items()
                        if "light" in (tk + " " + str(tm.get("filename") or "")).lower()
                    }
                    matched_lm = _find_best_matching_resource(ib_key, lm_cands)
                    if matched_lm:
                        light_key = matched_lm["section"].lower()
                if norm_key is None:
                    nm_cands = {
                        tk: tm
                        for tk, tm in tex_resources.items()
                        if "normal" in (tk + " " + str(tm.get("filename") or "")).lower()
                    }
                    matched_nm = _find_best_matching_resource(ib_key, nm_cands)
                    if matched_nm:
                        norm_key = matched_nm["section"].lower()

                geom = _extract_part_geometry(
                    pos_meta["_full_path"],
                    int(pos_meta.get("_eff_stride") or 40),
                    ib_fp,
                    ib_bpi,
                    tc_path=tc_meta["_full_path"] if (tc_meta and tc_meta["_exists"]) else None,
                    tc_stride=tc_meta.get("_eff_stride") if tc_meta else None,
                    draw_calls=draws,
                )
                if not geom.get("ok"):
                    continue

                diff_tex = _get_decoded_tex(diff_key, is_linear=False)
                light_tex = _get_decoded_tex(light_key, is_linear=True)
                norm_tex = _get_decoded_tex(norm_key, is_linear=True)

                part_defects: list[dict[str, Any]] = []
                if geom.get("ib_oob"):
                    oob = geom["ib_oob"]
                    part_defects.append(
                        {
                            "code": "IB_OUT_OF_BOUNDS",
                            "severity": "error",
                            "summary": (
                                f"IB 绘制越界：请求 {oob['requested_count']} 索引（起始 {oob['start_index']}），"
                                f"超出 {ib_fp.name} 上限 {oob['capacity']}（溢出 {oob['overflow_indices']} 索引 / {oob['overflow_triangles']} 面）"
                            ),
                        }
                    )
                if geom["oob_triangle_count"] > 0:
                    part_defects.append(
                        {
                            "code": "VERTEX_INDEX_OOB",
                            "severity": "error",
                            "summary": f"{geom['oob_triangle_count']} 个三角面顶点索引超出 Position 缓冲上限",
                        }
                    )
                if geom["nan_vertex_count"] > 0:
                    part_defects.append(
                        {
                            "code": "NAN_VERTICES",
                            "severity": "error",
                            "summary": f"{geom['nan_vertex_count']} 个 NaN/Inf 异常顶点",
                        }
                    )
                if diff_tex and diff_tex.get("missing"):
                    part_defects.append(
                        {
                            "code": "MISSING_TEXTURE",
                            "severity": "error",
                            "summary": f"缺失漫反射贴图：{diff_tex.get('filename')}",
                        }
                    )

                ib_stem_low = re.sub(r"^resource", "", ib_key.lower())
                legacy_pos_flag = any(lp and lp in ib_stem_low for lp in legacy_pos_parts)
                if legacy_pos_flag:
                    part_defects.append(
                        {
                            "code": "SRMI_3_2_LEGACY_POSITION",
                            "severity": "error",
                            "summary": "HSR 3.2+ 遗留 Position 覆盖未注释，局内会打断 CS 蒙皮管线导致静态定格/炸模",
                        }
                    )

                cond_vlr_flag = any(
                    any(tok in vlr.lower() for tok in ("hair", "body", "head", "dress") if tok in ib_stem_low)
                    for vlr in cond_vlr_sections
                )
                if cond_vlr_flag:
                    part_defects.append(
                        {
                            "code": "VERTEX_LIMIT_RAISE_CONDITIONAL",
                            "severity": "error",
                            "summary": "VertexLimitRaise 被包在 if 条件块内，切换开关时可能导致顶点数截断与炸模",
                        }
                    )

                part_srgb_bug = False
                if srgb_mismatches:
                    matched_srgb = [
                        sm
                        for sm in srgb_mismatches
                        if (light_key and sm["resource"].lower() == light_key)
                        or any(
                            tok in sm["filename"].lower()
                            for tok in ("body", "dress", "hair", "snout", "horn")
                            if tok in ib_stem_low
                        )
                    ]
                    if not matched_srgb and len(raw_parts) == 0:
                        matched_srgb = srgb_mismatches[:2]
                    if matched_srgb:
                        part_srgb_bug = True
                        sm0 = matched_srgb[0]
                        part_defects.append(
                            {
                                "code": "DX10_SRGB_MISMATCH",
                                "severity": "warning",
                                "summary": (
                                    f"DX10 色彩空间错配：{sm0['filename']} ({sm0['role']}) 为 {sm0['actual_format']}，"
                                    f"应为线性 {sm0['expected_format']}（会导致局内高光/阴影发灰过曝）"
                                ),
                            }
                        )

                part_label = re.sub(r"^Resource_?", "", ib_meta["section"], flags=re.IGNORECASE)
                part_label = re.sub(r"_?IB$", "", part_label, flags=re.IGNORECASE)

                part_obj: dict[str, Any] = {
                    "id": f"part_{len(raw_parts):02d}",
                    "name": part_label,
                    "slot": _part_slot_key(part_label, game_id.lower()),
                    "is_base_model": False,
                    "section": sec_name,
                    "ini_rel": ini_rel,
                    "pos_file": pos_meta["filename"],
                    "ib_file": ib_meta["filename"],
                    "tc_file": tc_meta["filename"] if tc_meta else None,
                    "vertex_count": geom["vertex_count"],
                    "triangle_count": geom["triangle_count"],
                    "index_type": geom["index_type"],
                    "has_uv": geom["has_uv"],
                    "has_vcol": geom["has_vcol"],
                    "aabb_min": geom["aabb_min"],
                    "aabb_max": geom["aabb_max"],
                    "texture": {
                        "filename": diff_tex.get("filename") if diff_tex else None,
                        "missing": bool(diff_tex and diff_tex.get("missing")),
                        "data_uri": diff_tex.get("data_uri") if (diff_tex and diff_tex.get("ok")) else None,
                        "format": diff_tex.get("format") if diff_tex else None,
                        "lightmap_uri": light_tex.get("data_uri") if (light_tex and light_tex.get("ok")) else None,
                        "normalmap_uri": norm_tex.get("data_uri") if (norm_tex and norm_tex.get("ok")) else None,
                    },
                    "srgb_lightmap_bug": part_srgb_bug,
                    "legacy_position_bug": legacy_pos_flag,
                    "has_defect": len(part_defects) > 0,
                    "defects": part_defects,
                    "ib_oob": geom["ib_oob"],
                    "buffers": geom["buffers"],
                }
                if include_raw_geometry:
                    part_obj["_raw_positions"] = geom["_raw_positions"]
                    part_obj["_raw_indices"] = geom["_raw_indices"]
                raw_parts.append(part_obj)
                if len(raw_parts) >= max_parts:
                    break
            if len(raw_parts) >= max_parts:
                break

    # Deduplicate overlapping toggle variants & secondary outfit INIs for default_visible
    primary_body_ini: str | None = None
    for pt in raw_parts:
        if "body" in pt["name"].lower() and primary_body_ini is None:
            primary_body_ini = pt["ini_rel"]

    by_section: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for pt in raw_parts:
        by_section.setdefault((pt["ini_rel"], pt["section"]), []).append(pt)

    for grp in by_section.values():
        if len(grp) == 1:
            pt = grp[0]
            is_alt_outfit = (
                primary_body_ini is not None
                and pt["ini_rel"] != primary_body_ini
                and any(tok in pt["ini_rel"].lower() for tok in ("casual", "school", "student", "alt", "swim", "nsfw"))
                and "hair" not in pt["ini_rel"].lower()
            )
            pt["default_visible"] = not is_alt_outfit
        else:
            pick = next((p for p in grp if p["has_defect"]), grp[0])
            for p in grp:
                p["default_visible"] = p is pick

    # Optional Base-Model Completion: fill unmodified character anatomy (Head/Face/Eyes/Hair/Skin/Components)
    base_parts_added = 0
    if base_model_root:
        base_sc = assemble_mod_scene(
            base_model_root,
            game_id=game_id,
            rules_root=rules_root,
            max_tex_size=min(max_tex_size, 512),
            max_parts=16,
            include_raw_geometry=False,
            base_model_root=None,
        )
        mod_slots = {pt["slot"] for pt in raw_parts if pt.get("default_visible", True)}
        mod_has_body = any(s.startswith(("body", "dress")) for s in mod_slots)
        mod_has_hair = any(s.startswith("hair") for s in mod_slots)
        mod_has_face = any(s.startswith(("face", "head")) for s in mod_slots)

        # Patch missing Face/Head diffuse texture on Mod's Head parts if Base has HeadADiffuse/FaceADiffuse
        base_face_tex = next(
            (
                bp["texture"]
                for bp in base_sc["parts"]
                if bp["slot"].startswith(("head", "face"))
                and bp["texture"].get("data_uri")
                and "headb" not in str(bp["texture"].get("filename") or "").lower()
            ),
            None,
        )
        if base_face_tex:
            for pt in raw_parts:
                if pt["slot"].startswith(("head", "face")) and (
                    not pt["texture"].get("data_uri")
                    or "headb" in str(pt["texture"].get("filename") or "").lower()
                ):
                    pt["texture"]["data_uri"] = base_face_tex["data_uri"]
                    pt["texture"]["filename"] = f"{base_face_tex.get('filename')} [原模面贴图]"
                    pt["texture"]["missing"] = False

        for bp in base_sc["parts"]:
            bslot = bp["slot"]
            if bslot in mod_slots:
                continue
            # Never stack a second Body/Dress over the Mod's own Body/Dress!
            if game_id.lower() != "efmi":
                if mod_has_body and bslot.startswith(("body", "dress", "legs", "mantle", "cape")):
                    continue
                if mod_has_hair and bslot.startswith("hair"):
                    continue
                if mod_has_face and bslot.startswith(("face", "head")):
                    continue
                # For non-EFMI games, only pull missing anatomy: Face/Head/Hair (never random alt accessories)
                if not bslot.startswith(("face", "head", "hair")):
                    continue
            # Clean clone marked as base model (no defects from donor!)
            clone = dict(bp)
            clone["id"] = f"base_{base_parts_added:02d}"
            clone["name"] = f"{bp['name']} [原模]"
            clone["is_base_model"] = True
            clone["has_defect"] = False
            clone["srgb_lightmap_bug"] = False
            clone["legacy_position_bug"] = False
            clone["ib_oob"] = None
            clone["defects"] = []
            clone["default_visible"] = True
            raw_parts.append(clone)
            base_parts_added += 1

    # Compute unified scene AABB & detect Z-up vs Y-up
    frame_parts = [p for p in raw_parts if p.get("default_visible", True)] or raw_parts
    g_min = [math.inf, math.inf, math.inf]
    g_max = [-math.inf, -math.inf, -math.inf]
    for pt in frame_parts:
        for axis in range(3):
            g_min[axis] = min(g_min[axis], pt["aabb_min"][axis])
            g_max[axis] = max(g_max[axis], pt["aabb_max"][axis])
    if not raw_parts or not math.isfinite(g_min[0]):
        g_min = [-0.5, 0.0, -0.5]
        g_max = [0.5, 1.5, 0.5]

    extents = [g_max[i] - g_min[i] for i in range(3)]
    z_up = extents[2] > extents[1] * 1.35 and extents[2] > extents[0] * 0.9

    all_defects: list[dict[str, Any]] = []
    for pt in raw_parts:
        if pt.get("is_base_model"):
            continue
        for d in pt["defects"]:
            all_defects.append({**d, "part_id": pt["id"], "part_name": pt["name"]})

    if oversized_textures:
        all_defects.append(
            {
                "code": "OVERSIZED_DDS_32MB",
                "severity": "warning",
                "part_id": raw_parts[0]["id"] if raw_parts else None,
                "part_name": "贴图显存",
                "summary": f"{len(oversized_textures)} 张贴图超过 32 MiB（如 {oversized_textures[0]}），可降采样/压缩优化显存",
            }
        )

    return {
        "mod_root": str(root_p),
        "mod_name": root_p.name,
        "game_id": game_id.lower(),
        "part_count": len(raw_parts),
        "base_part_count": base_parts_added,
        "total_vertices": sum(p["vertex_count"] for p in raw_parts if p.get("default_visible", True)),
        "total_triangles": sum(p["triangle_count"] for p in raw_parts if p.get("default_visible", True)),
        "defect_count": len(all_defects),
        "error_count": sum(1 for d in all_defects if d["severity"] == "error"),
        "srgb_mismatch_count": len(srgb_mismatches),
        "z_up": z_up,
        "aabb_min": [round(x, 5) for x in g_min],
        "aabb_max": [round(x, 5) for x in g_max],
        "defects": all_defects,
        "parts": raw_parts,
    }


def generate_interactive_viewer_html(
    cases: list[dict[str, Any]],
    output_html_path: str | Path,
    *,
    title: str = "ModFix 3D 游戏级渲染检视与修复对比工具",
) -> dict[str, Any]:
    """Emit a 100% self-contained zero-CDN WebGL2 game-native cel/PBR 3D Before/After HTML viewer."""
    out_p = Path(output_html_path).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)

    blob_pool: dict[str, str] = {}
    blob_rev: dict[str, str] = {}

    def _intern(val: str | None) -> str | None:
        if not val:
            return val
        if val in blob_rev:
            return blob_rev[val]
        bid = f"b{len(blob_pool)}"
        blob_pool[bid] = val
        blob_rev[val] = bid
        return bid

    clean_cases: list[dict[str, Any]] = []
    for c in cases:
        cc = dict(c)
        for side in ("before", "after"):
            if cc.get(side):
                sc = dict(cc[side])
                clean_parts = []
                for pt in sc.get("parts", []):
                    cp = {k: v for k, v in pt.items() if not k.startswith("_")}
                    bufs = dict(cp.get("buffers") or {})
                    for bk in ("pos_z", "norm_z", "uv_z", "vcol_z", "idx_z"):
                        if bk in bufs:
                            bufs[bk] = _intern(bufs[bk])
                    cp["buffers"] = bufs
                    tex = dict(cp.get("texture") or {})
                    for tk in ("data_uri", "lightmap_uri", "normalmap_uri"):
                        if tex.get(tk):
                            tex[tk] = _intern(tex[tk])
                    cp["texture"] = tex
                    clean_parts.append(cp)
                sc["parts"] = clean_parts
                cc[side] = sc
        clean_cases.append(cc)

    payload_json = json.dumps({"blobs": blob_pool, "cases": clean_cases}, ensure_ascii=False, separators=(",", ":"))
    html = _VIEWER_HTML_TEMPLATE.replace("__TITLE__", title).replace("__CASES_JSON__", payload_json)
    out_p.write_text(html, encoding="utf-8")
    return {
        "output_html": str(out_p),
        "byte_size": out_p.stat().st_size,
        "case_count": len(clean_cases),
        "cases": [
            {
                "id": c.get("id"),
                "title": c.get("title"),
                "game_id": c.get("game_id"),
                "before_defects": c["before"]["defect_count"] if c.get("before") else 0,
                "after_defects": c["after"]["defect_count"] if c.get("after") else 0,
                "parts": c["before"]["part_count"] if c.get("before") else 0,
                "base_parts": c["before"].get("base_part_count", 0) if c.get("before") else 0,
            }
            for c in clean_cases
        ],
    }


_VIEWER_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>__TITLE__</title>
<style>
  :root {
    --bg: #0f1219;
    --panel: #151a24;
    --card: #1c2331;
    --border: #2a3447;
    --text: #e6edf7;
    --muted: #8b9bb4;
    --accent: #4ea1ff;
    --ok: #2ecc71;
    --warn: #f5a623;
    --err: #ff4d6d;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body { width: 100%; height: 100%; overflow: hidden; background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif; font-size: 13px; }
  .app { display: grid; grid-template-rows: 48px 1fr 44px; grid-template-columns: 312px 1fr; height: 100vh; width: 100vw; }
  header { grid-column: 1 / -1; background: var(--panel); border-bottom: 1px solid var(--border); display: flex; align-items: center; gap: 6px; padding: 0 10px; overflow-x: auto; }
  .brand { font-weight: 700; font-size: 13.5px; white-space: nowrap; color: #fff; display: flex; align-items: center; gap: 6px; margin-right: 2px; }
  .brand .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 8px var(--accent); }
  select, button { background: var(--card); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 4px 8px; font-size: 12px; cursor: pointer; white-space: nowrap; }
  select { width: 235px; max-width: 235px; text-overflow: ellipsis; }
  select:hover, button:hover { border-color: var(--accent); }
  button.active { background: #1e3a5f; border-color: var(--accent); color: #fff; font-weight: 600; }
  .seg { display: inline-flex; gap: 2px; background: #10141c; padding: 2px; border-radius: 7px; border: 1px solid var(--border); }
  .seg button { border: none; background: transparent; color: var(--text); padding: 4px 7px; border-radius: 5px; }
  .seg button.active { background: var(--accent) !important; color: #09111f !important; font-weight: 700; }
  ::-webkit-scrollbar { width: 6px; height: 6px; }
  ::-webkit-scrollbar-track { background: #111620; }
  ::-webkit-scrollbar-thumb { background: #2c384d; border-radius: 3px; }
  aside { background: var(--panel); border-right: 1px solid var(--border); display: flex; flex-direction: column; overflow: hidden; }
  .aside-scroll { flex: 1; overflow-y: auto; padding: 11px; display: flex; flex-direction: column; gap: 11px; }
  .box { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 10px; }
  .box h3 { font-size: 12px; letter-spacing: .03em; color: var(--muted); margin-bottom: 8px; display: flex; justify-content: space-between; align-items: center; }
  .stat-row { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
  .stat { background: #141923; border: 1px solid #232c3d; border-radius: 6px; padding: 6px 8px; }
  .stat .k { font-size: 11px; color: var(--muted); }
  .stat .v { font-size: 15px; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }
  .badge { display: inline-block; padding: 2px 6px; border-radius: 4px; font-size: 10.5px; font-weight: 600; }
  .b-err { background: rgba(255,77,109,.18); color: #ff7b93; border: 1px solid rgba(255,77,109,.4); }
  .b-warn { background: rgba(245,166,35,.16); color: #ffc259; border: 1px solid rgba(245,166,35,.35); }
  .b-ok { background: rgba(46,204,113,.16); color: #58e394; border: 1px solid rgba(46,204,113,.35); }
  .b-game { background: rgba(78,161,255,.16); color: #7dbbff; border: 1px solid rgba(78,161,255,.35); }
  .b-base { background: rgba(148,163,184,.16); color: #cbd5e1; border: 1px solid rgba(148,163,184,.32); }
  .issue-item { padding: 7px 8px; border-radius: 6px; background: #141923; border: 1px solid #263044; margin-bottom: 6px; cursor: pointer; }
  .issue-item:hover { border-color: var(--err); }
  .issue-item.fixed { border-color: rgba(46,204,113,.38); }
  .issue-item .head { display: flex; justify-content: space-between; align-items: center; gap: 6px; margin-bottom: 3px; }
  .issue-item .msg { font-size: 11.5px; color: #c7d3e6; line-height: 1.45; }
  .part-row { display: flex; align-items: center; gap: 6px; padding: 5px 6px; border-radius: 5px; background: #141923; margin-bottom: 5px; font-size: 12px; }
  .part-row input { accent-color: var(--accent); cursor: pointer; }
  .part-row .pname { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; cursor: pointer; }
  .part-row .pmeta { font-size: 11px; color: var(--muted); font-variant-numeric: tabular-nums; }
  main { position: relative; background: #141923; overflow: hidden; }
  canvas#gl { width: 100%; height: 100%; display: block; cursor: grab; }
  canvas#gl:active { cursor: grabbing; }
  .vp-label { position: absolute; top: 12px; padding: 5px 11px; border-radius: 6px; font-size: 12px; font-weight: 700; pointer-events: none; backdrop-filter: blur(6px); border: 1px solid rgba(255,255,255,.15); }
  .vp-left { left: 14px; background: rgba(255,77,109,.28); color: #ffe0e6; }
  .vp-right { right: 14px; background: rgba(46,204,113,.24); color: #d6fce7; }
  .vp-sub { position: absolute; top: 44px; padding: 3px 9px; border-radius: 5px; font-size: 11px; pointer-events: none; background: rgba(15,20,30,.75); color: #c6d4e9; border: 1px solid rgba(255,255,255,.1); }
  .vp-sub-l { left: 14px; }
  .vp-sub-r { right: 14px; }
  .divider { position: absolute; top: 0; bottom: 0; width: 3px; background: var(--accent); box-shadow: 0 0 12px rgba(78,161,255,.8); cursor: ew-resize; z-index: 10; display: none; }
  .divider::after { content: "◀ ▶"; position: absolute; top: 50%; left: 50%; transform: translate(-50%,-50%); background: var(--accent); color: #08101e; font-size: 10px; font-weight: 800; padding: 5px 6px; border-radius: 999px; white-space: nowrap; box-shadow: 0 2px 10px rgba(0,0,0,.5); }
  .cam-bar { position: absolute; bottom: 12px; left: 50%; transform: translateX(-50%); display: flex; align-items: center; gap: 5px; background: rgba(18,23,32,.88); padding: 5px 10px; border-radius: 8px; border: 1px solid var(--border); backdrop-filter: blur(8px); z-index: 8; }
  .cam-bar button { padding: 3px 8px; font-size: 11.5px; }
  .cam-bar label { display: flex; align-items: center; gap: 5px; font-size: 11px; color: var(--muted); margin-left: 6px; padding-left: 8px; border-left: 1px solid var(--border); }
  .cam-bar input[type=range] { width: 72px; accent-color: var(--accent); }
  footer { grid-column: 1 / -1; background: var(--panel); border-top: 1px solid var(--border); display: flex; align-items: center; justify-content: space-between; padding: 0 14px; gap: 10px; font-size: 12px; color: var(--muted); }
  .hint { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .toast { position: fixed; bottom: 56px; right: 18px; background: #1e3a5f; border: 1px solid var(--accent); color: #fff; padding: 8px 14px; border-radius: 8px; font-size: 12px; opacity: 0; transform: translateY(8px); transition: opacity .2s, transform .2s; pointer-events: none; z-index: 30; }
  .toast.show { opacity: 1; transform: translateY(0); }
  .loading-overlay { position: absolute; inset: 0; background: rgba(12,15,22,.84); display: flex; align-items: center; justify-content: center; font-size: 14px; color: #c7d6ee; z-index: 20; }
</style>
</head>
<body>
<div class="app">
  <header>
    <div class="brand"><span class="dot"></span>ModFix 3D 原生检视</div>
    <select id="caseSelect" title="选择问题 Mod"></select>
    <div class="seg" id="compareSeg" title="对比视图模式">
      <button data-cmp="split" class="active">卷帘对比</button>
      <button data-cmp="side">并排对比</button>
      <button data-cmp="before">仅修复前</button>
      <button data-cmp="after">仅修复后</button>
    </div>
    <div class="seg" id="shadeSeg" title="渲染着色模式">
      <button data-shade="0" class="active">游戏原生</button>
      <button data-shade="1">缺陷透视</button>
      <button data-shade="2">雕塑法线</button>
      <button data-shade="3">顶点色</button>
    </div>
    <button id="baseBtn" class="active" title="叠加游戏同角色原模（头/脸/发/肢体），还原完整角色预览">原模补全</button>
    <button id="simBtn" class="active" title="在修复前画面中模拟实机 DX11 越界撕裂/色彩错配/蒙皮故障，直观对比修复效果">故障实机模拟</button>
    <button id="outlineBtn" class="active" title="开启二次元角色描边">描边</button>
    <button id="wireBtn">线框</button>
  </header>

  <aside>
    <div class="aside-scroll">
      <div class="box">
        <h3>当前 Mod 概览 <span id="gameBadge" class="badge b-game">-</span></h3>
        <div id="caseDesc" style="font-size:12px;color:#cdd8ea;line-height:1.45;margin-bottom:8px;"></div>
        <div class="stat-row">
          <div class="stat"><div class="k">修复前问题</div><div class="v" id="statBefore" style="color:var(--err)">0</div></div>
          <div class="stat"><div class="k">修复后问题</div><div class="v" id="statAfter" style="color:var(--ok)">0</div></div>
          <div class="stat"><div class="k">完整角色顶点</div><div class="v" id="statVerts">0</div></div>
          <div class="stat"><div class="k">完整三角面</div><div class="v" id="statTris">0</div></div>
        </div>
      </div>

      <div class="box">
        <h3>检出问题与修复前后差异 <span id="repairTag" class="badge b-ok">已对比</span></h3>
        <div id="issuesList"></div>
      </div>

      <div class="box">
        <h3>完整角色部件（Mod + 原模） <span id="partsCount" style="color:var(--muted);font-weight:400;">0</span></h3>
        <div id="partsList"></div>
      </div>
    </div>
  </aside>

  <main id="stage">
    <canvas id="gl"></canvas>
    <div id="lblLeft" class="vp-label vp-left">修复前（原问题 Mod）</div>
    <div id="lblRight" class="vp-label vp-right">修复后（隔离实验区）</div>
    <div id="subLeft" class="vp-sub vp-sub-l"></div>
    <div id="subRight" class="vp-sub vp-sub-r"></div>
    <div id="divider" class="divider"></div>
    <div id="loading" class="loading-overlay">正在加载完整角色模型（含原模补全 + 漫反射/光照/法线贴图）...</div>
    <div class="cam-bar">
      <button data-cam="front">正面</button>
      <button data-cam="back">背面</button>
      <button data-cam="left">左侧</button>
      <button data-cam="right">右侧</button>
      <button data-cam="face">面部特写</button>
      <button data-cam="defect">聚焦缺陷</button>
      <button data-cam="reset">重置</button>
      <label title="旋转场景主光源方向检查明暗与法线细节">灯光 <input id="lightSlider" type="range" min="-180" max="180" value="35" /></label>
    </div>
  </main>

  <footer>
    <div class="hint">左键旋转 · 右键平移 · 滚轮放大看细节 · 拖动中间蓝线实时擦除对比修复前后（已自动补全原模头脸肢体，原游戏目录零改动）</div>
    <button id="copyFbBtn">复制反馈给 AI</button>
  </footer>
</div>
<div id="toast" class="toast"></div>

<script>
const PAYLOAD = __CASES_JSON__;
const BLOBS = PAYLOAD.blobs || {};
const CASES = PAYLOAD.cases || [];
function getBlob(id){ return id ? (BLOBS[id] || id) : null; }

function m4Identity(){ return new Float32Array([1,0,0,0, 0,1,0,0, 0,0,1,0, 0,0,0,1]); }
function m4Persp(fovy, aspect, near, far){
  const f = 1.0 / Math.tan(fovy / 2), nf = 1 / (near - far);
  const o = new Float32Array(16);
  o[0] = f / aspect; o[5] = f; o[10] = (far + near) * nf; o[11] = -1; o[14] = 2 * far * near * nf;
  return o;
}
function m4LookAt(eye, ctr, up){
  let zx = eye[0]-ctr[0], zy = eye[1]-ctr[1], zz = eye[2]-ctr[2];
  let rl = 1 / Math.hypot(zx, zy, zz); zx *= rl; zy *= rl; zz *= rl;
  let xx = up[1]*zz - up[2]*zy, xy = up[2]*zx - up[0]*zz, xz = up[0]*zy - up[1]*zx;
  rl = Math.hypot(xx, xy, xz);
  if (rl > 1e-6){ xx/=rl; xy/=rl; xz/=rl; } else { xx=1; xy=0; xz=0; }
  const yx = zy*xz - zz*xy, yy = zz*xx - zx*xz, yz = zx*xy - zy*xx;
  const o = new Float32Array(16);
  o[0]=xx; o[1]=yx; o[2]=zx; o[3]=0;
  o[4]=xy; o[5]=yy; o[6]=zy; o[7]=0;
  o[8]=xz; o[9]=yz; o[10]=zz; o[11]=0;
  o[12]=-(xx*eye[0]+xy*eye[1]+xz*eye[2]);
  o[13]=-(yx*eye[0]+yy*eye[1]+yz*eye[2]);
  o[14]=-(zx*eye[0]+zy*eye[1]+zz*eye[2]);
  o[15]=1;
  return o;
}
function m4Mul(a, b){
  const o = new Float32Array(16);
  for(let c=0;c<4;c++) for(let r=0;r<4;r++)
    o[c*4+r] = a[r]*b[c*4] + a[4+r]*b[c*4+1] + a[8+r]*b[c*4+2] + a[12+r]*b[c*4+3];
  return o;
}

async function inflateB64(b64){
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for(let i=0;i<bin.length;i++) bytes[i] = bin.charCodeAt(i);
  const ds = new DecompressionStream('deflate');
  const w = ds.writable.getWriter();
  w.write(bytes);
  w.close();
  const ab = await new Response(ds.readable).arrayBuffer();
  return new Uint8Array(ab);
}

const canvas = document.getElementById('gl');
const gl = canvas.getContext('webgl2', { antialias: true, alpha: false, preserveDrawingBuffer: true });
if (!gl) { document.getElementById('loading').textContent = '当前浏览器不支持 WebGL2，请使用 Edge / Chrome 打开。'; }

// === Main Character Anime Cel/PBR Shader + Inverted-Hull Outline + Real DX11 Defect Sim ===
const VS = `#version 300 es
precision highp float;
precision highp int;
layout(location=0) in vec3 aPos;
layout(location=1) in vec3 aNorm;
layout(location=2) in vec2 aUv;
layout(location=3) in vec4 aCol;
uniform mat4 uMVP;
uniform mat4 uModel;
uniform float uOutlineExpand;
uniform int uSimDefect;
uniform int uIbOobVertStart;
uniform int uLegacyPosBug;
uniform float uTime;
out vec3 vNorm;
out vec2 vUv;
out vec4 vCol;
out vec3 vWorldPos;
out float vGlitchFlag;
void main(){
  vec3 pos = aPos;
  vGlitchFlag = 0.0;
  // Authentic DX11 IB Out-Of-Bounds visualization on Before side when uSimDefect==1
  if (uSimDefect == 1 && uIbOobVertStart > 0 && gl_VertexID >= uIbOobVertStart){
    vGlitchFlag = 1.0;
    // Simulate DX11 zero-index / garbage-tail vertex pull on trailing overflow band
    if ((gl_VertexID % 7) == 0){
      pos = mix(pos, vec3(0.0, pos.y * 0.55, 0.0), 0.72);
    } else {
      pos += aNorm * 0.012;
    }
  }
  // Authentic HSR 3.2+ legacy Position override conflict visualization (fighting CS skinning)
  if (uSimDefect == 1 && uLegacyPosBug == 1){
    vGlitchFlag = 0.65;
    // Subtle rigid seam/freeze ripple on overridden mesh parts to show CS skinning desync
    float wave = sin(pos.y * 18.0 + uTime * 3.0) * 0.004;
    pos.x += wave;
  }
  if (uOutlineExpand > 0.0){
    pos += normalize(aNorm) * uOutlineExpand;
  }
  vec4 wp = uModel * vec4(pos, 1.0);
  vWorldPos = wp.xyz;
  vNorm = normalize(mat3(uModel) * aNorm);
  vUv = aUv * 4.0 - 2.0;
  vCol = aCol;
  gl_Position = uMVP * vec4(pos, 1.0);
}`;

const FS = `#version 300 es
precision highp float;
precision highp int;
in vec3 vNorm;
in vec2 vUv;
in vec4 vCol;
in vec3 vWorldPos;
in float vGlitchFlag;
uniform sampler2D uTexDiff;
uniform sampler2D uTexLight;
uniform sampler2D uTexNorm;
uniform int uHasDiff;
uniform int uHasLight;
uniform int uHasNorm;
uniform int uMissingTex;
uniform int uShadeMode;
uniform int uHasDefect;
uniform int uSrgbBug;
uniform int uSimDefect;
uniform int uIsWire;
uniform int uIsOutline;
uniform int uIsBaseModel;
uniform float uTime;
uniform float uHighlight;
uniform vec3 uCamPos;
uniform vec3 uLightDir;
out vec4 fragColor;

vec3 checkerMissing(vec2 uv){
  vec2 c = floor(uv * 22.0);
  float m = mod(c.x + c.y, 2.0);
  return mix(vec3(0.06, 0.04, 0.09), vec3(0.95, 0.14, 0.72), m);
}

vec3 acesFilm(vec3 x){
  return clamp((x * (2.51 * x + 0.03)) / (x * (2.43 * x + 0.59) + 0.14), 0.0, 1.0);
}

// Screen-space cotangent normal perturbation (no explicit tangent attr required)
vec3 perturbNormal(vec3 N, vec3 p, vec2 uv, vec3 mapN){
  vec3 dp1 = dFdx(p);
  vec3 dp2 = dFdy(p);
  vec2 duv1 = dFdx(uv);
  vec2 duv2 = dFdy(uv);
  vec3 dp2perp = cross(dp2, N);
  vec3 dp1perp = cross(N, dp1);
  vec3 T = dp2perp * duv1.x + dp1perp * duv2.x;
  vec3 B = dp2perp * duv1.y + dp1perp * duv2.y;
  float invmax = inversesqrt(max(dot(T, T), dot(B, B)) + 1e-8);
  mat3 TBN = mat3(T * invmax, B * invmax, N);
  return normalize(TBN * mapN);
}

void main(){
  if (uIsWire == 1){
    vec3 wc = uHasDefect == 1 ? vec3(1.0, 0.35, 0.45) : (uIsBaseModel == 1 ? vec3(0.55, 0.65, 0.78) : vec3(0.30, 0.75, 1.0));
    fragColor = vec4(wc, 0.42);
    return;
  }

  vec3 baseSrgb = vec3(0.82, 0.80, 0.82);
  if (uMissingTex == 1){
    baseSrgb = checkerMissing(vUv);
  } else if (uHasDiff == 1){
    baseSrgb = texture(uTexDiff, vUv).rgb;
  }

  // Colored anime inverted-hull outline pass
  if (uIsOutline == 1){
    vec3 ink = pow(baseSrgb, vec3(2.2)) * 0.18 + vec3(0.025, 0.02, 0.035);
    if (uSimDefect == 1 && vGlitchFlag > 0.5){
      ink = vec3(0.95, 0.15, 0.25);
    }
    fragColor = vec4(pow(acesFilm(ink), vec3(1.0 / 2.2)), 1.0);
    return;
  }

  vec3 N = normalize(vNorm);
  bool back = !gl_FrontFacing;
  vec3 Nf = back ? -N : N;

  if (uHasNorm == 1 && uShadeMode == 0){
    vec3 nm = texture(uTexNorm, vUv).xyz * 2.0 - 1.0;
    nm.xy *= 0.65; // Subtle crisp fabric/armor micro-normal detail
    nm.z = sqrt(max(0.05, 1.0 - dot(nm.xy, nm.xy)));
    Nf = perturbNormal(Nf, vWorldPos, vUv, nm);
  }

  vec3 V = normalize(uCamPos - vWorldPos);
  vec3 L1 = normalize(uLightDir);
  vec3 L2 = normalize(vec3(-L1.x, 0.35, -L1.z));
  float ndl = dot(Nf, L1);
  float halfL = ndl * 0.5 + 0.5;

  // Linear Albedo (proper gamma decode prevents blown-out white!)
  vec3 albedo = pow(max(baseSrgb, vec3(0.001)), vec3(2.2));

  // Sample real LightMap (R=SpecMask, G=BakedAO/ShadowThreshold, B=Metal/Gloss)
  float ao = 1.0;
  float specMask = 0.16;
  float metalMask = 0.0;
  if (uHasLight == 1){
    vec3 lm = texture(uTexLight, vUv).rgb;
    if (uSrgbBug == 1 && uSimDefect == 1){
      // Authentic DX11 hardware sRGB-tagged LightMap bug: pow(x, 2.2) crushes AO & warps specular
      lm = pow(max(lm, vec3(0.001)), vec3(2.2));
    }
    ao = mix(0.42, 1.0, smoothstep(0.08, 0.55, lm.g));
    specMask = lm.r;
    metalMask = smoothstep(0.62, 0.92, lm.b);
  }

  vec3 col;
  if (uShadeMode == 0){
    // === Anime Game-Native Cel + PBR Hybrid Shading (HSR / ZZZ / Endfield Style) ===
    float shadowVal = halfL * ao;
    float lit = smoothstep(0.41, 0.53, shadowVal);
    // Warm skin heuristic for subtle warm rose shadow tint vs cool cloth violet shadow tint
    float skinHint = smoothstep(0.05, 0.25, baseSrgb.r - baseSrgb.b) * smoothstep(0.45, 0.80, baseSrgb.r);
    vec3 shadowTint = mix(vec3(0.50, 0.52, 0.64), vec3(0.66, 0.50, 0.52), skinHint);
    vec3 litTint = vec3(0.98, 0.97, 0.95);
    vec3 sssEdge = smoothstep(0.36, 0.46, shadowVal) * (1.0 - lit) * mix(vec3(0.06, 0.04, 0.09), vec3(0.16, 0.06, 0.05), skinHint);

    // Subtle sky-ground studio IBL bounce
    vec3 hemi = mix(vec3(0.05, 0.06, 0.09), vec3(0.11, 0.13, 0.17), Nf.y * 0.5 + 0.5);
    vec3 diffuseTerm = albedo * (mix(shadowTint, litTint, lit) + sssEdge + hemi * 0.45);

    // Controlled Blinn-Phong + Metallic anime specular (never clips white cloth!)
    vec3 H = normalize(L1 + V);
    float ndh = max(dot(Nf, H), 0.0);
    float shininess = mix(24.0, 72.0, metalMask);
    float specAmt = pow(ndh, shininess) * mix(0.08, 0.55, specMask) * (0.4 + 0.6 * lit);
    vec3 specCol = mix(vec3(0.95, 0.96, 1.0), albedo * 1.4, metalMask) * specAmt;

    // Directional anime rim light (focused on lit silhouette edge)
    float fresnel = pow(1.0 - max(dot(Nf, V), 0.0), 3.5);
    vec3 rimCol = vec3(0.75, 0.86, 1.0) * fresnel * (0.12 + 0.22 * lit) * (0.5 + 0.5 * ao);

    // Subtle back-fill light so shadow side still reads fine fabric detail
    float backFill = max(dot(Nf, L2), 0.0) * 0.10;
    col = diffuseTerm + albedo * backFill * shadowTint + specCol + rimCol;

    // Extra visual cue when DX10 sRGB bug affects a mod without LightMap bound on this subpart
    if (uSrgbBug == 1 && uSimDefect == 1){
      if (uHasLight == 0){
        // Unmapped LightMap sRGB mismatch: noticeable washed-out high-gamma specular glaze
        col = col * 1.38 + vec3(0.06, 0.04, 0.01) * fresnel;
      } else {
        // Real LightMap sRGB hardware decode error also blows metallic/specular sheen
        col += vec3(0.28, 0.24, 0.18) * pow(ndh, 12.0) * (0.35 + specMask);
      }
    }

    // Real-time highlight on simulated DX11 broken vertices / legacy Position skinning conflict
    if (uSimDefect == 1 && vGlitchFlag > 0.8){
      float pulse = 0.5 + 0.5 * sin(uTime * 5.0);
      col = mix(col, vec3(1.15, 0.14, 0.24), 0.52 + 0.22 * pulse);
    } else if (uSimDefect == 1 && vGlitchFlag > 0.4){
      float stripe = smoothstep(0.65, 0.95, sin(vWorldPos.y * 42.0 - uTime * 3.5));
      col = mix(col, vec3(1.0, 0.38, 0.12), stripe * 0.35 + fresnel * 0.55);
    }
    if (back) col *= 0.72;

    // ACES Filmic Tone Mapping + sRGB Gamma Encode (Zero blown-out hard white!)
    col = pow(acesFilm(col * 0.96), vec3(1.0 / 2.2));
  } else if (uShadeMode == 1){
    // === Defect X-Ray Mode ===
    float pulse = 0.5 + 0.5 * sin(uTime * 4.5);
    if (uHasDefect == 1){
      vec3 warnCol = uMissingTex == 1 ? checkerMissing(vUv) : mix(vec3(0.95, 0.18, 0.30), vec3(1.0, 0.62, 0.18), pulse);
      col = warnCol * (0.50 + 0.50 * halfL) + vec3(0.45, 0.12, 0.18) * pow(1.0 - max(dot(Nf, V), 0.0), 2.5);
    } else if (uIsBaseModel == 1){
      col = vec3(0.20, 0.24, 0.31) * (0.55 + 0.45 * halfL);
    } else {
      col = vec3(0.24, 0.38, 0.42) * (0.55 + 0.45 * halfL) + vec3(0.18, 0.55, 0.45) * pow(1.0 - max(dot(Nf, V), 0.0), 3.0);
    }
  } else if (uShadeMode == 2){
    // === Studio Normal / Backface Winding Check ===
    if (back){
      col = vec3(0.92, 0.25, 0.62) * (0.45 + 0.55 * halfL);
    } else {
      vec3 nCol = Nf * 0.5 + 0.5;
      col = mix(nCol, vec3(0.76, 0.79, 0.85) * (0.35 + 0.65 * halfL), 0.45);
    }
  } else {
    // === Vertex Color / Outline Channel ===
    col = mix(vCol.rgb, vec3(vCol.a), 0.18) * (0.72 + 0.28 * halfL);
  }

  if (uHighlight > 0.01){
    col = mix(col, vec3(1.0, 0.85, 0.25), uHighlight * 0.42);
  }
  fragColor = vec4(col, 1.0);
}`;

// === Subtle Studio Floor Disc Shader ===
const FLOOR_VS = `#version 300 es
precision highp float;
layout(location=0) in vec2 aQuad;
uniform mat4 uVP;
uniform float uFloorY;
out vec2 vPos;
void main(){
  vPos = aQuad * 1.45;
  gl_Position = uVP * vec4(vPos.x, uFloorY, vPos.y, 1.0);
}`;
const FLOOR_FS = `#version 300 es
precision highp float;
in vec2 vPos;
out vec4 fragColor;
void main(){
  float r = length(vPos);
  if (r > 1.35) discard;
  float grid = smoothstep(0.018, 0.0, abs(fract(vPos.x * 4.0 + 0.5) - 0.5)) + smoothstep(0.018, 0.0, abs(fract(vPos.y * 4.0 + 0.5) - 0.5));
  float ring = smoothstep(0.022, 0.0, abs(r - 0.72)) + smoothstep(0.022, 0.0, abs(r - 1.22));
  float ao = exp(-r * r * 3.8);
  float fade = smoothstep(1.35, 0.45, r);
  vec3 col = mix(vec3(0.11, 0.14, 0.20), vec3(0.04, 0.05, 0.08), ao * 0.85);
  col += vec3(0.16, 0.26, 0.42) * min(1.0, grid * 0.16 + ring * 0.35) * fade;
  fragColor = vec4(col, fade * 0.85);
}`;

function compileShader(type, src){
  const s = gl.createShader(type);
  gl.shaderSource(s, src);
  gl.compileShader(s);
  if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s));
  return s;
}
function linkProg(vs, fs){
  const p = gl.createProgram();
  gl.attachShader(p, compileShader(gl.VERTEX_SHADER, vs));
  gl.attachShader(p, compileShader(gl.FRAGMENT_SHADER, fs));
  gl.linkProgram(p);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(p));
  return p;
}

const prog = linkProg(VS, FS);
const U = {};
['uMVP','uModel','uOutlineExpand','uSimDefect','uIbOobVertStart','uLegacyPosBug','uTime',
 'uTexDiff','uTexLight','uTexNorm','uHasDiff','uHasLight','uHasNorm','uMissingTex',
 'uShadeMode','uHasDefect','uSrgbBug','uIsWire','uIsOutline','uIsBaseModel','uHighlight','uCamPos','uLightDir'
].forEach(n => U[n] = gl.getUniformLocation(prog, n));

const floorProg = linkProg(FLOOR_VS, FLOOR_FS);
const UF = { uVP: gl.getUniformLocation(floorProg, 'uVP'), uFloorY: gl.getUniformLocation(floorProg, 'uFloorY') };
const floorVao = gl.createVertexArray();
gl.bindVertexArray(floorVao);
const floorBuf = gl.createBuffer();
gl.bindBuffer(gl.ARRAY_BUFFER, floorBuf);
gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1, 1,-1, -1,1, 1,1]), gl.STATIC_DRAW);
gl.enableVertexAttribArray(0);
gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
gl.bindVertexArray(null);

// === State ===
let curCaseIdx = 0;
let compareMode = 'split';
let shadeMode = 0;
let showBaseModel = true;
let simDefects = true;
let showOutline = true;
let showWire = false;
let lightAngleDeg = 35;
let splitRatio = 0.5;
let highlightedPart = null;
let highlightUntil = 0;

const cam = { yaw: 0.18, pitch: 0.08, dist: 2.30, target: [0, 0.02, 0] };
const sceneCache = new Map();

function createFallbackTex(rgba){
  const t = gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D, t);
  gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array(rgba));
  return t;
}
const fallbackDiff = createFallbackTex([210,206,214,255]);
const fallbackLight = createFallbackTex([45,220,30,255]);
const fallbackNorm = createFallbackTex([128,128,255,255]);

const texPromiseCache = new Map();
function loadTextureFromId(blobId){
  if (!blobId) return Promise.resolve(null);
  if (texPromiseCache.has(blobId)) return texPromiseCache.get(blobId);
  const pr = new Promise((resolve) => {
    const img = new Image();
    img.onload = () => {
      const t = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, t);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, img);
      gl.generateMipmap(gl.TEXTURE_2D);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.REPEAT);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.REPEAT);
      resolve(t);
    };
    img.onerror = () => resolve(null);
    img.src = getBlob(blobId);
  });
  texPromiseCache.set(blobId, pr);
  return pr;
}

async function buildGpuScene(sc){
  if (!sc) return null;
  const gMin = sc.aabb_min, gMax = sc.aabb_max;
  const cx = (gMin[0]+gMax[0])*0.5, cy = (gMin[1]+gMax[1])*0.5, cz = (gMin[2]+gMax[2])*0.5;
  const ext = Math.max(gMax[0]-gMin[0], gMax[1]-gMin[1], gMax[2]-gMin[2], 1e-4);
  const invS = 1.66 / ext;

  const model = m4Identity();
  let floorY = -0.83;
  if (sc.z_up){
    model[0]=invS; model[5]=0; model[6]=-invS; model[9]=invS; model[10]=0;
    model[12] = -cx*invS; model[13] = -cz*invS; model[14] = cy*invS;
    floorY = (gMin[2] - cz) * invS;
  } else {
    model[0]=invS; model[5]=invS; model[10]=invS;
    model[12] = -cx*invS; model[13] = -cy*invS; model[14] = -cz*invS;
    floorY = (gMin[1] - cy) * invS;
  }

  const parts = [];
  for (const pt of sc.parts){
    const [posU8, normU8, uvU8, vcolU8, idxU8, texDiff, texLight, texNorm] = await Promise.all([
      inflateB64(getBlob(pt.buffers.pos_z)),
      inflateB64(getBlob(pt.buffers.norm_z)),
      inflateB64(getBlob(pt.buffers.uv_z)),
      inflateB64(getBlob(pt.buffers.vcol_z)),
      inflateB64(getBlob(pt.buffers.idx_z)),
      loadTextureFromId(pt.texture && pt.texture.data_uri),
      loadTextureFromId(pt.texture && pt.texture.lightmap_uri),
      loadTextureFromId(pt.texture && pt.texture.normalmap_uri),
    ]);
    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);

    const bPos = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, bPos);
    gl.bufferData(gl.ARRAY_BUFFER, posU8, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 0, 0);

    const bNorm = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, bNorm);
    gl.bufferData(gl.ARRAY_BUFFER, normU8, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(1);
    gl.vertexAttribPointer(1, 3, gl.BYTE, true, 0, 0);

    const bUv = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, bUv);
    gl.bufferData(gl.ARRAY_BUFFER, uvU8, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(2);
    gl.vertexAttribPointer(2, 2, gl.UNSIGNED_SHORT, true, 0, 0);

    const bCol = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, bCol);
    gl.bufferData(gl.ARRAY_BUFFER, vcolU8, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(3);
    gl.vertexAttribPointer(3, 4, gl.UNSIGNED_BYTE, true, 0, 0);

    const bIdx = gl.createBuffer();
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, bIdx);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, idxU8, gl.STATIC_DRAW);
    gl.bindVertexArray(null);

    const idxArr = pt.index_type === 'u16'
      ? new Uint16Array(idxU8.buffer, idxU8.byteOffset, idxU8.byteLength / 2)
      : new Uint32Array(idxU8.buffer, idxU8.byteOffset, idxU8.byteLength / 4);
    const triCount = Math.floor(idxArr.length / 3);
    const step = triCount > 24000 ? Math.ceil(triCount / 24000) : 1;
    const wireCount = Math.ceil(triCount / step) * 6;
    const wireIdx = pt.index_type === 'u16' ? new Uint16Array(wireCount) : new Uint32Array(wireCount);
    let wi = 0;
    for (let t = 0; t < triCount; t += step){
      const a = idxArr[t*3], b = idxArr[t*3+1], c = idxArr[t*3+2];
      wireIdx[wi++]=a; wireIdx[wi++]=b; wireIdx[wi++]=b; wireIdx[wi++]=c; wireIdx[wi++]=c; wireIdx[wi++]=a;
    }
    const bWire = gl.createBuffer();
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, bWire);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, wireIdx.subarray(0, wi), gl.STATIC_DRAW);

    const pcx = (pt.aabb_min[0]+pt.aabb_max[0])*0.5;
    const pcy = (pt.aabb_min[1]+pt.aabb_max[1])*0.5;
    const pcz = (pt.aabb_min[2]+pt.aabb_max[2])*0.5;
    const centerNorm = [
      model[0]*pcx + model[4]*pcy + model[8]*pcz + model[12],
      model[1]*pcx + model[5]*pcy + model[9]*pcz + model[13],
      model[2]*pcx + model[6]*pcy + model[10]*pcz + model[14],
    ];
    const pExt = Math.max(pt.aabb_max[0]-pt.aabb_min[0], pt.aabb_max[1]-pt.aabb_min[1], pt.aabb_max[2]-pt.aabb_min[2], 0.1) * invS;

    // Starting vertex index for IB overflow tail highlight
    let ibOobVertStart = 0;
    if (pt.ib_oob && pt.ib_oob.overflow_indices > 0){
      const frac = Math.max(0.06, Math.min(0.28, pt.ib_oob.overflow_indices / Math.max(pt.ib_oob.capacity, 1) * 4.0));
      ibOobVertStart = Math.max(1, Math.floor(pt.vertex_count * (1.0 - frac)));
    }

    parts.push({
      meta: pt, vao, bIdx, bWire,
      idxCount: idxArr.length, wireCount: wi,
      idxGlType: pt.index_type === 'u16' ? gl.UNSIGNED_SHORT : gl.UNSIGNED_INT,
      texDiff, texLight, texNorm, centerNorm, radiusNorm: Math.max(0.28, pExt * 0.9),
      ibOobVertStart,
    });
  }
  return { raw: sc, model, floorY, invS, parts };
}

async function ensureCaseLoaded(idx){
  if (sceneCache.has(idx)) return sceneCache.get(idx);
  const elLoad = document.getElementById('loading');
  elLoad.style.display = 'flex';
  const c = CASES[idx];
  const [before, after] = await Promise.all([buildGpuScene(c.before), buildGpuScene(c.after)]);
  const vis = {};
  (before ? before.parts : []).forEach(p => vis[p.meta.name] = p.meta.default_visible !== false);
  (after ? after.parts : []).forEach(p => { if (!(p.meta.name in vis)) vis[p.meta.name] = p.meta.default_visible !== false; });
  const entry = { caseObj: c, before, after, visibility: vis };
  sceneCache.set(idx, entry);
  elLoad.style.display = 'none';
  return entry;
}

function renderViewport(gpuScene, visMap, vpX, vpY, vpW, vpH, scX, scW, nowSec){
  if (!gpuScene || scW <= 0 || vpW <= 1 || vpH <= 1) return;
  gl.viewport(vpX, vpY, vpW, vpH);
  gl.scissor(scX, vpY, scW, vpH);
  gl.clearColor(0.09, 0.11, 0.16, 1.0);
  gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);

  const eye = [
    cam.target[0] + cam.dist * Math.cos(cam.pitch) * Math.sin(cam.yaw),
    cam.target[1] + cam.dist * Math.sin(cam.pitch),
    cam.target[2] + cam.dist * Math.cos(cam.pitch) * Math.cos(cam.yaw),
  ];
  const proj = m4Persp(Math.PI / 4.4, vpW / vpH, 0.02, 50.0);
  const view = m4LookAt(eye, cam.target, [0, 1, 0]);
  const vp = m4Mul(proj, view);
  const mvp = m4Mul(vp, gpuScene.model);

  const lRad = lightAngleDeg * Math.PI / 180.0;
  const lightDir = [Math.sin(lRad) * 0.85, 0.62, Math.cos(lRad) * 0.85];

  // 1. Soft studio stage floor disc
  gl.enable(gl.DEPTH_TEST);
  gl.depthMask(false);
  gl.enable(gl.BLEND);
  gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
  gl.disable(gl.CULL_FACE);
  gl.useProgram(floorProg);
  gl.uniformMatrix4fv(UF.uVP, false, vp);
  gl.uniform1f(UF.uFloorY, gpuScene.floorY);
  gl.bindVertexArray(floorVao);
  gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
  gl.depthMask(true);
  gl.disable(gl.BLEND);

  // 2. Main character passes
  gl.useProgram(prog);
  gl.uniformMatrix4fv(U.uMVP, false, mvp);
  gl.uniformMatrix4fv(U.uModel, false, gpuScene.model);
  gl.uniform1i(U.uShadeMode, shadeMode);
  gl.uniform1i(U.uSimDefect, simDefects ? 1 : 0);
  gl.uniform1f(U.uTime, nowSec);
  gl.uniform3f(U.uCamPos, eye[0], eye[1], eye[2]);
  gl.uniform3f(U.uLightDir, lightDir[0], lightDir[1], lightDir[2]);

  for (const p of gpuScene.parts){
    if (visMap[p.meta.name] === false) continue;
    if (p.meta.is_base_model && !showBaseModel) continue;

    gl.bindVertexArray(p.vao);
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, p.bIdx);

    gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, p.texDiff || fallbackDiff); gl.uniform1i(U.uTexDiff, 0);
    gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, p.texLight || fallbackLight); gl.uniform1i(U.uTexLight, 1);
    gl.activeTexture(gl.TEXTURE2); gl.bindTexture(gl.TEXTURE_2D, p.texNorm || fallbackNorm); gl.uniform1i(U.uTexNorm, 2);

    gl.uniform1i(U.uHasDiff, p.texDiff ? 1 : 0);
    gl.uniform1i(U.uHasLight, p.texLight ? 1 : 0);
    gl.uniform1i(U.uHasNorm, p.texNorm ? 1 : 0);
    gl.uniform1i(U.uMissingTex, p.meta.texture && p.meta.texture.missing ? 1 : 0);
    gl.uniform1i(U.uHasDefect, p.meta.has_defect ? 1 : 0);
    gl.uniform1i(U.uSrgbBug, p.meta.srgb_lightmap_bug ? 1 : 0);
    gl.uniform1i(U.uIbOobVertStart, p.ibOobVertStart);
    gl.uniform1i(U.uLegacyPosBug, p.meta.legacy_position_bug ? 1 : 0);
    gl.uniform1i(U.uIsBaseModel, p.meta.is_base_model ? 1 : 0);

    const hl = (highlightedPart === p.meta.name && nowSec < highlightUntil) ? (highlightUntil - nowSec) / 2.2 : 0.0;
    gl.uniform1f(U.uHighlight, Math.min(1.0, Math.max(0.0, hl)));

    // 2a. Optional inverted-hull anime outline pass (Game-Native mode only)
    if (showOutline && shadeMode === 0){
      gl.enable(gl.CULL_FACE);
      gl.cullFace(gl.FRONT);
      gl.uniform1i(U.uIsOutline, 1);
      gl.uniform1i(U.uIsWire, 0);
      gl.uniform1f(U.uOutlineExpand, (0.0022 * cam.dist) / gpuScene.invS);
      gl.drawElements(gl.TRIANGLES, p.idxCount, p.idxGlType, 0);
      gl.disable(gl.CULL_FACE);
    }

    // 2b. Shaded surface pass
    gl.uniform1i(U.uIsOutline, 0);
    gl.uniform1i(U.uIsWire, 0);
    gl.uniform1f(U.uOutlineExpand, 0.0);
    gl.drawElements(gl.TRIANGLES, p.idxCount, p.idxGlType, 0);

    if (showWire){
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      gl.uniform1i(U.uIsWire, 1);
      gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, p.bWire);
      gl.drawElements(gl.LINES, p.wireCount, p.idxGlType, 0);
      gl.disable(gl.BLEND);
    }
  }
  gl.bindVertexArray(null);
}

function updateOverlayLabels(){
  const lblL = document.getElementById('lblLeft');
  const lblR = document.getElementById('lblRight');
  const subL = document.getElementById('subLeft');
  const subR = document.getElementById('subRight');
  const div = document.getElementById('divider');
  const w = document.getElementById('stage').clientWidth;
  const c = CASES[curCaseIdx];
  const bDef = c && c.before ? c.before.defect_count : 0;
  const aDef = c && c.after ? c.after.defect_count : 0;
  subL.textContent = simDefects ? `实机故障模拟中 · 异常 ${bDef} 项` : `纯静态模型 · 异常 ${bDef} 项`;
  subR.textContent = `${c ? c.repair_action : ''} · 剩余异常 ${aDef} 项`;

  if (compareMode === 'split'){
    lblL.style.display = subL.style.display = 'block'; lblL.textContent = '修复前（原问题 Mod）';
    lblR.style.display = subR.style.display = 'block'; lblR.textContent = '修复后（隔离实验区）';
    div.style.display = 'block';
    div.style.left = Math.round(splitRatio * w) + 'px';
  } else if (compareMode === 'side'){
    lblL.style.display = subL.style.display = 'block'; lblL.textContent = '修复前（同步左屏）';
    lblR.style.display = subR.style.display = 'block'; lblR.textContent = '修复后（同步右屏）';
    div.style.display = 'block';
    div.style.left = Math.round(0.5 * w) + 'px';
  } else if (compareMode === 'before'){
    lblL.style.display = subL.style.display = 'block'; lblL.textContent = '修复前（原问题 Mod）';
    lblR.style.display = subR.style.display = 'none';
    div.style.display = 'none';
  } else {
    lblL.style.display = subL.style.display = 'none';
    lblR.style.display = subR.style.display = 'block'; lblR.textContent = '修复后（隔离实验区）';
    div.style.display = 'none';
  }
}

function renderLoop(ts){
  const nowSec = ts * 0.001;
  const entry = sceneCache.get(curCaseIdx);
  if (entry && gl){
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.max(2, Math.floor(canvas.clientWidth * dpr));
    const h = Math.max(2, Math.floor(canvas.clientHeight * dpr));
    if (canvas.width !== w || canvas.height !== h){ canvas.width = w; canvas.height = h; }

    gl.enable(gl.SCISSOR_TEST);
    if (compareMode === 'before'){
      renderViewport(entry.before, entry.visibility, 0, 0, w, h, 0, w, nowSec);
    } else if (compareMode === 'after'){
      renderViewport(entry.after || entry.before, entry.visibility, 0, 0, w, h, 0, w, nowSec);
    } else if (compareMode === 'side'){
      const half = Math.floor(w / 2);
      renderViewport(entry.before, entry.visibility, 0, 0, half, h, 0, half, nowSec);
      renderViewport(entry.after || entry.before, entry.visibility, half, 0, w - half, h, half, w - half, nowSec);
    } else {
      const sx = Math.max(1, Math.min(w - 1, Math.floor(w * splitRatio)));
      renderViewport(entry.before, entry.visibility, 0, 0, w, h, 0, sx, nowSec);
      renderViewport(entry.after || entry.before, entry.visibility, 0, 0, w, h, sx, w - sx, nowSec);
    }
    gl.disable(gl.SCISSOR_TEST);
  }
  requestAnimationFrame(renderLoop);
}

function focusPartByName(partName){
  const entry = sceneCache.get(curCaseIdx);
  if (!entry || !entry.before) return;
  const p = entry.before.parts.find(x => x.meta.name === partName) || entry.before.parts[0];
  if (!p) return;
  cam.target = [...p.centerNorm];
  cam.dist = Math.max(0.55, Math.min(2.1, p.radiusNorm * 1.85));
  highlightedPart = p.meta.name;
  highlightUntil = performance.now() * 0.001 + 2.2;
}

function showToast(msg){
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.add('show');
  setTimeout(() => t.classList.remove('show'), 2200);
}

async function selectCase(idx){
  curCaseIdx = idx;
  const entry = await ensureCaseLoaded(idx);
  const c = entry.caseObj;
  const scB = c.before, scA = c.after;

  document.getElementById('gameBadge').textContent = (c.game_id || '').toUpperCase();
  document.getElementById('caseDesc').textContent = c.summary || '';
  document.getElementById('statBefore').textContent = scB ? scB.defect_count : 0;
  document.getElementById('statAfter').textContent = scA ? scA.defect_count : '-';
  document.getElementById('statVerts').textContent = (scB ? scB.total_vertices : 0).toLocaleString();
  document.getElementById('statTris').textContent = (scB ? scB.total_triangles : 0).toLocaleString();
  document.getElementById('repairTag').textContent = c.repair_action || '已对比';

  const iEl = document.getElementById('issuesList');
  iEl.innerHTML = '';
  const afterCodes = new Set((scA ? scA.defects : []).map(d => d.part_name + '|' + d.code));
  const defs = scB ? scB.defects : [];
  if (!defs.length){
    iEl.innerHTML = '<div style="color:var(--ok);font-size:12px;">当前无静态模型/贴图错误</div>';
  } else {
    defs.forEach(d => {
      const isFixed = scA && !afterCodes.has(d.part_name + '|' + d.code);
      const div = document.createElement('div');
      div.className = 'issue-item' + (isFixed ? ' fixed' : '');
      div.innerHTML = `
        <div class="head">
          <span class="badge ${d.severity==='error'?'b-err':'b-warn'}">${d.code}</span>
          <span class="badge ${isFixed?'b-ok':'b-warn'}">${isFixed?'修复后已消除':'待人工决策'}</span>
        </div>
        <div class="msg"><b>${d.part_name || '整包'}</b>：${d.summary}</div>`;
      div.onclick = () => { if (d.part_name) focusPartByName(d.part_name); };
      iEl.appendChild(div);
    });
  }

  const pEl = document.getElementById('partsList');
  pEl.innerHTML = '';
  const parts = entry.before ? entry.before.parts : [];
  const baseCnt = parts.filter(p => p.meta.is_base_model).length;
  document.getElementById('partsCount').textContent = `${parts.length - baseCnt} Mod + ${baseCnt} 原模`;
  parts.forEach(p => {
    const row = document.createElement('div');
    row.className = 'part-row';
    const cb = document.createElement('input');
    cb.type = 'checkbox'; cb.checked = entry.visibility[p.meta.name] !== false;
    cb.onchange = () => { entry.visibility[p.meta.name] = cb.checked; };
    const nm = document.createElement('span');
    nm.className = 'pname'; nm.textContent = p.meta.name; nm.title = p.meta.pos_file + ' + ' + p.meta.ib_file;
    nm.onclick = () => focusPartByName(p.meta.name);
    const meta = document.createElement('span');
    meta.className = 'pmeta'; meta.textContent = (p.meta.triangle_count/1000).toFixed(1) + 'k';
    row.append(cb, nm, meta);
    if (p.meta.is_base_model){
      const b = document.createElement('span'); b.className = 'badge b-base'; b.textContent = '原模';
      row.appendChild(b);
    } else if (p.meta.has_defect){
      const b = document.createElement('span'); b.className = 'badge b-err'; b.textContent = '异常';
      row.appendChild(b);
    }
    pEl.appendChild(row);
  });

  cam.yaw = 0.18; cam.pitch = 0.08; cam.dist = 2.30; cam.target = [0, 0.02, 0];
  updateOverlayLabels();
}

let dragMode = null, lastX = 0, lastY = 0;
canvas.addEventListener('contextmenu', e => e.preventDefault());
canvas.addEventListener('pointerdown', e => {
  dragMode = e.button === 2 || e.shiftKey ? 'pan' : 'orbit';
  lastX = e.clientX; lastY = e.clientY;
  canvas.setPointerCapture(e.pointerId);
});
canvas.addEventListener('pointermove', e => {
  if (!dragMode) return;
  const dx = e.clientX - lastX, dy = e.clientY - lastY;
  lastX = e.clientX; lastY = e.clientY;
  if (dragMode === 'orbit'){
    cam.yaw -= dx * 0.008;
    cam.pitch = Math.max(-1.45, Math.min(1.45, cam.pitch + dy * 0.008));
  } else {
    const panScale = cam.dist * 0.0014;
    const rx = Math.cos(cam.yaw), rz = -Math.sin(cam.yaw);
    cam.target[0] -= dx * rx * panScale;
    cam.target[2] -= dx * rz * panScale;
    cam.target[1] += dy * panScale;
  }
});
canvas.addEventListener('pointerup', () => dragMode = null);
canvas.addEventListener('wheel', e => {
  e.preventDefault();
  cam.dist = Math.max(0.26, Math.min(6.5, cam.dist * Math.exp(e.deltaY * 0.001)));
}, { passive: false });

const dividerEl = document.getElementById('divider');
let dragSplit = false;
dividerEl.addEventListener('pointerdown', e => {
  if (compareMode !== 'split') return;
  dragSplit = true; dividerEl.setPointerCapture(e.pointerId); e.stopPropagation();
});
dividerEl.addEventListener('pointermove', e => {
  if (!dragSplit) return;
  const r = document.getElementById('stage').getBoundingClientRect();
  splitRatio = Math.max(0.05, Math.min(0.95, (e.clientX - r.left) / r.width));
  updateOverlayLabels();
});
dividerEl.addEventListener('pointerup', () => dragSplit = false);
window.addEventListener('resize', updateOverlayLabels);

const sel = document.getElementById('caseSelect');
CASES.forEach((c, i) => {
  const opt = document.createElement('option');
  opt.value = String(i);
  opt.textContent = `[${(c.game_id||'').toUpperCase()}] ${c.title}`;
  sel.appendChild(opt);
});
sel.onchange = () => selectCase(Number(sel.value));

document.getElementById('compareSeg').addEventListener('click', e => {
  const b = e.target.closest('button'); if (!b) return;
  compareMode = b.dataset.cmp;
  document.querySelectorAll('#compareSeg button').forEach(x => x.classList.toggle('active', x === b));
  updateOverlayLabels();
});
document.getElementById('shadeSeg').addEventListener('click', e => {
  const b = e.target.closest('button'); if (!b) return;
  shadeMode = Number(b.dataset.shade);
  document.querySelectorAll('#shadeSeg button').forEach(x => x.classList.toggle('active', x === b));
});
document.getElementById('baseBtn').onclick = function(){ showBaseModel = !showBaseModel; this.classList.toggle('active', showBaseModel); };
document.getElementById('simBtn').onclick = function(){ simDefects = !simDefects; this.classList.toggle('active', simDefects); updateOverlayLabels(); };
document.getElementById('outlineBtn').onclick = function(){ showOutline = !showOutline; this.classList.toggle('active', showOutline); };
document.getElementById('wireBtn').onclick = function(){ showWire = !showWire; this.classList.toggle('active', showWire); };
document.getElementById('lightSlider').oninput = function(){ lightAngleDeg = Number(this.value); };

document.querySelector('.cam-bar').addEventListener('click', e => {
  const b = e.target.closest('button'); if (!b) return;
  const k = b.dataset.cam;
  if (k === 'front'){ cam.yaw = 0; cam.pitch = 0.06; }
  else if (k === 'back'){ cam.yaw = Math.PI; cam.pitch = 0.06; }
  else if (k === 'left'){ cam.yaw = -Math.PI/2; cam.pitch = 0.06; }
  else if (k === 'right'){ cam.yaw = Math.PI/2; cam.pitch = 0.06; }
  else if (k === 'face'){ cam.yaw = 0.08; cam.pitch = 0.04; cam.dist = 0.68; cam.target = [0, 0.56, 0]; }
  else if (k === 'defect'){
    const entry = sceneCache.get(curCaseIdx);
    const bad = entry && entry.before && entry.before.parts.find(p => p.meta.has_defect);
    if (bad) focusPartByName(bad.meta.name);
    else showToast('当前模型无标记缺陷部件');
  } else if (k === 'reset'){ cam.yaw = 0.18; cam.pitch = 0.08; cam.dist = 2.30; cam.target = [0, 0.02, 0]; }
});

document.getElementById('copyFbBtn').onclick = async () => {
  const c = CASES[curCaseIdx];
  const shadeNames = ['游戏原生','缺陷透视','雕塑法线','顶点色'];
  const txt = `[ModFix 视图反馈] Mod: [${(c.game_id||'').toUpperCase()}] ${c.title} | 对比: ${compareMode} | 渲染: ${shadeNames[shadeMode]} | 原模补全: ${showBaseModel?'开':'关'} | 异常: ${c.before?.defect_count ?? 0} -> ${c.after?.defect_count ?? 0} | 我的反馈与修改方向：`;
  try { await navigator.clipboard.writeText(txt); showToast('已复制反馈模板到剪贴板，直接粘贴发给我即可'); }
  catch { prompt('请复制以下反馈模板：', txt); }
};

if (CASES.length > 0) selectCase(0);
requestAnimationFrame(renderLoop);
</script>
</body>
</html>
"""

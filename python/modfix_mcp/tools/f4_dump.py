"""Family 4: Dynamic FrameAnalysis dump parsing, geometry matching, shader layout diff, and external probe bridge (P1)."""

from __future__ import annotations

import json
import math
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..binary_inspect import inspect_index_buffer, inspect_position_buffer
from ..contracts import ToolFamily
from ..hash_migration import (
    build_resource_snapshot,
    collect_referenced_hashes,
    promote_migration_candidates,
    propose_hash_migrations,
)
from ..registry import ToolSpec
from ..shader_inspect import inspect_shader_bytes

if TYPE_CHECKING:
    from ..server import ModfixContext

_DUMP_TOKEN_RE = re.compile(r"(?:^|-)([a-z0-9\-]+)=([0-9a-fA-F]{6,16})")
_DRAW_ID_RE = re.compile(r"^(\d{6})-")
_FA_DRAW_LINE_RE = re.compile(
    r"^(\d{6})\s+DrawIndexed(?:Instanced)?\(([^)]*)\)", re.IGNORECASE
)
_FA_HASH_RE = re.compile(r"hash=([0-9a-fA-F]{6,16})", re.IGNORECASE)
_FA_SLOT_RE = re.compile(r"StartSlot=(\d+)", re.IGNORECASE)

_ALLOWED_EXTERNAL_PROVIDERS: dict[str, dict[str, Any]] = {
    "projectbunny": {
        "display_name": "ProjectBunny DX11/DX12 MCP",
        "license_boundary": "GPL-3.0",
        "isolation_mode": "external_process_or_mcp_only",
        "default_executables": ["projectbunny", "projectbunny-mcp"],
        "notes": "User-installed external MCP provider; never bundled or statically linked into modfix-mcp.",
    },
    "rdc_cli": {
        "display_name": "RenderDoc CLI (renderdoccmd / rdc-cli)",
        "license_boundary": "MIT",
        "isolation_mode": "external_process_or_mcp_only",
        "default_executables": ["renderdoccmd", "rdc-cli"],
        "notes": "Read-only capture inspection CLI.",
    },
    "pixtool": {
        "display_name": "Microsoft PIX for Windows (pixtool.exe)",
        "license_boundary": "Proprietary",
        "isolation_mode": "external_process_or_mcp_only",
        "default_executables": ["pixtool", "pixtool.exe"],
        "notes": "User-installed Windows SDK / PIX tool; external CLI invocation only.",
    },
    "wuwa_mod_cli": {
        "display_name": "Wuwa_Mod_Fixer CLI",
        "license_boundary": "GPL-3.0",
        "isolation_mode": "external_process_or_mcp_only",
        "default_executables": ["wuwa-mod-cli", "wuwa_mod_cli"],
        "notes": "External CLI only; requires prior workspace snapshot and post-run SHA-256 verification.",
    },
    "endfield_mod_repair": {
        "display_name": "Endfield-Mod-Repair CLI",
        "license_boundary": "MIT",
        "isolation_mode": "external_process_or_mcp_only",
        "default_executables": ["endfield-mod-repair", "Endfield-Mod-Repair.exe"],
        "notes": "WARNING: non-standard exit code 4 may still partially mutate disk; ALWAYS verify SHA-256 before & after.",
    },
}


def _parse_fa_log_txt(log_path: Path) -> list[dict[str, Any]]:
    draws: list[dict[str, Any]] = []
    cur_state: dict[str, Any] = {"ib": None, "vb0": None, "vs": None, "ps": None, "ps_t": {}}
    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            ln = raw.strip()
            if not ln:
                continue
            low = ln.lower()
            h_m = _FA_HASH_RE.search(ln)
            h_val = h_m.group(1).lower() if h_m else None
            if "iasetindexbuffer" in low and h_val:
                cur_state["ib"] = h_val
            elif "iasetvertexbuffers" in low and h_val:
                if "startslot=0" in low or "slot=0" in low or "startslot" not in low:
                    cur_state["vb0"] = h_val
            elif "vssetshader(" in low and h_val:
                cur_state["vs"] = h_val
            elif "pssetshader(" in low and h_val:
                cur_state["ps"] = h_val
            elif "pssetshaderresources" in low and h_val:
                sm = _FA_SLOT_RE.search(ln)
                slot = f"ps-t{sm.group(1)}" if sm else "ps-t0"
                cur_state["ps_t"][slot] = h_val
            else:
                dm = _FA_DRAW_LINE_RE.match(ln)
                if dm:
                    draws.append(
                        {
                            "draw_id": dm.group(1),
                            "ib": cur_state["ib"],
                            "vb0": cur_state["vb0"],
                            "vs": cur_state["vs"],
                            "ps": cur_state["ps"],
                            "ps_t": dict(cur_state["ps_t"]),
                            "call_args": dm.group(2),
                        }
                    )
    return draws


def _extract_dump_file_meta(p: Path, root: Path) -> dict[str, Any]:
    name = p.name
    stem = p.stem
    draw_m = _DRAW_ID_RE.match(name)
    tokens = {k.lower(): v.lower() for k, v in _DUMP_TOKEN_RE.findall(stem)}
    return {
        "rel_path": p.relative_to(root).as_posix(),
        "ext": p.suffix.lower(),
        "size": p.stat().st_size,
        "draw_id": draw_m.group(1) if draw_m else None,
        "hashes": tokens,
    }


def _compute_rotation_invariant_signature(raw: bytes, stride: int, centroid: list[float]) -> dict[str, Any]:
    """Compute normalized radial distribution quantiles & principal variance ratios (rotation-invariant)."""
    import struct as _st

    count = len(raw) // stride
    cx, cy, cz = centroid
    radii: list[float] = []
    # Diagonal + off-diagonal covariance sums
    c00 = c11 = c22 = c01 = c02 = c12 = 0.0
    valid = 0
    for i in range(count):
        off = i * stride
        if off + 12 > len(raw):
            break
        x, y, z = _st.unpack_from("<fff", raw, off)
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            continue
        dx, dy, dz = x - cx, y - cy, z - cz
        r = math.sqrt(dx * dx + dy * dy + dz * dz)
        radii.append(r)
        c00 += dx * dx
        c11 += dy * dy
        c22 += dz * dz
        c01 += dx * dy
        c02 += dx * dz
        c12 += dy * dz
        valid += 1
    if valid == 0:
        return {"radial_quantiles": None, "inertia_trace_ratio": None}
    radii.sort()
    max_r = max(radii[-1], 1e-6)
    norm_r = [v / max_r for v in radii]
    quantiles = [
        round(norm_r[min(len(norm_r) - 1, int(q * (len(norm_r) - 1)))], 5)
        for q in (0.1, 0.25, 0.5, 0.75, 0.9)
    ]
    # Rotation-invariant matrix trace / Frobenius norm ratio
    trace = c00 + c11 + c22
    frob = math.sqrt(c00 * c00 + c11 * c11 + c22 * c22 + 2.0 * (c01 * c01 + c02 * c02 + c12 * c12))
    sphericity = round(frob / max(trace, 1e-6), 5)
    return {"radial_quantiles": quantiles, "inertia_frob_ratio": sphericity}


def _collect_geometry_candidates(dir_path: Path, default_pos_stride: int = 40) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for p in sorted(dir_path.rglob("*")):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        if ext not in (".buf", ".ib"):
            continue
        tokens = {k.lower(): v.lower() for k, v in _DUMP_TOKEN_RE.findall(p.stem)}
        if ext == ".ib" or ("ib" in tokens and "vb0" not in tokens):
            kind = "ib"
            h = tokens.get("ib") or p.stem.lower()
            raw = p.read_bytes()
            stride = 4 if len(raw) % 4 == 0 else 2
            info = inspect_index_buffer(raw, stride=stride)
            key = (kind, h)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            candidates.append(
                {
                    "kind": kind,
                    "hash": h,
                    "rel_path": p.relative_to(dir_path).as_posix(),
                    "count": info["index_count"],
                    "stride": stride,
                    "aabb_min": None,
                    "aabb_max": None,
                    "extent": None,
                    "centroid": None,
                    "rot_sig": None,
                }
            )
        else:
            kind = "vb0"
            h = tokens.get("vb0") or next(iter(tokens.values()), p.stem.lower())
            raw = p.read_bytes()
            stride = default_pos_stride if len(raw) % default_pos_stride == 0 else 40
            info = inspect_position_buffer(raw, stride=stride)
            if info["vertex_count"] == 0 or info["extent"] is None:
                continue
            key = (kind, h)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            rot_sig = _compute_rotation_invariant_signature(raw, stride, info["centroid"])
            candidates.append(
                {
                    "kind": kind,
                    "hash": h,
                    "rel_path": p.relative_to(dir_path).as_posix(),
                    "count": info["vertex_count"],
                    "stride": stride,
                    "aabb_min": info["aabb_min"],
                    "aabb_max": info["aabb_max"],
                    "extent": info["extent"],
                    "centroid": info["centroid"],
                    "rot_sig": rot_sig,
                }
            )
    return candidates


def _vec_dist(a: list[float], b: list[float]) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def _score_geometry_pair(
    old_c: dict[str, Any], new_c: dict[str, Any], tol_pct: float
) -> tuple[float, dict[str, Any]]:
    if old_c["kind"] != new_c["kind"]:
        return 0.0, {}
    c1, c2 = old_c["count"], new_c["count"]
    if c1 == 0 or c2 == 0:
        return 0.0, {}
    rel_diff_pct = abs(c1 - c2) / max(c1, c2) * 100.0
    if rel_diff_pct > tol_pct:
        return 0.0, {"count_diff_pct": round(rel_diff_pct, 3)}

    count_score = max(0.0, 1.0 - (rel_diff_pct / max(tol_pct, 1e-6)) * 0.25)
    if old_c["kind"] == "ib":
        stride_bonus = 1.0 if old_c["stride"] == new_c["stride"] else 0.7
        conf = round(count_score * stride_bonus, 4)
        return conf, {"count_diff_pct": round(rel_diff_pct, 3)}

    ext1, ext2 = old_c["extent"], new_c["extent"]
    cen1, cen2 = old_c["centroid"], new_c["centroid"]
    diag = max(math.sqrt(sum(v * v for v in ext1)), 1e-4)
    ext_err = _vec_dist(ext1, ext2) / diag
    cen_err = _vec_dist(cen1, cen2) / diag
    aabb_geom_score = math.exp(-1.5 * (ext_err + cen_err))

    # Rotation-invariant radial & inertia score (Procrustes-like fallback for rotated exports)
    rs1 = old_c.get("rot_sig") or {}
    rs2 = new_c.get("rot_sig") or {}
    q1, q2 = rs1.get("radial_quantiles"), rs2.get("radial_quantiles")
    rot_score = aabb_geom_score
    rot_err = None
    if q1 and q2:
        rad_err = _vec_dist(q1, q2) / math.sqrt(len(q1))
        f1 = rs1.get("inertia_frob_ratio") or 0.0
        f2 = rs2.get("inertia_frob_ratio") or 0.0
        frob_err = abs(f1 - f2)
        rot_err = round(rad_err + frob_err, 5)
        rot_score = math.exp(-3.0 * (rad_err + frob_err))

    geom_score = max(aabb_geom_score, 0.9 * rot_score)
    conf = round(0.4 * count_score + 0.6 * geom_score, 4)
    metrics: dict[str, Any] = {
        "count_diff_pct": round(rel_diff_pct, 3),
        "extent_rel_err": round(ext_err, 5),
        "centroid_rel_err": round(cen_err, 5),
    }
    if rot_err is not None:
        metrics["rotation_invariant_err"] = rot_err
    return conf, metrics


def _max_weight_bipartite_match(weights: list[list[float]]) -> list[tuple[int, int]]:
    """Optimal maximum-weight bipartite matching (pure-Python Hungarian algorithm)."""
    n_rows = len(weights)
    if n_rows == 0:
        return []
    n_cols = len(weights[0])
    if n_cols == 0:
        return []
    transposed = False
    if n_rows > n_cols:
        weights = [[weights[r][c] for r in range(n_rows)] for c in range(n_cols)]
        n_rows, n_cols = n_cols, n_rows
        transposed = True

    max_w = max(max(row) for row in weights)
    cost = [[max_w - w for w in row] for row in weights]
    u = [0.0] * (n_rows + 1)
    v = [0.0] * (n_cols + 1)
    p = [0] * (n_cols + 1)
    way = [0] * (n_cols + 1)

    for i in range(1, n_rows + 1):
        p[0] = i
        j0 = 0
        minv = [float("inf")] * (n_cols + 1)
        used = [False] * (n_cols + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = float("inf")
            j1 = 0
            for j in range(1, n_cols + 1):
                if not used[j]:
                    cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(n_cols + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    pairs: list[tuple[int, int]] = []
    for j in range(1, n_cols + 1):
        if p[j] != 0:
            r, c = p[j] - 1, j - 1
            if transposed:
                pairs.append((c, r))
            else:
                pairs.append((r, c))
    return pairs


def register(ctx: ModfixContext) -> None:
    def dump_parse_frame_analysis(
        dump_dir: str,
        filter_hash: str | None = None,
    ) -> dict[str, Any]:
        root = Path(dump_dir)
        if not root.exists():
            raise FileNotFoundError(f"FrameAnalysis dump_dir not found: {dump_dir}")

        flt = filter_hash.lower() if filter_hash else None
        log_jsonl = root / "log.jsonl"
        log_txt = root / "log.txt"
        draw_calls: list[dict[str, Any]] = []
        log_format = "none"

        if log_jsonl.exists():
            log_format = "jsonl"
            with log_jsonl.open("r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    s = raw.strip()
                    if not s:
                        continue
                    rec = json.loads(s)
                    draw_calls.append(rec)
        elif log_txt.exists():
            log_format = "txt"
            draw_calls = _parse_fa_log_txt(log_txt)

        if flt:
            def _matches_dc(dc: dict[str, Any]) -> bool:
                vals = [
                    str(dc.get(k, "")).lower()
                    for k in ("ib", "vb0", "vs", "ps", "cs")
                ]
                ps_t = dc.get("ps_t") or {}
                if isinstance(ps_t, dict):
                    vals.extend(str(v).lower() for v in ps_t.values())
                return any(flt in v for v in vals)

            draw_calls = [dc for dc in draw_calls if _matches_dc(dc)]

        indexed_files: list[dict[str, Any]] = []
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.name in ("log.jsonl", "log.txt"):
                continue
            meta = _extract_dump_file_meta(p, root)
            if flt and flt not in meta["rel_path"].lower() and flt not in meta["hashes"].values():
                continue
            indexed_files.append(meta)

        return {
            "dump_dir": str(root.resolve()),
            "log_format": log_format,
            "filter_hash": filter_hash,
            "draw_call_count": len(draw_calls),
            "draw_calls": draw_calls,
            "indexed_file_count": len(indexed_files),
            "indexed_dump_files": indexed_files,
        }

    def dump_match_geometry(
        old_dir: str,
        new_dir: str,
        index_tolerance_pct: float = 3.0,
        position_stride: int = 40,
    ) -> dict[str, Any]:
        old_p = Path(old_dir)
        new_p = Path(new_dir)
        if not old_p.exists():
            raise FileNotFoundError(f"old_dir not found: {old_dir}")
        if not new_p.exists():
            raise FileNotFoundError(f"new_dir not found: {new_dir}")

        old_cands = _collect_geometry_candidates(old_p, default_pos_stride=position_stride)
        new_cands = _collect_geometry_candidates(new_p, default_pos_stride=position_stride)

        n_old = len(old_cands)
        n_new = len(new_cands)
        weight_matrix = [[0.0] * n_new for _ in range(n_old)]
        metrics_matrix: dict[tuple[int, int], dict[str, Any]] = {}
        for i, oc in enumerate(old_cands):
            for j, nc in enumerate(new_cands):
                score, metrics = _score_geometry_pair(oc, nc, index_tolerance_pct)
                weight_matrix[i][j] = score
                metrics_matrix[(i, j)] = metrics

        assignment = _max_weight_bipartite_match(weight_matrix)
        used_old: set[tuple[str, str]] = set()
        matches: list[dict[str, Any]] = []
        for i, j in sorted(assignment, key=lambda pair: weight_matrix[pair[0]][pair[1]], reverse=True):
            score = weight_matrix[i][j]
            if score <= 0.0:
                continue
            oc = old_cands[i]
            nc = new_cands[j]
            used_old.add((oc["kind"], oc["hash"]))
            matches.append(
                {
                    "kind": oc["kind"],
                    "old_hash": oc["hash"],
                    "new_hash": nc["hash"],
                    "confidence": score,
                    "old_file": oc["rel_path"],
                    "new_file": nc["rel_path"],
                    "metrics": metrics_matrix[(i, j)],
                }
            )

        unmatched_old = [
            {"kind": oc["kind"], "old_hash": oc["hash"], "old_file": oc["rel_path"]}
            for oc in old_cands
            if (oc["kind"], oc["hash"]) not in used_old
        ]
        return {
            "old_dir": str(old_p.resolve()),
            "new_dir": str(new_p.resolve()),
            "index_tolerance_pct": index_tolerance_pct,
            "matching_algorithm": "hungarian_bipartite_with_rotation_invariant_signature",
            "match_count": len(matches),
            "matches": matches,
            "unmatched_old": unmatched_old,
        }

    def shader_diff_layout(
        old_shader_path: str,
        new_shader_path: str,
        regex_pattern: str | None = None,
    ) -> dict[str, Any]:
        old_p = Path(old_shader_path)
        new_p = Path(new_shader_path)
        old_raw = old_p.read_bytes()
        new_raw = new_p.read_bytes()
        old_info = inspect_shader_bytes(old_raw, str(old_p.resolve()))
        new_info = inspect_shader_bytes(new_raw, str(new_p.resolve()))

        cb_var_shifts: list[dict[str, Any]] = []
        slot_swaps: list[dict[str, Any]] = []
        added_bindings: list[dict[str, Any]] = []
        removed_bindings: list[dict[str, Any]] = []

        if old_info["kind"] == "dxbc_binary" and new_info["kind"] == "dxbc_binary":
            old_cbs = {cb["name"]: cb for cb in old_info.get("constant_buffers", [])}
            new_cbs = {cb["name"]: cb for cb in new_info.get("constant_buffers", [])}
            for cb_name, ocb in old_cbs.items():
                ncb = new_cbs.get(cb_name)
                if not ncb:
                    continue
                ovars = {v["name"]: v for v in ocb.get("variables", [])}
                nvars = {v["name"]: v for v in ncb.get("variables", [])}
                for vname, ov in ovars.items():
                    nv = nvars.get(vname)
                    if nv and (
                        ov["start_offset"] != nv["start_offset"] or ov["size"] != nv["size"]
                    ):
                        cb_var_shifts.append(
                            {
                                "cbuffer": cb_name,
                                "variable": vname,
                                "old_offset": ov["start_offset"],
                                "new_offset": nv["start_offset"],
                                "old_size": ov["size"],
                                "new_size": nv["size"],
                            }
                        )

            old_by_name = {b["name"]: b for b in old_info.get("resource_bindings", [])}
            new_by_name = {b["name"]: b for b in new_info.get("resource_bindings", [])}
            for name, ob in old_by_name.items():
                nb = new_by_name.get(name)
                if nb is None:
                    removed_bindings.append(ob)
                elif ob["slot"] != nb["slot"]:
                    slot_swaps.append(
                        {
                            "name": name,
                            "type": ob["type"],
                            "old_slot": ob["slot"],
                            "new_slot": nb["slot"],
                        }
                    )
            for name, nb in new_by_name.items():
                if name not in old_by_name:
                    added_bindings.append(nb)

        regex_test: dict[str, Any] | None = None
        if regex_pattern is not None:
            text_target = new_raw.decode("utf-8", errors="replace")
            compiled = re.compile(regex_pattern, re.MULTILINE)
            found = list(compiled.finditer(text_target))
            matched_lines = [text_target.count("\n", 0, m.start()) + 1 for m in found]
            regex_test = {
                "pattern": regex_pattern,
                "matched": len(found) > 0,
                "match_count": len(found),
                "matched_lines": matched_lines[:50],
            }

        return {
            "old_shader": str(old_p.resolve()),
            "new_shader": str(new_p.resolve()),
            "old_kind": old_info["kind"],
            "new_kind": new_info["kind"],
            "shader_model_changed": old_info.get("shader_model") != new_info.get("shader_model"),
            "old_shader_model": old_info.get("shader_model"),
            "new_shader_model": new_info.get("shader_model"),
            "constant_buffer_var_shifts": cb_var_shifts,
            "slot_swaps": slot_swaps,
            "added_bindings": added_bindings,
            "removed_bindings": removed_bindings,
            "regex_test": regex_test,
        }

    def runtime_probe_bridge(
        provider: str,
        action: str = "probe",
        executable_path: str | None = None,
        args: list[str] | None = None,
    ) -> dict[str, Any]:
        prov_key = provider.lower().strip()
        if prov_key not in _ALLOWED_EXTERNAL_PROVIDERS:
            raise ValueError(
                f"Provider '{provider}' is not in the allowlisted external bridge registry: "
                f"{sorted(_ALLOWED_EXTERNAL_PROVIDERS.keys())}"
            )
        meta = _ALLOWED_EXTERNAL_PROVIDERS[prov_key]
        detected_path: str | None = None
        if executable_path:
            ep = Path(executable_path)
            detected_path = str(ep.resolve()) if ep.exists() else None
        else:
            for cand in meta["default_executables"]:
                found = shutil.which(cand)
                if found:
                    detected_path = found
                    break

        if action not in ("probe", "inspect_command"):
            raise ValueError(
                "runtime_probe_bridge is read-only (F4); only 'probe' and 'inspect_command' are permitted."
            )

        return {
            "provider": prov_key,
            "display_name": meta["display_name"],
            "license_boundary": meta["license_boundary"],
            "isolation_mode": meta["isolation_mode"],
            "executable_detected": detected_path is not None,
            "executable_path": detected_path,
            "planned_args": args or [],
            "notes": meta["notes"],
            "destructive_execution_blocked": True,
        }

    def _stage_catalog(file_name: str, payload: dict[str, Any]) -> Path:
        cat_dir = ctx.state_root / "sessions" / ctx.evidence.session_id / "catalogs"
        cat_dir.mkdir(parents=True, exist_ok=True)
        staged = cat_dir / file_name
        staged.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
        )
        return staged

    def _safe_label(label: str | None, default: str) -> str:
        raw = (label or default).strip() or default
        return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in raw)

    def catalog_snapshot_resources(
        dump_dir: str,
        game_id: str,
        game_version: str | None = None,
        anonymize: bool = False,
    ) -> dict[str, Any]:
        snap = build_resource_snapshot(
            dump_dir, game_id=game_id, game_version=game_version, anonymize=anonymize
        )
        staged = _stage_catalog(
            f"{game_id.lower()}_snapshot_{_safe_label(game_version, 'unversioned')}.json", snap
        )
        return {
            "game_id": snap["game_id"],
            "game_version": snap["game_version"],
            "resource_counts": snap["resource_counts"],
            "provenance": snap["provenance"],
            "read_only_source": True,
            "staged_snapshot_path": str(staged),
        }

    def catalog_propose_migrations(
        old_source: str,
        new_source: str,
        game_id: str,
        from_version: str | None = None,
        to_version: str | None = None,
        focus_hashes: list[str] | None = None,
        focus_mod_dir: str | None = None,
        focus_only: bool = False,
        count_tolerance_pct: float = 15.0,
        min_score: float = 0.35,
    ) -> dict[str, Any]:
        focus = list(focus_hashes or [])
        if focus_mod_dir:
            focus.extend(collect_referenced_hashes(focus_mod_dir).keys())
        doc = propose_hash_migrations(
            old_source,
            new_source,
            game_id=game_id,
            from_version=from_version,
            to_version=to_version,
            focus_hashes=focus or None,
            focus_only=focus_only,
            count_tolerance_pct=count_tolerance_pct,
            min_score=min_score,
        )
        name = (
            f"{game_id.lower()}_migration_candidates_"
            f"{_safe_label(doc.get('from_version'), 'old')}_to_"
            f"{_safe_label(doc.get('to_version'), 'new')}.json"
        )
        staged = _stage_catalog(name, doc)
        return {**doc, "read_only_source": True, "staged_candidates_path": str(staged)}

    def catalog_promote_migrations(
        candidates_path: str,
        min_confidence: float = 0.85,
        accept_hashes: list[str] | None = None,
        reject_hashes: list[str] | None = None,
        include_ambiguous: bool = False,
    ) -> dict[str, Any]:
        cp = Path(candidates_path)
        if not cp.is_file():
            raise FileNotFoundError(f"candidates_path not found: {candidates_path}")
        doc = json.loads(cp.read_text(encoding="utf-8-sig"))
        catalog = promote_migration_candidates(
            doc,
            min_confidence=min_confidence,
            accept=accept_hashes,
            reject=reject_hashes,
            include_ambiguous=include_ambiguous,
        )
        gid = str(catalog.get("game_id") or "unknown").lower()
        name = (
            f"{gid}_migrations_{_safe_label(doc.get('from_version'), 'old')}_to_"
            f"{_safe_label(doc.get('to_version'), 'new')}.json"
        )
        staged = _stage_catalog(name, catalog)
        return {
            **catalog,
            "promoted_count": len(catalog["migrations"]),
            "staged_catalog_path": str(staged),
        }

    ctx.registry.register(
        ToolSpec(
            name="dump_parse_frame_analysis",
            family=ToolFamily.DUMP,
            description="[P1] Parse FrameAnalysis log.jsonl / log.txt & dump files with hash filtering and 16 KB Evidence projection.",
            input_schema={
                "type": "object",
                "required": ["dump_dir"],
                "properties": {
                    "dump_dir": {"type": "string"},
                    "filter_hash": {"type": "string"},
                },
            },
            destructive=False,
            handler=dump_parse_frame_analysis,
            stage="P1",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="dump_match_geometry",
            family=ToolFamily.DUMP,
            description="[P1] Auto-match old/new FrameAnalysis dumps by vertex/index count (±3%), stride, and AABB/centroid geometry fingerprint.",
            input_schema={
                "type": "object",
                "required": ["old_dir", "new_dir"],
                "properties": {
                    "old_dir": {"type": "string"},
                    "new_dir": {"type": "string"},
                    "index_tolerance_pct": {"type": "number", "default": 3.0},
                    "position_stride": {"type": "integer", "default": 40},
                },
            },
            destructive=False,
            handler=dump_match_geometry,
            stage="P1",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="shader_diff_layout",
            family=ToolFamily.DUMP,
            description="[P1] Diff old/new DXBC/HLSL/ASM constant buffer variable offsets, resource slot swaps, and run offline ShaderRegex tests.",
            input_schema={
                "type": "object",
                "required": ["old_shader_path", "new_shader_path"],
                "properties": {
                    "old_shader_path": {"type": "string"},
                    "new_shader_path": {"type": "string"},
                    "regex_pattern": {"type": "string"},
                },
            },
            destructive=False,
            handler=shader_diff_layout,
            stage="P1",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="runtime_probe_bridge",
            family=ToolFamily.DUMP,
            description="[P1] Allowlisted external provider probe & license-boundary bridge (ProjectBunny/rdc-cli/pixtool/wuwa-mod-cli/endfield-mod-repair).",
            input_schema={
                "type": "object",
                "required": ["provider"],
                "properties": {
                    "provider": {"type": "string"},
                    "action": {
                        "type": "string",
                        "enum": ["probe", "inspect_command"],
                        "default": "probe",
                    },
                    "executable_path": {"type": "string"},
                    "args": {"type": "array", "items": {"type": "string"}},
                },
            },
            destructive=False,
            handler=runtime_probe_bridge,
            stage="P1",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="catalog_snapshot_resources",
            family=ToolFamily.DUMP,
            description="Read-only fingerprint of IB/VB/texture/SRV resources in a FrameAnalysis dump into a reusable JSON snapshot (take one before each game update).",
            input_schema={
                "type": "object",
                "required": ["dump_dir", "game_id"],
                "properties": {
                    "dump_dir": {"type": "string"},
                    "game_id": {"type": "string"},
                    "game_version": {"type": "string"},
                    "anonymize": {"type": "boolean", "default": False},
                },
            },
            destructive=False,
            stage="P1",
            handler=catalog_snapshot_resources,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="catalog_propose_migrations",
            family=ToolFamily.DUMP,
            description="Propose old->new hash migration candidates (confidence, tier, ambiguity, evidence, IB part map) between two snapshots or dump dirs; output is unreviewed and never auto-loaded.",
            input_schema={
                "type": "object",
                "required": ["old_source", "new_source", "game_id"],
                "properties": {
                    "old_source": {"type": "string"},
                    "new_source": {"type": "string"},
                    "game_id": {"type": "string"},
                    "from_version": {"type": "string"},
                    "to_version": {"type": "string"},
                    "focus_hashes": {"type": "array", "items": {"type": "string"}},
                    "focus_mod_dir": {"type": "string"},
                    "focus_only": {"type": "boolean", "default": False},
                    "count_tolerance_pct": {"type": "number", "default": 15.0},
                    "min_score": {"type": "number", "default": 0.35},
                },
            },
            destructive=False,
            stage="P1",
            handler=catalog_propose_migrations,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="catalog_promote_migrations",
            family=ToolFamily.DUMP,
            description="Promote reviewed hash migration candidates (confidence threshold + explicit accept/reject lists) into a staged catalog with migrations and migration_meta.",
            input_schema={
                "type": "object",
                "required": ["candidates_path"],
                "properties": {
                    "candidates_path": {"type": "string"},
                    "min_confidence": {"type": "number", "default": 0.85},
                    "accept_hashes": {"type": "array", "items": {"type": "string"}},
                    "reject_hashes": {"type": "array", "items": {"type": "string"}},
                    "include_ambiguous": {"type": "boolean", "default": False},
                },
            },
            destructive=False,
            stage="P1",
            handler=catalog_promote_migrations,
        )
    )

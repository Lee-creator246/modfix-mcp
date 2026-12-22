"""Family 7: Post-patch static verification gate (P0) and P1/P2 visual/cross-engine hooks."""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import struct
import subprocess
import uuid
import zlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..contracts import ToolFamily, VerificationResult
from ..external_tools import resolve_external_tool
from ..native_bridge import inspect_dds_bytes, parse_ini_cst, render_ini_cst
from ..registry import ToolSpec
from ..render_judgment import (
    OUTCOME_FAIL,
    OUTCOME_INCONCLUSIVE,
    OUTCOME_PASS,
    judge_render_outcome,
    resolve_fix_intent,
)
from ..render_preview import VIEW_NAMES, render_mesh_multiview
from ..scene_viewer import assemble_mod_scene, generate_interactive_viewer_html
from ..text_codec import decode_text_bytes

if TYPE_CHECKING:
    from ..server import ModfixContext


def _find_tx_entry(state_root: Path, tx_id: str) -> dict[str, Any] | None:
    lp = state_root / "tx_ledger.json"
    if not lp.exists():
        return None
    entries = json.loads(lp.read_text(encoding="utf-8"))
    return next((e for e in entries if e.get("tx_id") == tx_id), None)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _decode_png_rgb(raw: bytes) -> tuple[int, int, bytes]:
    """Decode non-interlaced 8-bit RGB/RGBA/Grayscale PNG into tightly packed RGB bytes."""
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid PNG signature")
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    idat_chunks: list[bytes] = []
    while pos + 8 <= len(raw):
        length, ctype = struct.unpack_from(">I4s", raw, pos)
        pos += 8
        data = raw[pos : pos + length]
        pos += length + 4  # skip CRC
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(
                ">IIBBBBB", data
            )
        elif ctype == b"IDAT":
            idat_chunks.append(data)
        elif ctype == b"IEND":
            break
    if width <= 0 or height <= 0:
        raise ValueError("Missing or invalid PNG IHDR")
    if bit_depth != 8 or interlace != 0:
        raise ValueError(f"Unsupported PNG format (bit_depth={bit_depth}, interlace={interlace})")
    if color_type == 2:
        bpp = 3
    elif color_type == 6:
        bpp = 4
    elif color_type == 0:
        bpp = 1
    else:
        raise ValueError(f"Unsupported PNG color_type={color_type}")

    decompressed = zlib.decompress(b"".join(idat_chunks))
    stride = width * bpp
    expected = height * (1 + stride)
    if len(decompressed) < expected:
        raise ValueError("Truncated PNG IDAT stream")

    prev = bytearray(stride)
    rgb = bytearray(width * height * 3)
    in_pos = 0
    out_pos = 0
    for _y in range(height):
        ftype = decompressed[in_pos]
        in_pos += 1
        row = bytearray(decompressed[in_pos : in_pos + stride])
        in_pos += stride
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
                row[i] = (row[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        elif ftype != 0:
            raise ValueError(f"Unsupported PNG filter type {ftype}")
        prev = row

        if bpp == 3:
            rgb[out_pos : out_pos + stride] = row
            out_pos += stride
        elif bpp == 4:
            for x in range(0, stride, 4):
                rgb[out_pos] = row[x]
                rgb[out_pos + 1] = row[x + 1]
                rgb[out_pos + 2] = row[x + 2]
                out_pos += 3
        else:
            for x in range(stride):
                v = row[x]
                rgb[out_pos] = v
                rgb[out_pos + 1] = v
                rgb[out_pos + 2] = v
                out_pos += 3
    return width, height, bytes(rgb)


def _decode_ppm_rgb(raw: bytes) -> tuple[int, int, bytes]:
    """Decode binary P6 PPM image into tightly packed RGB bytes."""
    if not raw.startswith(b"P6"):
        raise ValueError("Invalid PPM signature")
    tokens: list[bytes] = []
    pos = 2
    n = len(raw)
    while len(tokens) < 3 and pos < n:
        while pos < n and raw[pos] in b" \t\r\n":
            pos += 1
        if pos < n and raw[pos] == ord("#"):
            while pos < n and raw[pos] != ord("\n"):
                pos += 1
            continue
        start = pos
        while pos < n and raw[pos] not in b" \t\r\n":
            pos += 1
        if pos > start:
            tokens.append(raw[start:pos])
    if len(tokens) < 3:
        raise ValueError("Incomplete PPM header")
    width, height, maxval = int(tokens[0]), int(tokens[1]), int(tokens[2])
    if maxval != 255:
        raise ValueError(f"Unsupported PPM maxval={maxval}")
    if pos < n and raw[pos] in b" \t\r\n":
        pos += 1
    expected = width * height * 3
    payload = raw[pos : pos + expected]
    if len(payload) < expected:
        raise ValueError("Truncated PPM payload")
    return width, height, payload


def _decode_bmp_rgb(raw: bytes) -> tuple[int, int, bytes]:
    """Decode uncompressed 24/32-bit BMP into tightly packed RGB bytes."""
    if len(raw) < 54 or raw[:2] != b"BM":
        raise ValueError("Invalid BMP signature")
    pixel_offset = struct.unpack_from("<I", raw, 10)[0]
    width, height_signed, _planes, bpp, compression = struct.unpack_from("<iiHHI", raw, 18)
    if compression != 0 or bpp not in (24, 32):
        raise ValueError(f"Unsupported BMP format (bpp={bpp}, compression={compression})")
    top_down = height_signed < 0
    height = abs(height_signed)
    bytes_per_px = bpp // 8
    row_stride = ((width * bytes_per_px + 3) // 4) * 4
    rgb = bytearray(width * height * 3)
    out_pos = 0
    for y in range(height):
        src_y = y if top_down else (height - 1 - y)
        row_start = pixel_offset + src_y * row_stride
        for x in range(width):
            px = row_start + x * bytes_per_px
            rgb[out_pos] = raw[px + 2]
            rgb[out_pos + 1] = raw[px + 1]
            rgb[out_pos + 2] = raw[px]
            out_pos += 3
    return width, height, bytes(rgb)


def _load_rgb_image(path: Path) -> tuple[int, int, bytes]:
    raw = path.read_bytes()
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return _decode_png_rgb(raw)
    if raw.startswith(b"P6"):
        return _decode_ppm_rgb(raw)
    if raw.startswith(b"BM"):
        return _decode_bmp_rgb(raw)
    raise ValueError(f"Unsupported image format for built-in perceptual diff: {path.name}")


def _compute_perceptual_diff(ref_rgb: bytes, cand_rgb: bytes) -> dict[str, float]:
    """Compute Rec.709 luminance + chroma perceptual error metrics normalized to [0.0, 1.0]."""
    pixel_count = len(ref_rgb) // 3
    if pixel_count == 0:
        return {"mean_error": 0.0, "peak_error": 0.0, "psnr_db": 99.0}
    total_err = 0.0
    peak_err = 0.0
    mse_sum = 0.0
    inv255 = 1.0 / 255.0
    for i in range(0, len(ref_rgb), 3):
        dr = (ref_rgb[i] - cand_rgb[i]) * inv255
        dg = (ref_rgb[i + 1] - cand_rgb[i + 1]) * inv255
        db = (ref_rgb[i + 2] - cand_rgb[i + 2]) * inv255
        mse_sum += (dr * dr + dg * dg + db * db) / 3.0
        dy = 0.2126 * dr + 0.7152 * dg + 0.0722 * db
        cr = dr - dy
        cg = dg - dy
        cb = db - dy
        chroma_sq = 0.5 * (cr * cr + cg * cg + cb * cb)
        err = min(1.0, math.sqrt(dy * dy + 0.5 * chroma_sq))
        total_err += err
        peak_err = max(peak_err, err)
    mean_err = total_err / pixel_count
    mse = mse_sum / pixel_count
    psnr = 99.0 if mse <= 1e-12 else min(99.0, 10.0 * math.log10(1.0 / mse))
    return {
        "mean_error": round(mean_err, 6),
        "peak_error": round(peak_err, 6),
        "psnr_db": round(psnr, 2),
    }


def _try_run_flip_cli(flip_bin: str, ref_path: Path, cand_path: Path) -> dict[str, float] | None:
    """Attempt read-only NVlabs/flip CLI invocation and parse Mean/Max perceptual error."""
    try:
        proc = subprocess.run(
            [flip_bin, "-r", str(ref_path), "-t", str(cand_path), "--no-error-map"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    output = f"{proc.stdout}\n{proc.stderr}"
    mean_m = re.search(r"Mean:\s*([0-9]*\.?[0-9]+)", output, re.IGNORECASE)
    max_m = re.search(r"Max:\s*([0-9]*\.?[0-9]+)", output, re.IGNORECASE)
    if not mean_m:
        return None
    mean_val = float(mean_m.group(1))
    peak_val = float(max_m.group(1)) if max_m else mean_val
    return {"mean_error": round(mean_val, 6), "peak_error": round(peak_val, 6)}


def _same_bytes(a: Path, b: Path) -> bool:
    try:
        if a.resolve() == b.resolve():
            return True
        return a.stat().st_size == b.stat().st_size and a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def _compare_image_pair(
    ref_path: Path, cand_path: Path, flip_bin: str | None, prefer_flip_cli: bool
) -> dict[str, Any]:
    """Compare one image pair. Returns metrics, or ``{"error": reason, ...}`` if it can't compare."""
    if not ref_path.exists() or not cand_path.exists():
        return {"error": "missing_image_file"}
    if flip_bin and prefer_flip_cli:
        flip_metrics = _try_run_flip_cli(flip_bin, ref_path, cand_path)
        if flip_metrics is not None:
            return {"backend": "nvlabs_flip_cli", **flip_metrics}
    try:
        rw, rh, r_rgb = _load_rgb_image(ref_path)
        cw, ch, c_rgb = _load_rgb_image(cand_path)
    except (OSError, ValueError, zlib.error) as exc:
        return {"error": f"decode_error: {exc}"}
    if (rw, rh) != (cw, ch):
        return {
            "error": "dimension_mismatch",
            "reference_dims": [rw, rh],
            "candidate_dims": [cw, ch],
        }
    return {
        "backend": "builtin_perceptual_diff",
        "width": rw,
        "height": rh,
        **_compute_perceptual_diff(r_rgb, c_rgb),
    }


def register(ctx: ModfixContext) -> None:
    def verify_static_gate(
        mod_root: str,
        entry_ini: str,
        tx_id: str,
        game_id: str,
        recheck_operations: list[str] | None = None,
        gpu_vendor: str = "unknown",
    ) -> dict[str, Any]:
        root_p = Path(mod_root).resolve()
        full = root_p / entry_ini
        src, _src_encoding = decode_text_bytes(full.read_bytes())
        doc = parse_ini_cst(src)
        roundtrip_ok = render_ini_cst(doc) == src
        balanced = doc["unbalanced_if_depth"] == 0

        checks: list[dict[str, Any]] = [
            {"check": "cst_roundtrip", "ok": roundtrip_ok},
            {"check": "if_endif_balanced", "ok": balanced},
        ]

        # 1. Post-patch CST parse & static lint zero-error gate
        parse_res = ctx.invoke("ini_parse_cst", {"mod_root": mod_root, "entry_ini": entry_ini})
        cst_h = parse_res["data"]["cst_handle"]
        lint_res = ctx.invoke(
            "ini_lint_static",
            {"cst_handle": cst_h, "game_id": game_id, "gpu_vendor": gpu_vendor},
        )
        error_diags = [
            d for d in lint_res["data"]["diagnostics"] if d.get("severity") in ("error", "critical")
        ]
        lint_ok = len(error_diags) == 0
        checks.append(
            {
                "check": "post_patch_lint_zero_errors",
                "ok": lint_ok,
                "remaining_errors": len(error_diags),
            }
        )

        # 2. Ledger after_sha256 & modified DDS/binary integrity verification
        tx_entry = _find_tx_entry(ctx.state_root, tx_id)
        ledger_ok = True
        dds_ok = True
        if tx_entry is not None:
            tx_root = Path(tx_entry["mod_root"])
            for af in tx_entry.get("applied_files", []):
                target_rel = af.get("renamed_to") or af["rel_path"]
                target_path = tx_root / target_rel
                if not target_path.exists():
                    ledger_ok = False
                    continue
                cur_bytes = target_path.read_bytes()
                if hashlib.sha256(cur_bytes).hexdigest() != af["after_sha256"]:
                    ledger_ok = False
                if target_path.suffix.lower() == ".dds":
                    dds_info = inspect_dds_bytes(cur_bytes, filename=target_path.name)
                    if not dds_info["valid_magic"] or dds_info["truncated_payload"]:
                        dds_ok = False
            checks.append({"check": "ledger_sha256_integrity", "ok": ledger_ok})
            if any(
                Path(af.get("renamed_to") or af["rel_path"]).suffix.lower() == ".dds"
                for af in tx_entry.get("applied_files", [])
            ):
                checks.append({"check": "modified_dds_integrity", "ok": dds_ok})

        # 3. Idempotency NO_OP recheck
        recheck_noop = True
        if recheck_operations:
            plan_res = ctx.invoke(
                "patch_plan_ini",
                {"cst_handle": cst_h, "game_id": game_id, "operations": recheck_operations},
            )
            recheck_noop = plan_res["data"]["status"] == "no_op"
            checks.append({"check": "idempotency_recheck_noop", "ok": recheck_noop})

        static_ok = roundtrip_ok and balanced and lint_ok and ledger_ok and dds_ok and recheck_noop
        return VerificationResult(
            tx_id=tx_id,
            static_verified=static_ok,
            render_verified=False,  # Static checks NEVER certify render_verified!
            cst_roundtrip_clean=roundtrip_ok,
            idempotency_recheck_noop=recheck_noop,
            checks=checks,
        ).model_dump(mode="json")

    def asset_extract_reference(
        source_path: str,
        provider: str = "local_folder",
        executable_path: str | None = None,
        filter_ext: list[str] | None = None,
    ) -> dict[str, Any]:
        """Read-only reference asset/mip-hash extraction with external UnityPy/AnimeStudio/CUE4Parse protocol probe."""
        allowed_providers = {
            "local_folder": {
                "display_name": "Local Unpacked Reference Folder",
                "license_boundary": "MIT (built-in read-only)",
                "default_executables": [],
            },
            "unitypy": {
                "display_name": "UnityPy (Python module)",
                "license_boundary": "MIT",
                "default_executables": [],
            },
            "animestudio_cli": {
                "display_name": "AnimeStudio CLI",
                "license_boundary": "MIT",
                "default_executables": ["AnimeStudio.CLI", "AnimeStudioCLI", "animestudio-cli"],
            },
            "cue4parse": {
                "display_name": "CUE4Parse CLI",
                "license_boundary": "Apache-2.0",
                "default_executables": ["CUE4Parse", "cue4parse-cli"],
            },
        }
        prov_key = provider.lower().strip()
        if prov_key not in allowed_providers:
            raise ValueError(
                f"Unsupported asset_extract_reference provider '{provider}'. "
                f"Allowed: {sorted(allowed_providers.keys())}"
            )
        meta = allowed_providers[prov_key]
        src = Path(source_path)
        if not src.exists():
            raise FileNotFoundError(f"Reference source_path not found: {source_path}")

        exts = {
            e.lower() if e.startswith(".") else f".{e.lower()}"
            for e in (filter_ext or [".dds", ".buf", ".ib"])
        }

        if prov_key == "local_folder":
            mip_hashes: list[dict[str, Any]] = []
            buffer_refs: list[dict[str, Any]] = []
            targets = [src] if src.is_file() else sorted(p for p in src.rglob("*") if p.is_file())
            for p in targets:
                ext = p.suffix.lower()
                if ext not in exts:
                    continue
                rel = p.name if src.is_file() else p.relative_to(src).as_posix()
                raw = p.read_bytes()
                sha = hashlib.sha256(raw).hexdigest()
                if ext == ".dds":
                    info = inspect_dds_bytes(raw, filename=p.name)
                    mip_hashes.append(
                        {
                            "rel_path": rel,
                            "sha256": sha,
                            "width": info.get("width"),
                            "height": info.get("height"),
                            "dxgi_format_name": info.get("dxgi_format_name"),
                            "payload_crc32c": info.get("payload_crc32c"),
                            "mip_crc32c": info.get("mip_crc32c", []),
                        }
                    )
                else:
                    buffer_refs.append(
                        {
                            "rel_path": rel,
                            "ext": ext,
                            "byte_len": len(raw),
                            "sha256": sha,
                        }
                    )
            return {
                "status": "ok",
                "provider": prov_key,
                "source_path": str(src.resolve()),
                "read_only": True,
                "texture_count": len(mip_hashes),
                "mip_hashes": mip_hashes,
                "buffer_count": len(buffer_refs),
                "buffer_refs": buffer_refs,
            }

        if prov_key == "unitypy":
            import importlib.util

            installed = importlib.util.find_spec("UnityPy") is not None
            return {
                "status": "provider_ready" if installed else "external_provider_unavailable",
                "provider": prov_key,
                "display_name": meta["display_name"],
                "license_boundary": meta["license_boundary"],
                "source_path": str(src.resolve()),
                "read_only": True,
                "unitypy_installed": installed,
                "notes": (
                    "UnityPy is available for read-only Texture2D/Mesh reference extraction."
                    if installed
                    else "Install UnityPy (MIT) to enable direct Unity bundle reference extraction."
                ),
            }

        detected_bin: str | None = None
        if executable_path:
            ep = Path(executable_path)
            detected_bin = str(ep.resolve()) if ep.exists() else None
        else:
            for cand in meta["default_executables"]:
                found = shutil.which(cand)
                if found:
                    detected_bin = found
                    break

        version_info: str | None = None
        if detected_bin:
            try:
                proc = subprocess.run(
                    [detected_bin, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                out = (proc.stdout or proc.stderr or "").strip()
                version_info = out.splitlines()[0] if out else None
            except (OSError, subprocess.SubprocessError):
                version_info = None

        return {
            "status": "provider_ready" if detected_bin else "external_provider_unavailable",
            "provider": prov_key,
            "display_name": meta["display_name"],
            "license_boundary": meta["license_boundary"],
            "source_path": str(src.resolve()),
            "read_only": True,
            "executable_detected": detected_bin is not None,
            "executable_path": detected_bin,
            "version_info": version_info,
            "planned_command": [
                detected_bin or meta["default_executables"][0],
                "--list",
                str(src.resolve()),
            ],
        }

    def verify_visual_offline(
        tx_id: str,
        reference_images: list[str] | None = None,
        candidate_images: list[str] | None = None,
        max_mean_error: float = 0.05,
        max_peak_error: float = 0.25,
        prefer_flip_cli: bool = True,
        flip_exe: str | None = None,
        renderer_hint: str = "offline_multiview",
        vlm_defect_notes: list[str] | None = None,
        fix_intent: str | None = None,
        baseline_images: list[str] | None = None,
        min_change_mean_error: float = 0.005,
        min_change_peak_error: float = 0.10,
    ) -> dict[str, Any]:
        """Intent-aware offline multi-view perceptual verification.

        ``reference_images`` are known-good *target* renders; ``baseline_images`` are pre-fix renders.
        The verdict (``render_outcome`` = pass / fail / inconclusive) depends on ``fix_intent``
        (see ``render_judgment``). This is the ONLY offline pathway permitted to set
        render_verified=True, and only on ``pass``.
        """
        refs = list(reference_images or [])
        bases = list(baseline_images or [])
        cands = list(candidate_images or [])
        vlm_defects = [n.strip() for n in (vlm_defect_notes or []) if n and n.strip()]

        intent, intent_source = resolve_fix_intent(
            fix_intent, has_reference=bool(refs), has_baseline=bool(bases)
        )

        flip_bin: str | None = None
        if flip_exe or prefer_flip_cli:
            flip_bin = resolve_external_tool(
                "flip",
                explicit_path=flip_exe,
                state_root=ctx.state_root,
                repo_root=ctx.rules_root.parent,
            )

        tx_entry = _find_tx_entry(ctx.state_root, tx_id)
        checks: list[dict[str, Any]] = [
            {"check": "tx_ledger_present", "ok": tx_entry is not None, "tx_id": tx_id},
            {"check": "vlm_defect_audit_clean", "ok": len(vlm_defects) == 0, "defects": vlm_defects},
            {
                "check": "fix_intent_known",
                "ok": intent is not None,
                "fix_intent": intent,
                "source": intent_source,
            },
        ]

        def _envelope(
            verdict: dict[str, Any], views: list[dict[str, Any]], backend: str
        ) -> dict[str, Any]:
            outcome = verdict["render_outcome"]
            return {
                "status": verdict["status"],
                "render_outcome": outcome,
                "reason": verdict.get("reason", ""),
                "fix_intent": verdict.get("fix_intent", intent),
                "fix_intent_source": verdict.get("fix_intent_source", intent_source),
                "tx_id": tx_id,
                "static_verified": tx_entry is not None,
                "render_verified": outcome == OUTCOME_PASS,
                "renderer_hint": renderer_hint,
                "flip_cli_detected": flip_bin is not None,
                "flip_cli_path": flip_bin,
                "backend": backend,
                "view_count": len(views),
                "views": views,
                "verdict": verdict,
                "checks": checks,
            }

        if not cands or not (refs or bases):
            checks.append(
                {
                    "check": "rendered_view_pairs_present",
                    "ok": False,
                    "reason": "No candidate views, or neither reference nor baseline views provided.",
                }
            )
            verdict = {
                "render_outcome": OUTCOME_INCONCLUSIVE,
                "status": "awaiting_rendered_views",
                "reason": "No reference/baseline/candidate rendered views provided.",
            }
            return _envelope(verdict, [], "none")

        mismatched = [
            (name, len(seq))
            for name, seq in (("reference", refs), ("baseline", bases))
            if seq and len(seq) != len(cands)
        ]
        if mismatched:
            checks.append(
                {
                    "check": "rendered_view_pair_alignment",
                    "ok": False,
                    "candidate_count": len(cands),
                    **{f"{name}_count": n for name, n in mismatched},
                }
            )
            verdict = {
                "render_outcome": OUTCOME_INCONCLUSIVE,
                "status": "view_pair_count_mismatch",
                "reason": "Reference/baseline view count differs from candidate view count.",
            }
            return _envelope(verdict, [], "none")

        used_backends: set[str] = set()
        cache: dict[tuple[str, str], dict[str, Any]] = {}

        def _cmp(a: str, b: str) -> dict[str, Any]:
            key = (a, b)
            if key not in cache:
                res = _compare_image_pair(Path(a), Path(b), flip_bin, prefer_flip_cli)
                if "backend" in res:
                    used_backends.add(res["backend"])
                cache[key] = res
            return cache[key]

        views: list[dict[str, Any]] = []
        for idx, c_str in enumerate(cands):
            view: dict[str, Any] = {"view_index": idx, "candidate": c_str}
            if refs:
                view["reference"] = refs[idx]
                view["vs_reference"] = _cmp(refs[idx], c_str)
            if bases:
                view["baseline"] = bases[idx]
                view["vs_baseline"] = _cmp(bases[idx], c_str)
            if refs and bases:
                view["baseline_vs_reference"] = _cmp(refs[idx], bases[idx])
            views.append(view)

        verdict = judge_render_outcome(
            fix_intent=intent,
            intent_source=intent_source,
            views=views,
            has_reference=bool(refs),
            has_baseline=bool(bases),
            vlm_defects=vlm_defects,
            max_mean_error=max_mean_error,
            max_peak_error=max_peak_error,
            min_change_mean_error=min_change_mean_error,
            min_change_peak_error=min_change_peak_error,
        )

        # Flatten the primary comparison onto each view for quick reading (and backwards compat).
        primary_key = "vs_reference" if refs else "vs_baseline"
        for v in views:
            primary = v.get(primary_key) or {}
            if "error" in primary:
                v["reason"] = primary["error"]
                for k in ("reference_dims", "candidate_dims"):
                    if k in primary:
                        v[k] = primary[k]
            else:
                for k in ("backend", "width", "height", "mean_error", "peak_error", "psnr_db"):
                    if k in primary:
                        v[k] = primary[k]

        checks.append(
            {
                "check": "intent_aware_render_judgment",
                "ok": verdict["render_outcome"] == OUTCOME_PASS,
                "render_outcome": verdict["render_outcome"],
                "status": verdict["status"],
                "fix_intent": intent,
                "max_mean_error": max_mean_error,
                "max_peak_error": max_peak_error,
                "min_change_mean_error": min_change_mean_error,
                "min_change_peak_error": min_change_peak_error,
                "passed_views": sum(1 for v in views if v.get("ok")),
                "total_views": len(views),
            }
        )
        backend = ",".join(sorted(used_backends)) if used_backends else "none"
        return _envelope(verdict, views, backend)

    def engine_patch_adapter(
        engine: str,
        target_path: str,
        action: str = "inspect",
        executable_path: str | None = None,
    ) -> dict[str, Any]:
        """Read-only cross-engine inspection & dry-run patch planning adapter (MIT boundary)."""
        eng_key = engine.lower().strip()
        act_key = action.lower().strip()
        allowed_engines = {
            "ue_iostore": {
                "display_name": "Unreal Engine IoStore / Pak",
                "license_boundary": "MIT (UAssetAPI / retoc / repak external CLI)",
                "default_executables": ["retoc", "repak", "UAssetAPI"],
            },
            "re_engine_mdf2": {
                "display_name": "RE Engine Material Definition (.mdf2)",
                "license_boundary": "MIT (built-in binary header inspector)",
                "default_executables": [],
            },
            "creation_engine": {
                "display_name": "Creation Engine Plugin/Archive (.esp/.esm/.esl/.ba2)",
                "license_boundary": "MIT (built-in TES4/BTDX header inspector)",
                "default_executables": [],
            },
        }
        if eng_key not in allowed_engines:
            raise ValueError(
                f"Unsupported engine '{engine}'. Allowed: {sorted(allowed_engines.keys())}"
            )
        if act_key not in ("inspect", "plan_patch"):
            raise ValueError(f"Unsupported action '{action}'. Allowed: ['inspect', 'plan_patch']")

        target = Path(target_path)
        if not target.exists():
            raise FileNotFoundError(f"Engine target_path not found: {target_path}")

        meta = allowed_engines[eng_key]

        if eng_key == "ue_iostore":
            detected_bin: str | None = None
            if executable_path:
                ep = Path(executable_path)
                detected_bin = str(ep.resolve()) if ep.exists() else None
            else:
                for cand in meta["default_executables"]:
                    found = shutil.which(cand)
                    if found:
                        detected_bin = found
                        break

            files = [target] if target.is_file() else sorted(p for p in target.rglob("*") if p.is_file())
            ue_exts = {".pak", ".utoc", ".ucas", ".uasset", ".uexp"}
            inspected: list[dict[str, Any]] = []
            for p in files:
                ext = p.suffix.lower()
                if ext not in ue_exts:
                    continue
                raw = p.read_bytes()
                valid_magic = False
                container_kind = ext.lstrip(".")
                if ext == ".utoc":
                    valid_magic = raw.startswith(b"-==--==--==--==-")
                elif ext == ".uasset" and len(raw) >= 4:
                    valid_magic = struct.unpack_from("<I", raw, 0)[0] == 0x9E2A83C1
                elif ext == ".pak":
                    tail = raw[-256:] if len(raw) >= 256 else raw
                    valid_magic = b"\xe1\x12\x6f\x5a" in tail
                elif ext in (".ucas", ".uexp"):
                    valid_magic = len(raw) > 0
                inspected.append(
                    {
                        "rel_path": p.name if target.is_file() else p.relative_to(target).as_posix(),
                        "kind": container_kind,
                        "byte_len": len(raw),
                        "valid_magic": valid_magic,
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    }
                )
            planned_cmd = (
                [detected_bin or "retoc", "to-zen", "--dry-run", str(target.resolve())]
                if act_key == "plan_patch"
                else None
            )
            return {
                "status": "ok",
                "engine": eng_key,
                "display_name": meta["display_name"],
                "license_boundary": meta["license_boundary"],
                "action": act_key,
                "read_only": True,
                "destructive": False,
                "target_path": str(target.resolve()),
                "executable_detected": detected_bin is not None,
                "executable_path": detected_bin,
                "asset_count": len(inspected),
                "assets": inspected,
                "planned_command": planned_cmd,
            }

        if eng_key == "re_engine_mdf2":
            files = [target] if target.is_file() else sorted(target.rglob("*.mdf2*"))
            materials: list[dict[str, Any]] = []
            for p in files:
                if not p.is_file():
                    continue
                raw = p.read_bytes()
                valid_magic = len(raw) >= 16 and raw[:4] == b"MDF\x00"
                version = struct.unpack_from("<H", raw, 4)[0] if valid_magic else None
                mat_count = struct.unpack_from("<H", raw, 6)[0] if valid_magic else None
                materials.append(
                    {
                        "rel_path": p.name if target.is_file() else p.relative_to(target).as_posix(),
                        "byte_len": len(raw),
                        "valid_magic": valid_magic,
                        "mdf_version": version,
                        "material_count": mat_count,
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    }
                )
            return {
                "status": "ok",
                "engine": eng_key,
                "display_name": meta["display_name"],
                "license_boundary": meta["license_boundary"],
                "action": act_key,
                "read_only": True,
                "destructive": False,
                "target_path": str(target.resolve()),
                "file_count": len(materials),
                "materials": materials,
                "dry_run_plan": (
                    {
                        "requires_human_confirm": True,
                        "notes": "Stage binary .mdf2 material property edits via tx_apply_patch.",
                    }
                    if act_key == "plan_patch"
                    else None
                ),
            }

        # creation_engine (.esp / .esm / .esl / .ba2)
        ce_exts = {".esp", ".esm", ".esl", ".ba2"}
        files = [target] if target.is_file() else sorted(p for p in target.rglob("*") if p.is_file())
        records: list[dict[str, Any]] = []
        for p in files:
            ext = p.suffix.lower()
            if ext not in ce_exts:
                continue
            raw = p.read_bytes()
            entry: dict[str, Any] = {
                "rel_path": p.name if target.is_file() else p.relative_to(target).as_posix(),
                "ext": ext,
                "byte_len": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
            if ext in (".esp", ".esm", ".esl"):
                valid = len(raw) >= 24 and raw[:4] == b"TES4"
                entry["valid_magic"] = valid
                if valid:
                    data_size, flags = struct.unpack_from("<II", raw, 4)
                    entry["header_data_size"] = data_size
                    entry["flags"] = flags
                    entry["is_master"] = bool(flags & 0x00000001)
                    entry["is_localized"] = bool(flags & 0x00000080)
                    entry["is_light_esl"] = bool(flags & 0x00000200)
            elif ext == ".ba2":
                valid = len(raw) >= 24 and raw[:4] == b"BTDX"
                entry["valid_magic"] = valid
                if valid:
                    version = struct.unpack_from("<I", raw, 4)[0]
                    arch_type = raw[8:12].decode("ascii", errors="replace")
                    file_count = struct.unpack_from("<I", raw, 12)[0]
                    entry["ba2_version"] = version
                    entry["archive_type"] = arch_type
                    entry["file_count"] = file_count
            records.append(entry)

        return {
            "status": "ok",
            "engine": eng_key,
            "display_name": meta["display_name"],
            "license_boundary": meta["license_boundary"],
            "action": act_key,
            "read_only": True,
            "destructive": False,
            "target_path": str(target.resolve()),
            "record_count": len(records),
            "records": records,
            "dry_run_plan": (
                {
                    "requires_human_confirm": True,
                    "notes": "Stage Creation Engine plugin/BA2 patch outputs via tx_apply_patch.",
                }
                if act_key == "plan_patch"
                else None
            ),
        }

    def verify_render_preview(
        position_buf: str,
        index_buf: str,
        pos_stride: int = 40,
        ib_stride: int | None = None,
        width: int = 128,
        height: int = 128,
        reference_position_buf: str | None = None,
        reference_index_buf: str | None = None,
        tx_id: str | None = None,
        max_mean_error: float = 0.05,
        max_peak_error: float = 0.25,
        prefer_flip_cli: bool = False,
        vlm_defect_notes: list[str] | None = None,
        fix_intent: str | None = None,
        baseline_position_buf: str | None = None,
        baseline_index_buf: str | None = None,
        min_change_mean_error: float = 0.005,
        min_change_peak_error: float = 0.10,
    ) -> dict[str, Any]:
        """Headless zero-GPU multi-view preview with an intent-aware before/after verdict.

        ``reference_*`` buffers are a known-good *target*. ``baseline_*`` buffers are the pre-fix
        state; when omitted and ``tx_id`` is given they are resolved from the tx snapshot. The pre-fix
        snapshot is never used as the target.
        """
        pos_p = Path(position_buf)
        ib_p = Path(index_buf)
        if not pos_p.exists():
            raise FileNotFoundError(f"position_buf not found: {position_buf}")
        if not ib_p.exists():
            raise FileNotFoundError(f"index_buf not found: {index_buf}")
        # Fail fast on a bad intent before rendering anything.
        if fix_intent is not None:
            resolve_fix_intent(fix_intent, has_reference=False, has_baseline=False)

        preview_id = f"prev_{uuid.uuid4().hex[:10]}"
        base_out = ctx.state_root / "sessions" / ctx.evidence.session_id / "previews" / preview_id

        ref_pos_p = Path(reference_position_buf) if reference_position_buf else None
        ref_ib_p = Path(reference_index_buf) if reference_index_buf else None
        if ref_pos_p is not None and not ref_pos_p.exists():
            raise FileNotFoundError(f"reference_position_buf not found: {reference_position_buf}")
        if ref_pos_p is not None and not (ref_ib_p and ref_ib_p.exists()):
            ref_ib_p = ib_p

        base_pos_p = Path(baseline_position_buf) if baseline_position_buf else None
        base_ib_p = Path(baseline_index_buf) if baseline_index_buf else None
        baseline_source = "explicit" if base_pos_p is not None else None
        if base_pos_p is not None and not base_pos_p.exists():
            raise FileNotFoundError(f"baseline_position_buf not found: {baseline_position_buf}")

        # Auto-resolve the PRE-FIX baseline (not the target!) from the tx snapshot.
        if tx_id and base_pos_p is None:
            tx_entry = _find_tx_entry(ctx.state_root, tx_id)
            if tx_entry and tx_entry.get("snapshot_dir") and tx_entry.get("mod_root"):
                snap_root = Path(tx_entry["snapshot_dir"])
                mod_root_p = Path(tx_entry["mod_root"]).resolve()
                try:
                    rel_pos = pos_p.resolve().relative_to(mod_root_p)
                    cand_snap = snap_root / rel_pos
                    # Files the tx did not touch have no snapshot: their pre-fix bytes equal the current ones.
                    base_pos_p = cand_snap if cand_snap.exists() else pos_p
                    baseline_source = "tx_snapshot" if cand_snap.exists() else "tx_untouched"
                except ValueError:
                    pass
                if base_pos_p is not None and base_ib_p is None:
                    try:
                        rel_ib = ib_p.resolve().relative_to(mod_root_p)
                        cand_ib = snap_root / rel_ib
                        if cand_ib.exists():
                            base_ib_p = cand_ib
                            if baseline_source == "tx_untouched":
                                baseline_source = "tx_snapshot"
                    except ValueError:
                        pass
        if base_pos_p is not None and not (base_ib_p and base_ib_p.exists()):
            base_ib_p = ib_p

        if ref_pos_p is None and base_pos_p is None:
            single = render_mesh_multiview(
                pos_p,
                ib_p,
                base_out / "single",
                pos_stride=pos_stride,
                ib_stride=ib_stride,
                width=width,
                height=height,
            )
            outcome = OUTCOME_FAIL if not single["geometry_healthy"] else OUTCOME_INCONCLUSIVE
            return {
                "preview_id": preview_id,
                "mode": "single_preview",
                "fix_intent": fix_intent,
                "render_outcome": outcome,
                "status": (
                    "candidate_geometry_unhealthy"
                    if outcome == OUTCOME_FAIL
                    else "awaiting_reference_or_baseline"
                ),
                "render_verified": False,
                **single,
            }

        render_kwargs: dict[str, Any] = {
            "pos_stride": pos_stride,
            "ib_stride": ib_stride,
            "width": width,
            "height": height,
        }
        ref_render: dict[str, Any] | None = None
        if ref_pos_p is not None:
            ref_render = render_mesh_multiview(
                ref_pos_p, ref_ib_p or ib_p, base_out / "reference", **render_kwargs
            )
            shared_cam: dict[str, Any] | None = {
                "center": tuple(ref_render["camera_bounds"]["center"]),
                "scale": ref_render["camera_bounds"]["scale"],
            }
        else:
            # Frame on the candidate so a broken baseline can't shrink the fixed mesh.
            shared_cam = None

        cand_render = render_mesh_multiview(
            pos_p, ib_p, base_out / "candidate", camera_bounds=shared_cam, **render_kwargs
        )
        if shared_cam is None:
            shared_cam = {
                "center": tuple(cand_render["camera_bounds"]["center"]),
                "scale": cand_render["camera_bounds"]["scale"],
            }

        base_render: dict[str, Any] | None = None
        baseline_identical = False
        if base_pos_p is not None:
            baseline_identical = _same_bytes(base_pos_p, pos_p) and _same_bytes(
                base_ib_p or ib_p, ib_p
            )
            base_render = render_mesh_multiview(
                base_pos_p,
                base_ib_p or ib_p,
                base_out / "baseline",
                camera_bounds=shared_cam,
                **render_kwargs,
            )

        def _imgs(render: dict[str, Any] | None) -> list[str] | None:
            if render is None:
                return None
            return [render["rendered_views"][v]["image_path"] for v in VIEW_NAMES]

        visual_diff = verify_visual_offline(
            tx_id=tx_id or preview_id,
            reference_images=_imgs(ref_render),
            baseline_images=_imgs(base_render),
            candidate_images=_imgs(cand_render),
            max_mean_error=max_mean_error,
            max_peak_error=max_peak_error,
            prefer_flip_cli=prefer_flip_cli,
            renderer_hint="modfix_builtin_software_multiview",
            vlm_defect_notes=vlm_defect_notes,
            fix_intent=fix_intent,
            min_change_mean_error=min_change_mean_error,
            min_change_peak_error=min_change_peak_error,
        )

        outcome = visual_diff["render_outcome"]
        status = visual_diff["status"]
        reason = visual_diff.get("reason", "")
        judged_intent = visual_diff.get("fix_intent")
        # The geometry-only preview cannot see INI/texture changes. If the judgment leaned on a baseline
        # whose buffers are byte-identical to the candidate, nothing this renderer can observe changed.
        relies_on_baseline = ref_render is None
        if baseline_identical and relies_on_baseline and judged_intent is not None:
            outcome = OUTCOME_INCONCLUSIVE
            status = "baseline_identical_to_candidate"
            reason = (
                "The pre-fix baseline buffers are byte-identical to the candidate (this tx did not "
                "touch them), so the geometry preview cannot observe this fix."
            )
        if not cand_render["geometry_healthy"]:
            outcome = OUTCOME_FAIL
            status = "candidate_geometry_unhealthy"
            reason = "Candidate mesh has NaN vertices, out-of-range indices or no valid triangles."

        return {
            "preview_id": preview_id,
            "mode": "before_after_diff",
            "fix_intent": judged_intent,
            "fix_intent_source": visual_diff.get("fix_intent_source"),
            "render_outcome": outcome,
            "status": status,
            "reason": reason,
            "render_verified": outcome == OUTCOME_PASS,
            "observed_scope": "geometry_only",
            "geometry_healthy": cand_render["geometry_healthy"],
            "baseline_source": baseline_source,
            "reference_render": ref_render,
            "baseline_render": base_render,
            "candidate_render": cand_render,
            "visual_diff": visual_diff,
        }

    def mod_build_visual_viewer(
        output_html: str,
        cases: list[dict[str, Any]],
        title: str = "ModFix 3D 渲染检视与修复对比工具",
        max_tex_size: int = 768,
    ) -> dict[str, Any]:
        """Build a standalone interactive WebGL2 3D inspection & Before/After comparison HTML viewer from Mod folder(s)."""
        assembled_cases: list[dict[str, Any]] = []
        for idx, spec in enumerate(cases):
            gid = str(spec.get("game_id") or "generic").lower()
            before_root = spec.get("before_root") or spec.get("mod_root")
            if not before_root:
                raise ValueError(f"Case #{idx} missing 'before_root' or 'mod_root'")
            before_sc = assemble_mod_scene(
                before_root,
                game_id=gid,
                rules_root=ctx.rules_root,
                max_tex_size=max_tex_size,
                base_model_root=spec.get("base_model_root"),
            )
            after_root = spec.get("after_root")
            after_sc = (
                assemble_mod_scene(
                    after_root,
                    game_id=gid,
                    rules_root=ctx.rules_root,
                    max_tex_size=max_tex_size,
                    base_model_root=spec.get("base_model_root"),
                )
                if after_root
                else None
            )
            assembled_cases.append(
                {
                    "id": str(spec.get("id") or f"case_{idx + 1}"),
                    "title": str(spec.get("title") or before_sc["mod_name"]),
                    "game_id": gid,
                    "summary": str(spec.get("summary") or ""),
                    "repair_action": str(spec.get("repair_action") or ("修复前后对比" if after_sc else "问题检视")),
                    "before": before_sc,
                    "after": after_sc,
                }
            )
        return generate_interactive_viewer_html(
            assembled_cases,
            output_html,
            title=title,
        )

    ctx.registry.register(
        ToolSpec(
            name="verify_static_gate",
            family=ToolFamily.VERIFY_EXT,
            description="Run post-patch CST roundtrip, balance, zero-error lint, ledger SHA-256, DDS integrity, and idempotency NO_OP verification (always leaves render_verified=false).",
            input_schema={
                "type": "object",
                "required": ["mod_root", "entry_ini", "tx_id", "game_id"],
                "properties": {
                    "mod_root": {"type": "string"},
                    "entry_ini": {"type": "string"},
                    "tx_id": {"type": "string"},
                    "game_id": {"type": "string"},
                    "recheck_operations": {"type": "array", "items": {"type": "string"}},
                    "gpu_vendor": {"type": "string", "default": "unknown"},
                },
            },
            destructive=False,
            handler=verify_static_gate,
            stage="P0",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="asset_extract_reference",
            family=ToolFamily.VERIFY_EXT,
            description="[P1] Read-only reference asset/skeleton/mip-hash extraction via local folder, UnityPy, AnimeStudio CLI, or CUE4Parse.",
            input_schema={
                "type": "object",
                "required": ["source_path"],
                "properties": {
                    "source_path": {"type": "string"},
                    "provider": {
                        "type": "string",
                        "enum": ["local_folder", "unitypy", "animestudio_cli", "cue4parse"],
                        "default": "local_folder",
                    },
                    "executable_path": {"type": "string"},
                    "filter_ext": {"type": "array", "items": {"type": "string"}},
                },
            },
            destructive=False,
            handler=asset_extract_reference,
            stage="P1",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="verify_visual_offline",
            family=ToolFamily.VERIFY_EXT,
            description="[P2] Intent-aware offline multi-view perceptual diff (NVlabs/flip CLI or built-in Rec.709). reference_images = known-good target, baseline_images = pre-fix renders; fix_intent (restore_to_reference | expected_change | no_visual_change) decides render_outcome pass/fail/inconclusive. render_verified=true only on pass.",
            input_schema={
                "type": "object",
                "required": ["tx_id"],
                "properties": {
                    "tx_id": {"type": "string"},
                    "reference_images": {"type": "array", "items": {"type": "string"}},
                    "candidate_images": {"type": "array", "items": {"type": "string"}},
                    "max_mean_error": {"type": "number", "default": 0.05},
                    "max_peak_error": {"type": "number", "default": 0.25},
                    "prefer_flip_cli": {"type": "boolean", "default": True},
                    "flip_exe": {"type": "string"},
                    "renderer_hint": {"type": "string", "default": "offline_multiview"},
                    "vlm_defect_notes": {"type": "array", "items": {"type": "string"}},
                    "fix_intent": {
                        "type": "string",
                        "enum": ["restore_to_reference", "expected_change", "no_visual_change"],
                    },
                    "baseline_images": {"type": "array", "items": {"type": "string"}},
                    "min_change_mean_error": {"type": "number", "default": 0.005},
                    "min_change_peak_error": {"type": "number", "default": 0.10},
                },
            },
            destructive=False,
            handler=verify_visual_offline,
            stage="P2",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="engine_patch_adapter",
            family=ToolFamily.VERIFY_EXT,
            description="[P2] Read-only cross-engine inspection and dry-run patch adapter for UE IoStore (UAssetAPI/retoc/repak), RE Engine .mdf2, and Creation Engine (.esp/.esm/.esl/.ba2).",
            input_schema={
                "type": "object",
                "required": ["engine", "target_path"],
                "properties": {
                    "engine": {
                        "type": "string",
                        "enum": ["ue_iostore", "re_engine_mdf2", "creation_engine"],
                    },
                    "target_path": {"type": "string"},
                    "action": {
                        "type": "string",
                        "enum": ["inspect", "plan_patch"],
                        "default": "inspect",
                    },
                    "executable_path": {"type": "string"},
                },
            },
            destructive=False,
            handler=engine_patch_adapter,
            stage="P2",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="verify_render_preview",
            family=ToolFamily.VERIFY_EXT,
            description="[P2] Headless zero-GPU software 3D multi-view renderer (Position.buf + .ib -> 4-view PNGs) with an intent-aware verdict. tx_id auto-resolves the PRE-FIX baseline from the tx snapshot (never the target); reference_* buffers are a known-good target. Set fix_intent so an appearance-changing fix is not judged against the broken pre-fix look. Geometry only.",
            input_schema={
                "type": "object",
                "required": ["position_buf", "index_buf"],
                "properties": {
                    "position_buf": {"type": "string"},
                    "index_buf": {"type": "string"},
                    "pos_stride": {"type": "integer", "default": 40},
                    "ib_stride": {"type": "integer"},
                    "width": {"type": "integer", "default": 128},
                    "height": {"type": "integer", "default": 128},
                    "reference_position_buf": {"type": "string"},
                    "reference_index_buf": {"type": "string"},
                    "tx_id": {"type": "string"},
                    "max_mean_error": {"type": "number", "default": 0.05},
                    "max_peak_error": {"type": "number", "default": 0.25},
                    "prefer_flip_cli": {"type": "boolean", "default": False},
                    "vlm_defect_notes": {"type": "array", "items": {"type": "string"}},
                    "fix_intent": {
                        "type": "string",
                        "enum": ["restore_to_reference", "expected_change", "no_visual_change"],
                    },
                    "baseline_position_buf": {"type": "string"},
                    "baseline_index_buf": {"type": "string"},
                    "min_change_mean_error": {"type": "number", "default": 0.005},
                    "min_change_peak_error": {"type": "number", "default": 0.10},
                },
            },
            destructive=False,
            handler=verify_render_preview,
            stage="P2",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="mod_build_visual_viewer",
            family=ToolFamily.VERIFY_EXT,
            description="Assemble multi-part 3D Mod meshes + decoded DDS textures into a standalone zero-CDN WebGL2 interactive inspector & Before/After repair comparison HTML viewer.",
            input_schema={
                "type": "object",
                "required": ["output_html", "cases"],
                "properties": {
                    "output_html": {"type": "string"},
                    "title": {"type": "string"},
                    "max_tex_size": {"type": "integer", "default": 768},
                    "cases": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "title": {"type": "string"},
                                "game_id": {"type": "string"},
                                "before_root": {"type": "string"},
                                "after_root": {"type": "string"},
                                "base_model_root": {"type": "string"},
                                "summary": {"type": "string"},
                                "repair_action": {"type": "string"},
                            },
                        },
                    },
                },
            },
            destructive=False,
            handler=mod_build_visual_viewer,
            stage="P1",
        )
    )

"""Family 5: Pure Dry-Run Patch Planners (NEVER mutate user mod files; NO regex rewriting of INI)."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import struct
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..blender_templates import (
    SUPPORTED_BLENDER_OPERATIONS,
    build_blender_profile,
    render_headless_script,
    verify_headless_script_safety,
)
from ..contracts import GameId, PatchOperation, PatchPlan, ToolFamily
from ..cst_engine import comment_out_line, rebuild_kv_line, render_cst_raw_lines
from ..dds_inspect import DXGI_NAME_TO_ID
from ..efmi_rules import MERGED_SKELETON_FIX_OP, plan_merged_skeleton_buffer_edits
from ..external_tools import discover_blender_installations, resolve_external_tool
from ..keybind_engine import (
    remap_report_unknowns,
    rewrite_doc_normalize_keybinds_vk,
    rewrite_doc_remap_keybinds,
)
from ..native_bridge import (
    EFMI_SHAPEKEY_BATCH_CONFIGS_BYTES,
    inspect_dds_bytes,
    parse_ini_cst,
)
from ..nrmm_guard import nrmm_idempotency_suffix, plan_restore_nrmm_overrule
from ..registry import ToolSpec
from ..shader_registry import (
    load_ignored_markers,
    load_shader_registry,
    parse_hotfix_op,
    plan_canonical_remap_for_mod,
    plan_known_hotfixes_for_mod,
)
from ..structure_audit import namespace_for_ini, plan_inject_namespace

if TYPE_CHECKING:
    from ..server import ModfixContext

# Lossless zero-recompression DX10 header-only sRGB <-> linear pairs
_LOSSLESS_SRGB_PAIRS: set[frozenset[str]] = {
    frozenset({"BC1_UNORM", "BC1_UNORM_SRGB"}),
    frozenset({"BC2_UNORM", "BC2_UNORM_SRGB"}),
    frozenset({"BC3_UNORM", "BC3_UNORM_SRGB"}),
    frozenset({"BC7_UNORM", "BC7_UNORM_SRGB"}),
    frozenset({"R8G8B8A8_UNORM", "R8G8B8A8_UNORM_SRGB"}),
}

_CHANNEL_INDEX: dict[str, int] = {"R": 0, "G": 1, "B": 2, "A": 3}


def _stage_binary_blob(ctx: ModfixContext, data: bytes) -> tuple[str, str]:
    """Persist binary patch output inside session-private staging (never touching user mod files)."""
    sha = hashlib.sha256(data).hexdigest()
    blob_dir = ctx.state_root / "sessions" / ctx.evidence.session_id / "staged_blobs"
    blob_dir.mkdir(parents=True, exist_ok=True)
    blob_path = blob_dir / f"{sha}.bin"
    if not blob_path.exists():
        blob_path.write_bytes(data)
    return str(blob_path), sha


def _load_game_rules(rules_root: Path, game_id: str) -> dict[str, Any]:
    p = rules_root / "games" / f"{game_id.lower()}.json"
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def _ib_bytes_per_index_patch(rinfo: dict[str, Any]) -> int:
    fmt = str(rinfo.get("format") or "").lower()
    if "r16" in fmt:
        return 2
    if "r32" in fmt:
        return 4
    stride = rinfo.get("stride")
    if isinstance(stride, int) and stride in (2, 4):
        return stride
    return 4


def _replace_shader_stage_filter_refs(code_part: str, old_fi: str, new_fi: str) -> tuple[str, int]:
    """Update shader stage comparisons like `vs == 203` or `ps != 203` inside CST control-flow/condition text."""
    pat = re.compile(
        rf"\b(vs|ps|cs|gs|hs|ds)(\s*(?:==|!=)\s*){re.escape(old_fi)}(?![0-9A-Za-z_.])",
        re.IGNORECASE,
    )
    return pat.subn(rf"\g<1>\g<2>{new_fi}", code_part)


_LEADING_INT_RE = re.compile(r"^(\s*)(\d+)(.*)$", re.DOTALL)


def _migrate_draw_ranges(
    doc: dict[str, Any],
    raw_out: list[str],
    migrated_by_line: dict[int, str],
    migration_meta: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Rewrite ``match_first_index`` / ``match_index_count`` in sections whose IB hash migrated.

    Uses the migration's IB ``part_map``. A section value the map does not cover is reported
    as unmapped and left unchanged, so the caller can ask a human to confirm.
    """
    lines = doc["lines"]
    rewritten = 0
    unmapped: list[dict[str, Any]] = []
    for sec in doc["sections"]:
        if sec.get("is_raw_shader_regex"):
            continue
        span = range(sec["start_line"] - 1, sec["end_line"])
        olds = [migrated_by_line[i] for i in span if i in migrated_by_line]
        maps = [
            migration_meta.get(o, {}).get("part_map")
            for o in olds
            if migration_meta.get(o, {}).get("part_map")
        ]
        if not maps:
            continue
        part_map = maps[0]
        fi_lines: list[tuple[int, int]] = []
        ic_lines: list[tuple[int, int]] = []
        for i in span:
            ln = lines[i]
            if ln["kind"] != "key_value":
                continue
            key_low = ln["key"].lower()
            if key_low not in ("match_first_index", "match_index_count"):
                continue
            m = _LEADING_INT_RE.match(ln["value"])
            if not m:
                continue
            (fi_lines if key_low == "match_first_index" else ic_lines).append((i, int(m.group(2))))
        row: dict[str, int] | None = None
        for i, val in fi_lines:
            row = next((r for r in part_map if r["old_first_index"] == val), None)
            if row is None:
                unmapped.append({"section": sec["name"], "key": "match_first_index", "value": val})
                continue
            if row["new_first_index"] != val:
                m = _LEADING_INT_RE.match(lines[i]["value"])
                assert m is not None
                raw_out[i] = rebuild_kv_line(
                    lines[i], new_value=f"{m.group(1)}{row['new_first_index']}{m.group(3)}"
                )
                rewritten += 1
        for i, val in ic_lines:
            cand = row
            if cand is None and not fi_lines:
                hits = [r for r in part_map if r["old_index_count"] == val]
                cand = hits[0] if len(hits) == 1 else None
            if cand is None or cand["old_index_count"] != val:
                unmapped.append({"section": sec["name"], "key": "match_index_count", "value": val})
                continue
            if cand["new_index_count"] != val:
                m = _LEADING_INT_RE.match(lines[i]["value"])
                assert m is not None
                raw_out[i] = rebuild_kv_line(
                    lines[i], new_value=f"{m.group(1)}{cand['new_index_count']}{m.group(3)}"
                )
                rewritten += 1
    return {"rewritten": rewritten, "unmapped": unmapped}

def _apply_cst_op(
    doc: dict[str, Any],
    op_name: str,
    *,
    hash_map: dict[str, str] | None = None,
    game_id: str = "generic",
    rules_root: Path | None = None,
    keybind_map: dict[str, str] | None = None,
    reserved_profile_path: str | None = None,
    filter_index_map: dict[str, str] | None = None,
    ini_dir: Path | None = None,
    companion_referenced_resources: list[str] | None = None,
    companion_resource_files: dict[str, dict[str, Any]] | None = None,
    migration_meta: dict[str, dict[str, Any]] | None = None,
    mod_verified: bool = False,
    report: dict[str, Any] | None = None,
) -> tuple[str, str | None]:
    """Apply a single structural CST rewrite returning (new_text, change_description | None)."""
    lines = doc["lines"]
    raw_out: list[str] = [ln["raw"] for ln in lines]
    changed = False
    desc: str | None = None

    if op_name == "fix_efmi_intel_rw":
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex"):
                continue
            if sec["name"].lower() != "resourcemergedskeletondatarw":
                continue
            s_idx = sec["start_line"] - 1
            e_idx = sec["end_line"]
            type_idx: int | None = None
            fmt_idx: int | None = None
            has_stride = False
            for i in range(s_idx, e_idx):
                ln = lines[i]
                if ln["kind"] != "key_value":
                    continue
                k_low = ln["key"].lower()
                v_low = ln["value"].strip().lower()
                if k_low == "type" and v_low == "rwbuffer":
                    type_idx = i
                elif k_low == "format" and v_low == "r32g32b32a32_float":
                    fmt_idx = i
                elif k_low == "stride":
                    has_stride = True
            if type_idx is not None:
                raw_out[type_idx] = rebuild_kv_line(lines[type_idx], new_value="RWStructuredBuffer")
                changed = True
                if fmt_idx is not None:
                    raw_out[fmt_idx] = rebuild_kv_line(
                        lines[fmt_idx], new_key="stride", new_value="16"
                    )
                elif not has_stride:
                    t_ln = lines[type_idx]
                    eol = t_ln.get("eol") or "\n"
                    indent = t_ln.get("indent", "")
                    sep = t_ln.get("sep") or " = "
                    raw_out[type_idx] = raw_out[type_idx] + f"{indent}stride{sep}16{eol}"
        if changed:
            desc = "Upgraded ResourceMergedSkeletonDataRW to RWStructuredBuffer stride=16 (EFMI ALPHA-13 Intel fix)"

    elif op_name == MERGED_SKELETON_FIX_OP:
        ms_rules = _load_game_rules(rules_root, "efmi") if rules_root is not None else None
        ms_edits, ms_desc = plan_merged_skeleton_buffer_edits(doc, ms_rules)
        for idx, new_raw in ms_edits.items():
            raw_out[idx] = new_raw
        if ms_edits:
            changed, desc = True, ms_desc

    elif op_name == "fix_gi_face_this":
        count = 0
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex") or sec.get("kind") != "texture_override":
                continue
            if "face" not in sec["name"].lower():
                continue
            for i in range(sec["start_line"] - 1, sec["end_line"]):
                ln = lines[i]
                if ln["kind"] != "key_value":
                    continue
                val_low = ln["value"].lower()
                if ln["key"].lower() == "ps-t0" and "face" in val_low and "diffuse" in val_low:
                    raw_out[i] = rebuild_kv_line(ln, new_key="this")
                    count += 1
        if count > 0:
            changed = True
            desc = f"Migrated {count} GI 6.1+ Face Diffuse override(s) from ps-t0= to this="

    elif op_name == "remove_face_orfix":
        removed = 0
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex"):
                continue
            if "face" not in sec["name"].lower():
                continue
            for i in range(sec["start_line"] - 1, sec["end_line"]):
                ln = lines[i]
                if ln["kind"] != "key_value":
                    continue
                if ln["key"].lower() in ("run", "post run", "pre run") and (
                    "commandlist\\global\\orfix\\" in ln["value"].lower()
                    or "orfix\\orfix" in ln["value"].lower()
                    or "orfix\\nnfix" in ln["value"].lower()
                ):
                    raw_out[i] = ""
                    removed += 1
        if removed > 0:
            changed = True
            desc = f"Removed {removed} invalid ORFix/NNFix call(s) inside Face section"

    elif op_name == "fix_gi_texfx_order":
        reordered = 0
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex") or sec.get("kind") != "texture_override":
                continue
            if "face" in sec["name"].lower():
                continue
            texfx_indices: list[int] = []
            orfix_indices: list[int] = []
            for i in range(sec["start_line"] - 1, sec["end_line"]):
                ln = lines[i]
                if ln["kind"] != "key_value":
                    continue
                if ln["key"].lower() in ("run", "post run", "pre run"):
                    v_low = ln["value"].lower()
                    if "texfx" in v_low:
                        texfx_indices.append(i)
                    elif "orfix" in v_low or "nnfix" in v_low:
                        orfix_indices.append(i)
            if texfx_indices and orfix_indices and min(texfx_indices) < max(orfix_indices):
                last_orfix = max(orfix_indices)
                moved_lines = []
                for idx in texfx_indices:
                    if idx < last_orfix:
                        moved_lines.append(raw_out[idx])
                        raw_out[idx] = ""
                        reordered += 1
                if moved_lines:
                    raw_out[last_orfix] = raw_out[last_orfix] + "".join(moved_lines)
        if reordered > 0:
            changed = True
            desc = f"Reordered {reordered} TexFx call(s) to execute after ORFix/NNFix"

    elif op_name == "fix_zzmi_slotfix_ref":
        fixed = 0
        for i, ln in enumerate(lines):
            if ln["kind"] != "key_value":
                continue
            k_low = ln["key"].lower()
            v_clean = ln["value"].strip()
            v_low = v_clean.lower()
            if (
                k_low.startswith("resource\\zzmi\\")
                and v_low.startswith("resource")
                and not v_low.startswith("ref ")
            ):
                raw_out[i] = rebuild_kv_line(ln, new_value=f"ref {v_clean}")
                fixed += 1
        if fixed > 0:
            changed = True
            desc = f"Added missing `ref` keyword to {fixed} ZZMI SlotFix assignment(s)"

    elif op_name == "fix_zzmi_remove_legacy_pst7":
        commented = 0
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex"):
                continue
            has_set = any(
                lines[i]["kind"] == "key_value"
                and lines[i]["key"].lower() in ("run", "post run", "pre run")
                and "commandlist\\zzmi\\settextures" in lines[i]["value"].lower()
                for i in range(sec["start_line"] - 1, sec["end_line"])
            )
            if not has_set:
                continue
            for i in range(sec["start_line"] - 1, sec["end_line"]):
                ln = lines[i]
                if ln["kind"] == "key_value" and ln["key"].lower() == "ps-t7":
                    raw_out[i] = comment_out_line(ln)
                    commented += 1
        if commented > 0:
            changed = True
            desc = f"Commented out {commented} legacy ps-t7 binding(s) conflicting with ZZMI SetTextures"

    elif op_name == "fix_srmi_3_2_position":
        commented_secs = 0
        migrated_active_val: str | None = None
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex") or sec.get("kind") != "texture_override":
                continue
            sec_low = sec["name"].lower()
            if "position" not in sec_low or "positioncs" in sec_low:
                continue
            s_idx = sec["start_line"] - 1
            e_idx = sec["end_line"]
            has_active = any(
                lines[i]["kind"] == "key_value" and lines[i]["key"].lower() in ("hash", "vb0")
                for i in range(s_idx, e_idx)
            )
            if not has_active:
                continue
            raw_out[s_idx] = comment_out_line(lines[s_idx])
            for i in range(s_idx + 1, e_idx):
                if (
                    lines[i]["kind"] == "key_value"
                    and lines[i]["key"].lower() == "$active"
                    and migrated_active_val is None
                ):
                    migrated_active_val = lines[i]["value"].strip() or "1"
                if lines[i]["kind"] in ("key_value", "control_flow"):
                    raw_out[i] = comment_out_line(lines[i])
            commented_secs += 1

        migrated_to_sec: str | None = None
        if migrated_active_val is not None:
            blend_or_ib_has_active = False
            blend_target: dict[str, Any] | None = None
            ib_target: dict[str, Any] | None = None
            blendcs_target: dict[str, Any] | None = None
            for sec in doc["sections"]:
                if sec.get("is_raw_shader_regex") or sec.get("kind") != "texture_override":
                    continue
                s_low = sec["name"].lower()
                is_blendcs = "blendcs" in s_low
                is_blend = "blend" in s_low and not is_blendcs
                is_ib = s_low.endswith("ib") or "ib" in s_low.split("_")
                if not (is_blend or is_ib or is_blendcs):
                    continue
                if any(
                    lines[i]["kind"] == "key_value" and lines[i]["key"].lower() == "$active"
                    for i in range(sec["start_line"] - 1, sec["end_line"])
                ):
                    blend_or_ib_has_active = True
                    break
                if is_blend and blend_target is None:
                    blend_target = sec
                elif is_ib and ib_target is None:
                    ib_target = sec
                elif is_blendcs and blendcs_target is None:
                    blendcs_target = sec
            target_sec = blend_target or ib_target or blendcs_target
            if not blend_or_ib_has_active and target_sec is not None:
                t_start = target_sec["start_line"] - 1
                t_end = target_sec["end_line"]
                insert_idx = t_start
                for i in range(t_start + 1, t_end):
                    if lines[i]["kind"] == "key_value" and lines[i]["key"].lower() == "hash":
                        insert_idx = i
                        break
                ref_ln = lines[insert_idx]
                eol = ref_ln.get("eol") or "\n"
                indent = ref_ln.get("indent", "") if ref_ln["kind"] == "key_value" else ""
                sep = ref_ln.get("sep") or " = "
                if not raw_out[insert_idx].endswith(("\n", "\r\n")):
                    raw_out[insert_idx] = raw_out[insert_idx] + eol
                raw_out[insert_idx] = raw_out[insert_idx] + f"{indent}$active{sep}{migrated_active_val}{eol}"
                migrated_to_sec = target_sec["name"]

        if commented_secs > 0:
            changed = True
            suffix = f" and migrated $active to [{migrated_to_sec}]" if migrated_to_sec else ""
            desc = (
                f"Commented out {commented_secs} legacy SRMI Position override section(s) "
                f"for HSR 3.2+ CS pipeline{suffix}"
            )

    elif op_name == "fix_srmi_3_2_cs_draw_type":
        fixed = 0
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex") or sec.get("kind") != "texture_override":
                continue
            s_low = sec["name"].lower()
            if "positioncs" not in s_low and "blendcs" not in s_low:
                continue
            s_idx = sec["start_line"] - 1
            e_idx = sec["end_line"]
            draw_type_indices = [
                i
                for i in range(s_idx, e_idx)
                if lines[i]["kind"] == "key_value" and lines[i]["key"].lower() == "draw_type"
            ]
            has_cf_draw_type = any(
                lines[i]["kind"] == "control_flow"
                and "draw_type" in lines[i]["raw"].lower()
                and (
                    "== 1" in lines[i]["raw"].replace(" ", "").replace("==", " == ")
                    or "== 8" in lines[i]["raw"].replace(" ", "").replace("==", " == ")
                )
                for i in range(s_idx, e_idx)
            )
            if draw_type_indices:
                for idx in draw_type_indices:
                    tok = lines[idx]["value"].split(";")[0].strip()
                    if tok not in ("1", "8"):
                        raw_out[idx] = rebuild_kv_line(lines[idx], new_value="1")
                        fixed += 1
            elif not has_cf_draw_type:
                insert_idx = s_idx
                for i in range(s_idx + 1, e_idx):
                    if lines[i]["kind"] == "key_value" and lines[i]["key"].lower() == "hash":
                        insert_idx = i
                        break
                ref_ln = lines[insert_idx]
                eol = ref_ln.get("eol") or "\n"
                indent = ref_ln.get("indent", "") if ref_ln["kind"] == "key_value" else ""
                sep = ref_ln.get("sep") or " = "
                if not raw_out[insert_idx].endswith(("\n", "\r\n")):
                    raw_out[insert_idx] = raw_out[insert_idx] + eol
                raw_out[insert_idx] = raw_out[insert_idx] + f"{indent}draw_type{sep}1{eol}"
                fixed += 1
        if fixed > 0:
            changed = True
            desc = f"Normalized draw_type=1 on {fixed} SRMI 3.2+ PositionCS/BlendCS section(s)"

    elif op_name == "fix_wwmi_v1_namespace":
        fixed = 0
        for i, ln in enumerate(lines):
            if ln["kind"] != "key_value":
                continue
            k = ln["key"]
            k_low = k.lower()
            v_clean = ln["value"].strip()
            v_low = v_clean.lower()
            if k_low in ("run", "post run", "pre run") and "commandlist\\wwmi\\" in v_low:
                idx = v_low.index("commandlist\\wwmi\\")
                new_val = v_clean[:idx] + "CommandList\\WWMIv1\\" + v_clean[idx + len("commandlist\\wwmi\\") :]
                raw_out[i] = rebuild_kv_line(ln, new_value=new_val)
                fixed += 1
            elif k_low.startswith("resource\\wwmi\\"):
                new_key = "Resource\\WWMIv1\\" + k[len("resource\\wwmi\\") :]
                raw_out[i] = rebuild_kv_line(ln, new_key=new_key)
                fixed += 1
        if fixed > 0:
            changed = True
            desc = f"Migrated {fixed} legacy WWMI namespace reference(s) to WWMIv1"

    elif op_name == "fix_wwmi_slot_ref":
        fixed = 0
        for i, ln in enumerate(lines):
            if ln["kind"] != "key_value":
                continue
            k_low = ln["key"].lower()
            v_clean = ln["value"].strip()
            v_low = v_clean.lower()
            if (
                k_low.startswith("resource\\wwmiv1\\")
                and v_low.startswith("resource")
                and not v_low.startswith("ref ")
            ):
                raw_out[i] = rebuild_kv_line(ln, new_value=f"ref {v_clean}")
                fixed += 1
        if fixed > 0:
            changed = True
            desc = f"Added missing `ref` keyword to {fixed} WWMIv1 slot assignment(s)"

    elif op_name == "fix_efmi_nvidia_config_bones":
        fixed = 0
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex"):
                continue
            if sec["name"].lower() != "resourceconfigwithbones":
                continue
            for i in range(sec["start_line"] - 1, sec["end_line"]):
                ln = lines[i]
                if (
                    ln["kind"] == "key_value"
                    and ln["key"].lower() == "type"
                    and ln["value"].strip().lower() != "rwbuffer"
                ):
                    raw_out[i] = rebuild_kv_line(ln, new_value="RWBuffer")
                    fixed += 1
        if fixed > 0:
            changed = True
            desc = "Normalized [ResourceConfigWithBones] type to RWBuffer for EFMI NVIDIA compatibility"

    elif op_name == "fix_efmi_remove_black_mod_fix":
        commented = 0
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex"):
                continue
            s_low = sec["name"].lower()
            s_idx = sec["start_line"] - 1
            e_idx = sec["end_line"]
            if "blackmodfix" in s_low or "black_mod_fix" in s_low or "efmi_black_fix" in s_low:
                raw_out[s_idx] = comment_out_line(lines[s_idx])
                for i in range(s_idx + 1, e_idx):
                    if lines[i]["kind"] in ("key_value", "control_flow"):
                        raw_out[i] = comment_out_line(lines[i])
                commented += 1
                continue
            for i in range(s_idx + 1, e_idx):
                ln = lines[i]
                if ln["kind"] == "key_value" and ln["key"].lower() in ("run", "post run", "pre run"):
                    v_low = ln["value"].lower()
                    if "blackmodfix" in v_low or "black_mod_fix" in v_low or "efmi_black_fix" in v_low:
                        raw_out[i] = comment_out_line(ln)
                        commented += 1
        if commented > 0:
            changed = True
            desc = f"Commented out {commented} obsolete EFMI 1.3 Black Mod Fix section/call(s)"

    elif op_name == "migrate_hashes":
        norm_map = {str(k).lower(): str(v).lower() for k, v in (hash_map or {}).items()}
        migrated = 0
        migrated_by_line: dict[int, str] = {}
        for i, ln in enumerate(lines):
            if ln["kind"] != "key_value":
                continue
            if ln["key"].lower() != "hash":
                continue
            cur_val = ln["value"].strip().lower()
            if cur_val in norm_map and norm_map[cur_val] != cur_val:
                raw_out[i] = rebuild_kv_line(ln, new_value=norm_map[cur_val])
                migrated += 1
                migrated_by_line[i] = cur_val
        if migrated > 0:
            changed = True
            desc = f"Migrated {migrated} outdated hash value(s) via lossless CST"
            norm_meta = {
                str(k).lower(): v for k, v in (migration_meta or {}).items() if isinstance(v, dict)
            }
            if norm_meta:
                ranges = _migrate_draw_ranges(doc, raw_out, migrated_by_line, norm_meta)
                if ranges["rewritten"]:
                    desc += f"; remapped {ranges['rewritten']} match_first_index/match_index_count value(s) via IB part_map"
                if ranges["unmapped"]:
                    desc += (
                        f"; {len(ranges['unmapped'])} draw-range value(s) not covered by the "
                        "IB part_map were left unchanged (human check required)"
                    )
                if report is not None:
                    report["draw_ranges"] = ranges
                auto = sorted(
                    old_h
                    for old_h in set(migrated_by_line.values())
                    if norm_meta.get(old_h, {}).get("source") == "auto_candidate"
                    and not norm_meta.get(old_h, {}).get("reviewed")
                )
                if auto:
                    desc += f"; {len(auto)} migration(s) are auto-proposed and unreviewed"
                    if report is not None:
                        report["auto_unreviewed"] = auto

    elif op_name == "normalize_keybinds_vk":
        return rewrite_doc_normalize_keybinds_vk(doc)

    elif op_name == "remap_keybinds":
        if rules_root is None:
            return render_cst_raw_lines(doc, raw_out), None
        return rewrite_doc_remap_keybinds(
            doc,
            game_id=game_id,
            rules_root=rules_root,
            keybind_map=keybind_map,
            reserved_profile_path=reserved_profile_path,
            mod_verified=mod_verified,
            report=report,
        )

    elif op_name == "clean_analyse_options":
        cleaned = 0
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex"):
                continue
            for i in range(sec["start_line"] - 1, sec["end_line"]):
                ln = lines[i]
                if ln["kind"] == "key_value" and ln["key"].lower() == "analyse_options":
                    raw_out[i] = comment_out_line(ln)
                    cleaned += 1
        if cleaned > 0:
            changed = True
            desc = f"Commented out {cleaned} residual analyse_options debug directive(s)"

    elif op_name == "prune_unused_missing_resources" and ini_dir is not None:
        syms = doc.get("symbols", {})
        ref_res: set[str] = set(companion_referenced_resources or [])
        for rref in syms.get("resources_referenced", []):
            rn = rref["name"].lower()
            ref_res.add(rn)
            if rref.get("is_namespaced"):
                ref_res.add(rn.split("\\")[-1])
        pruned = 0
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex") or sec.get("kind") != "resource":
                continue
            if sec["name"].lower() in ref_res:
                continue
            s_idx = sec["start_line"] - 1
            e_idx = sec["end_line"]
            missing_fname: str | None = None
            for i in range(s_idx + 1, e_idx):
                ln = lines[i]
                if ln["kind"] == "key_value" and ln["key"].lower() == "filename":
                    rel_f = ln["value"].strip().replace("\\", "/")
                    if rel_f and not (ini_dir / rel_f).exists():
                        missing_fname = rel_f
                        break
            if missing_fname is not None:
                raw_out[s_idx] = comment_out_line(lines[s_idx])
                for i in range(s_idx + 1, e_idx):
                    if lines[i]["kind"] in ("key_value", "control_flow"):
                        raw_out[i] = comment_out_line(lines[i])
                pruned += 1
        if pruned > 0:
            changed = True
            desc = f"Commented out {pruned} unused [Resource*] section(s) pointing to missing file(s)"

    elif op_name == "link_shader_filter_index" and filter_index_map:
        norm_fi = {str(k).strip().lower(): str(v).strip() for k, v in filter_index_map.items()}
        fi_transitions: dict[str, str] = {}
        sec_updates = 0
        ref_updates = 0
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex") or sec.get("kind") != "shader_override":
                continue
            s_idx = sec["start_line"] - 1
            e_idx = sec["end_line"]
            sec_hash: str | None = None
            fi_idx: int | None = None
            old_fi: str | None = None
            allow_idx: int | None = None
            allow_val: str | None = None
            for i in range(s_idx + 1, e_idx):
                ln = lines[i]
                if ln["kind"] != "key_value":
                    continue
                k_low = ln["key"].lower()
                v_nc = ln["value"].split(";", 1)[0].strip()
                if k_low == "hash" and v_nc:
                    sec_hash = v_nc.lower()
                elif k_low == "filter_index" and v_nc:
                    fi_idx = i
                    old_fi = v_nc
                elif k_low == "allow_duplicate_hash" and v_nc:
                    allow_idx = i
                    allow_val = v_nc.lower()
            if sec_hash and sec_hash in norm_fi and fi_idx is not None and old_fi is not None:
                target_fi = norm_fi[sec_hash]
                if old_fi != target_fi:
                    raw_out[fi_idx] = rebuild_kv_line(lines[fi_idx], new_value=target_fi)
                    fi_transitions[old_fi] = target_fi
                    sec_updates += 1
                if allow_idx is not None:
                    if allow_val != "overrule":
                        raw_out[allow_idx] = rebuild_kv_line(lines[allow_idx], new_value="overrule")
                        sec_updates += 1
                else:
                    ref_ln = lines[fi_idx]
                    eol = ref_ln.get("eol") or "\n"
                    indent = ref_ln.get("indent", "")
                    sep = ref_ln.get("sep") or " = "
                    if not raw_out[fi_idx].endswith(("\n", "\r\n")):
                        raw_out[fi_idx] = raw_out[fi_idx] + eol
                    raw_out[fi_idx] = raw_out[fi_idx] + f"{indent}allow_duplicate_hash{sep}overrule{eol}"
                    sec_updates += 1

        if fi_transitions:
            for sec in doc["sections"]:
                if sec.get("is_raw_shader_regex"):
                    continue
                for i in range(sec["start_line"] - 1, sec["end_line"]):
                    ln = lines[i]
                    if ln["kind"] == "control_flow":
                        raw = raw_out[i]
                        eol = ln.get("eol", "")
                        body = raw[: len(raw) - len(eol)] if eol and raw.endswith(eol) else raw
                        semi_idx = body.find(";")
                        code_part = body if semi_idx < 0 else body[:semi_idx]
                        tail_part = "" if semi_idx < 0 else body[semi_idx:]
                        new_code = code_part
                        for old_v, new_v in fi_transitions.items():
                            new_code, cnt = _replace_shader_stage_filter_refs(new_code, old_v, new_v)
                            ref_updates += cnt
                        if new_code != code_part:
                            raw_out[i] = f"{new_code}{tail_part}{eol}"
                    elif ln["kind"] == "key_value" and ln["key"].lower() == "condition":
                        val = ln["value"]
                        semi_idx = val.find(";")
                        code_part = val if semi_idx < 0 else val[:semi_idx]
                        tail_part = "" if semi_idx < 0 else val[semi_idx:]
                        new_code = code_part
                        for old_v, new_v in fi_transitions.items():
                            new_code, cnt = _replace_shader_stage_filter_refs(new_code, old_v, new_v)
                            ref_updates += cnt
                        if new_code != code_part:
                            raw_out[i] = rebuild_kv_line(ln, new_value=f"{new_code}{tail_part}")

        if sec_updates > 0 or ref_updates > 0:
            changed = True
            desc = (
                f"Linked {sec_updates} ShaderOverride filter_index/overrule directive(s) "
                f"and updated {ref_updates} stage filter reference(s)"
            )

    elif op_name == "fix_ib_drawindexed_clamp" and ini_dir is not None:
        syms = doc.get("symbols", {})
        res_files_map: dict[str, dict[str, Any]] = dict(companion_resource_files or {})
        for rkey, rmeta in syms.get("resource_files", {}).items():
            res_files_map[rkey] = {**rmeta, "ini_dir": str(ini_dir)}
        clamped = 0
        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex"):
                continue
            current_ib: str | None = None
            ib_stack: list[str | None] = []
            for i in range(sec["start_line"] - 1, sec["end_line"]):
                ln = lines[i]
                if ln["kind"] == "control_flow":
                    cf_low = ln["raw"].strip().lower()
                    if cf_low.startswith("if ") or cf_low == "if":
                        ib_stack.append(current_ib)
                    elif cf_low.startswith(("elif ", "else")):
                        if ib_stack:
                            current_ib = ib_stack[-1]
                    elif cf_low.startswith("endif") and ib_stack:
                        current_ib = ib_stack.pop()
                    continue
                if ln["kind"] != "key_value":
                    continue
                k_low = ln["key"].lower()
                val_full = ln["value"]
                semi_idx = val_full.find(";")
                val_nc = (val_full if semi_idx < 0 else val_full[:semi_idx]).strip()
                tail_comment = "" if semi_idx < 0 else val_full[semi_idx:]
                if k_low == "ib":
                    v_low = val_nc.lower()
                    if v_low.startswith("ref "):
                        v_low = v_low[4:].strip()
                    v_low = v_low.split("->", 1)[0].strip()
                    current_ib = v_low if (v_low.startswith("resource") and "\\" not in v_low) else None
                elif k_low in ("drawindexed", "drawindexedinstanced") and current_ib:
                    if not val_nc or val_nc.lower() == "auto" or "$" in val_nc:
                        continue
                    parts = [p.strip() for p in val_nc.split(",")]
                    try:
                        index_count = int(parts[0])
                        start_index = int(parts[1]) if (k_low == "drawindexed" and len(parts) >= 2) else (
                            int(parts[2]) if (k_low == "drawindexedinstanced" and len(parts) >= 3) else 0
                        )
                    except ValueError:
                        continue
                    rinfo = res_files_map.get(current_ib)
                    if rinfo and rinfo.get("filename"):
                        ib_path = Path(rinfo["ini_dir"]) / str(rinfo["filename"]).replace("\\", "/")
                        if ib_path.exists() and ib_path.is_file():
                            idx_bytes = _ib_bytes_per_index_patch(rinfo)
                            max_indices = ib_path.stat().st_size // idx_bytes
                            if 0 <= start_index < max_indices and start_index + index_count > max_indices:
                                clamped_count = max_indices - start_index
                                parts[0] = str(clamped_count)
                                new_val = ", ".join(parts)
                                if tail_comment:
                                    new_val = f"{new_val} {tail_comment}"
                                raw_out[i] = rebuild_kv_line(ln, new_value=new_val)
                                clamped += 1
        if clamped > 0:
            changed = True
            desc = f"Clamped {clamped} out-of-bounds IB draw call(s) to on-disk .ib index capacity"

    new_text = render_cst_raw_lines(doc, raw_out)
    return new_text, (desc if changed else None)


def register(ctx: ModfixContext) -> None:
    def patch_plan_ini(
        cst_handle: str,
        game_id: str,
        operations: list[str],
        hash_map: dict[str, str] | None = None,
        disable_rel_path: str | None = None,
        keybind_map: dict[str, str] | None = None,
        reserved_profile_path: str | None = None,
        filter_index_map: dict[str, str] | None = None,
        migration_meta: dict[str, dict[str, Any]] | None = None,
        mod_verified: bool = False,
    ) -> dict[str, Any]:
        if cst_handle not in ctx.cst_cache:
            raise KeyError(f"Unknown cst_handle: {cst_handle}")
        entry = ctx.cst_cache[cst_handle]
        mod_root = entry["mod_root"]
        rel_path = entry["entry_ini"]
        ini_dir = (Path(mod_root) / rel_path).parent
        original = entry["source"]
        updated = original
        applied_descs: list[str] = []
        plan_ops: list[PatchOperation] = []
        preconditions: dict[str, str] = {}
        requires_confirm = False
        plan_unknowns: list[str] = []
        extra_diffs: list[str] = []

        source_encoding = entry.get("source_encoding", "utf-8")
        orig_sha = entry.get("source_sha256") or hashlib.sha256(
            original.encode(source_encoding)
        ).hexdigest()
        preconditions[rel_path] = orig_sha

        for op_name in operations:
            if op_name == "disable_conflicting_mod":
                target_rel = disable_rel_path or rel_path
                t_path = Path(target_rel)
                if not t_path.name.upper().startswith("DISABLED"):
                    new_rel = (t_path.parent / f"DISABLED_{t_path.name}").as_posix()
                    target_full = Path(mod_root) / target_rel
                    if target_full.exists():
                        preconditions[target_rel] = hashlib.sha256(target_full.read_bytes()).hexdigest()
                    plan_ops.append(
                        PatchOperation(
                            op="rename_disable",
                            rel_path=target_rel,
                            rename_to=new_rel,
                            description=f"Non-destructively disable conflicting INI `{target_rel}` -> `{new_rel}`",
                            idempotent=True,
                        )
                    )
                    requires_confirm = True
                continue

            if op_name == "link_shader_filter_index" and not filter_index_map:
                # No caller map: remap against the authoritative registry (declaration + every
                # vs/ps ==/!= reference across the mod's INIs). overrule alone fixes nothing.
                reg = load_shader_registry(ctx.rules_root, game_id)
                if reg is not None:
                    rm = plan_canonical_remap_for_mod(
                        mod_root, rel_path, updated, reg, markers=load_ignored_markers(ctx.rules_root)
                    )
                    updated = rm["entry_new_text"]
                    if rm["entry_desc"]:
                        applied_descs.append(rm["entry_desc"])
                    for sop in rm["sibling_operations"]:
                        extra_diffs.append(sop["unified_diff"])
                        plan_ops.append(PatchOperation(**{k: v for k, v in sop.items() if k != "unified_diff"}))
                    preconditions.update(rm["sibling_preconditions"])
                    requires_confirm = requires_confirm or rm["requires_human_confirm"]
                    plan_unknowns.extend(rm.get("notes", []))
                continue
            if op_name == "inject_namespace":
                updated, ns_desc = plan_inject_namespace(
                    parse_ini_cst(updated), namespace_for_ini(mod_root, rel_path, game_id=game_id)
                )
                if ns_desc:
                    applied_descs.append(ns_desc)
                continue
            if op_name == "restore_nrmm_overrule":
                nrmm = plan_restore_nrmm_overrule(updated, Path(mod_root) / rel_path, mod_root=mod_root)
                updated = nrmm["new_text"]
                if nrmm["description"]:
                    applied_descs.append(nrmm["description"])
                preconditions.update(nrmm["extra_preconditions"])
                plan_unknowns.extend(nrmm["notes"])
                requires_confirm = requires_confirm or nrmm["requires_human_confirm"]
                continue
            is_hotfix, hotfix_id = parse_hotfix_op(op_name)
            if is_hotfix:
                reg = load_shader_registry(ctx.rules_root, game_id)
                if reg is not None:
                    updated, hf_descs, _rows = plan_known_hotfixes_for_mod(
                        mod_root,
                        rel_path,
                        updated,
                        reg,
                        hotfix_id=hotfix_id,
                        markers=load_ignored_markers(ctx.rules_root),
                    )
                    applied_descs.extend(hf_descs)
                continue

            cur_doc = parse_ini_cst(updated)
            op_report: dict[str, Any] = {}
            updated, desc = _apply_cst_op(
                cur_doc,
                op_name,
                hash_map=hash_map,
                migration_meta=migration_meta,
                report=op_report,
                game_id=game_id,
                rules_root=ctx.rules_root,
                keybind_map=keybind_map,
                reserved_profile_path=reserved_profile_path,
                filter_index_map=filter_index_map,
                ini_dir=ini_dir,
                companion_referenced_resources=entry.get("companion_referenced_resources"),
                companion_resource_files=entry.get("companion_resource_files"),
                mod_verified=mod_verified,
            )
            plan_unknowns.extend(remap_report_unknowns(op_report))
            if desc:
                applied_descs.append(desc)
                if op_name == "fix_ib_drawindexed_clamp":
                    requires_confirm = True
            if op_report.get("draw_ranges", {}).get("unmapped"):
                # The hash moved but a sub-mesh draw range could not be remapped: applying the
                # plan blind could bind the override to the wrong part of the new mesh.
                requires_confirm = True

        plan_id = f"plan_{uuid.uuid4().hex[:10]}"
        sig_payload: dict[str, Any] = {
            "h": hash_map or {},
            "k": keybind_map or {},
            "f": filter_index_map or {},
        }
        part_maps = {
            str(k).lower(): v.get("part_map")
            for k, v in (migration_meta or {}).items()
            if isinstance(v, dict) and v.get("part_map")
        }
        if part_maps:
            # Only part maps change the rewritten text; keep keys stable for callers without them.
            sig_payload["m"] = part_maps
        if mod_verified:
            # Verified and unverified remap plans rewrite different text: keep their keys apart.
            sig_payload["v"] = True
        map_sig = (
            hashlib.sha256(json.dumps(sig_payload, sort_keys=True).encode("utf-8")).hexdigest()[:8]
            if (hash_map or keybind_map or filter_index_map or part_maps or mod_verified)
            else ""
        )
        idem_key = f"ini:{game_id}:{'+'.join(sorted(operations))}:{rel_path}:{map_sig}"
        idem_key += nrmm_idempotency_suffix(operations, orig_sha, Path(mod_root) / rel_path)

        diff = ""
        if updated != original:
            diff = "".join(
                difflib.unified_diff(
                    original.splitlines(keepends=True),
                    updated.splitlines(keepends=True),
                    fromfile=f"a/{rel_path}",
                    tofile=f"b/{rel_path}",
                )
            )
            plan_ops.insert(
                0,
                PatchOperation(
                    op="replace_cst_utf8",
                    rel_path=rel_path,
                    description="; ".join(applied_descs),
                    idempotent=True,
                    new_content_utf8=updated,
                    text_encoding=source_encoding,
                ),
            )

        diff += "".join(extra_diffs)
        status = "ready" if plan_ops else "no_op"
        plan = PatchPlan(
            plan_id=plan_id,
            mod_root=mod_root,
            game_id=GameId(game_id),
            status=status,
            idempotency_key=idem_key,
            precondition_hashes=preconditions,
            operations=plan_ops,
            unified_diff=diff,
            requires_human_confirm=requires_confirm,
            unknowns=plan_unknowns,
        )
        dumped = plan.model_dump(mode="json")
        ctx.plan_cache[plan_id] = dumped
        return dumped

    def patch_plan_texture(
        mod_root: str,
        rel_path: str,
        game_id: str,
        action: str = "fix_dx10_srgb_header",
        target_format: str | None = None,
        flip_normal_green: bool = False,
        already_flipped_flag: bool = False,
        execute_in_staging: bool = False,
        texconv_exe: str | None = None,
    ) -> dict[str, Any]:
        root_p = Path(mod_root).resolve()
        full = root_p / rel_path
        if not full.exists():
            raise FileNotFoundError(f"Texture file not found: {full}")

        raw = full.read_bytes()
        orig_sha = hashlib.sha256(raw).hexdigest()
        rules = _load_game_rules(ctx.rules_root, game_id)
        contract = rules.get("texture_color_space_contract", {})
        info = inspect_dds_bytes(raw, filename=full.name, color_space_contract=contract)
        plan_id = f"plan_{uuid.uuid4().hex[:10]}"

        if action == "plan_texconv_reencode":
            if flip_normal_green and already_flipped_flag:
                plan = PatchPlan(
                    plan_id=plan_id,
                    mod_root=str(root_p),
                    game_id=GameId(game_id),
                    status="no_op",
                    idempotency_key=f"tex:normal_flip:{rel_path}:already_flipped",
                    precondition_hashes={rel_path: orig_sha},
                    operations=[],
                    blast_radius="single_texture",
                    unknowns=["normal_handedness_flipped guard prevented double green-channel flip"],
                )
                dumped = plan.model_dump(mode="json")
                ctx.plan_cache[plan_id] = dumped
                return dumped

            desired = target_format or (
                contract.get(info.get("inferred_role") or "", "BC7_UNORM_SRGB")
            )
            texconv_bin = resolve_external_tool(
                "texconv",
                explicit_path=texconv_exe,
                state_root=ctx.state_root,
                repo_root=ctx.rules_root.parent,
            )
            staging_root = ctx.state_root / "sessions" / ctx.evidence.session_id / "staged_blobs"
            cli_args = [
                texconv_bin or "texconv",
                "-f",
                desired,
                "-m",
                "0",
                "-y",
                "-o",
                str(staging_root),
            ]
            if "SRGB" in desired.upper():
                cli_args.append("-srgb")
            cli_args.append(str(full))

            if execute_in_staging and texconv_bin and Path(texconv_bin).exists():
                import subprocess
                import tempfile

                staging_root.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=str(staging_root)) as work_dir:
                    run_cmd = [texconv_bin, "-f", desired, "-m", "0", "-y", "-o", work_dir]
                    if "SRGB" in desired.upper():
                        run_cmd.append("-srgb")
                    run_cmd.append(str(full))
                    proc = subprocess.run(
                        run_cmd, capture_output=True, text=True, timeout=60, check=False
                    )
                    out_dds = Path(work_dir) / full.name
                    if proc.returncode == 0 and out_dds.exists():
                        out_bytes = out_dds.read_bytes()
                        blob_path, blob_sha = _stage_binary_blob(ctx, out_bytes)
                        plan = PatchPlan(
                            plan_id=plan_id,
                            mod_root=str(root_p),
                            game_id=GameId(game_id),
                            status="ready",
                            idempotency_key=f"tex:texconv:{rel_path}:{desired}:{orig_sha[:12]}",
                            precondition_hashes={rel_path: orig_sha},
                            operations=[
                                PatchOperation(
                                    op="replace_staged_blob",
                                    rel_path=rel_path,
                                    description=(
                                        f"Staged texconv re-encode to {desired} "
                                        "(original file untouched)"
                                    ),
                                    idempotent=True,
                                    staged_blob_path=blob_path,
                                    staged_blob_sha256=blob_sha,
                                    binary_summary={
                                        "target_format": desired,
                                        "byte_len": len(out_bytes),
                                        "flip_normal_green": flip_normal_green,
                                    },
                                )
                            ],
                            blast_radius="single_texture",
                            requires_human_confirm=True,
                        )
                        dumped = plan.model_dump(mode="json")
                        ctx.plan_cache[plan_id] = dumped
                        return dumped

            return {
                "plan_id": plan_id,
                "mod_root": str(root_p),
                "game_id": game_id,
                "status": "external_tool_plan",
                "requires_human_confirm": True,
                "texconv_detected": texconv_bin is not None,
                "texconv_path": texconv_bin,
                "planned_command": cli_args,
                "flip_normal_green": flip_normal_green,
                "source_inspection": info,
            }

        if action == "fix_dx10_srgb_header":
            role = info.get("inferred_role")
            desired = (target_format or (contract.get(role) if role else None) or "").upper()
            cur_fmt = str(info.get("dxgi_format_name", "")).upper()

            if not info.get("valid_magic") or info.get("header_kind") != "dx10":
                plan = PatchPlan(
                    plan_id=plan_id,
                    mod_root=str(root_p),
                    game_id=GameId(game_id),
                    status="blocked",
                    idempotency_key=f"tex:dx10_srgb:{rel_path}:{desired}",
                    precondition_hashes={rel_path: orig_sha},
                    blast_radius="single_texture",
                    requires_human_confirm=True,
                    unknowns=["Source DDS is not DX10; use plan_texconv_reencode for DX9->DX10 conversion."],
                )
                dumped = plan.model_dump(mode="json")
                ctx.plan_cache[plan_id] = dumped
                return dumped

            if not desired or desired == cur_fmt:
                plan = PatchPlan(
                    plan_id=plan_id,
                    mod_root=str(root_p),
                    game_id=GameId(game_id),
                    status="no_op",
                    idempotency_key=f"tex:dx10_srgb:{rel_path}:{desired or cur_fmt}",
                    precondition_hashes={rel_path: orig_sha},
                    blast_radius="single_texture",
                )
                dumped = plan.model_dump(mode="json")
                ctx.plan_cache[plan_id] = dumped
                return dumped

            if frozenset({cur_fmt, desired}) not in _LOSSLESS_SRGB_PAIRS or desired not in DXGI_NAME_TO_ID:
                plan = PatchPlan(
                    plan_id=plan_id,
                    mod_root=str(root_p),
                    game_id=GameId(game_id),
                    status="blocked",
                    idempotency_key=f"tex:dx10_srgb:{rel_path}:{desired}",
                    precondition_hashes={rel_path: orig_sha},
                    blast_radius="single_texture",
                    requires_human_confirm=True,
                    unknowns=[
                        f"Cannot header-patch {cur_fmt} -> {desired} losslessly; requires texconv re-encode."
                    ],
                )
                dumped = plan.model_dump(mode="json")
                ctx.plan_cache[plan_id] = dumped
                return dumped

            patched = bytearray(raw)
            struct.pack_into("<I", patched, 128, DXGI_NAME_TO_ID[desired])
            blob_path, blob_sha = _stage_binary_blob(ctx, bytes(patched))
            plan = PatchPlan(
                plan_id=plan_id,
                mod_root=str(root_p),
                game_id=GameId(game_id),
                status="ready",
                idempotency_key=f"tex:dx10_srgb:{rel_path}:{desired}:{orig_sha[:12]}",
                precondition_hashes={rel_path: orig_sha},
                operations=[
                    PatchOperation(
                        op="replace_staged_blob",
                        rel_path=rel_path,
                        description=f"Patch DX10 DXGI_FORMAT header {cur_fmt} -> {desired} (zero-recompression)",
                        idempotent=True,
                        staged_blob_path=blob_path,
                        staged_blob_sha256=blob_sha,
                        binary_summary={
                            "before_format": cur_fmt,
                            "after_format": desired,
                            "byte_len": len(patched),
                        },
                    )
                ],
                blast_radius="single_texture",
                requires_human_confirm=False,
            )
            dumped = plan.model_dump(mode="json")
            ctx.plan_cache[plan_id] = dumped
            return dumped

        raise ValueError(f"Unsupported patch_plan_texture action: {action}")

    def patch_plan_buffer(
        mod_root: str,
        rel_path: str,
        game_id: str,
        action: str,
        stride: int,
        vg_map: dict[str, int] | None = None,
        color_channel: str | None = None,
        color_value: int | None = None,
        color_offset: int = 0,
        new_batch_start: int | None = None,
        target_stride: int | None = None,
        stride_layout: list[dict[str, int]] | None = None,
        agremap_mapping_file: str | None = None,
    ) -> dict[str, Any]:
        root_p = Path(mod_root).resolve()
        full = root_p / rel_path
        if not full.exists():
            raise FileNotFoundError(f"Buffer file not found: {full}")

        raw = full.read_bytes()
        orig_sha = hashlib.sha256(raw).hexdigest()
        plan_id = f"plan_{uuid.uuid4().hex[:10]}"

        if stride <= 0 or len(raw) % stride != 0:
            raise ValueError(f"Buffer size {len(raw)} is not aligned to stride {stride}")

        patched = bytearray(raw)
        summary: dict[str, Any] = {}
        desc = ""
        idem_suffix = ""
        is_idempotent = False

        if action == "vg_remap":
            int_map = {int(k): int(v) for k, v in (vg_map or {}).items()}
            if not int_map:
                raise ValueError("vg_remap requires non-empty vg_map")
            count = len(raw) // stride
            remapped_slots = 0
            if stride >= 32:
                for i in range(count):
                    off = i * stride + 16
                    indices = struct.unpack_from("<4I", raw, off)
                    new_indices = tuple(int_map.get(v, v) for v in indices)
                    if new_indices != indices:
                        struct.pack_into("<4I", patched, off, *new_indices)
                        remapped_slots += sum(1 for a, b in zip(indices, new_indices) if a != b)
            elif stride == 16:
                for i in range(count):
                    off = i * 16 + 8
                    indices = struct.unpack_from("<4H", raw, off)
                    new_indices = tuple(int_map.get(v, v) for v in indices)
                    if new_indices != indices:
                        struct.pack_into("<4H", patched, off, *new_indices)
                        remapped_slots += sum(1 for a, b in zip(indices, new_indices) if a != b)
            elif stride == 8:
                for i in range(count):
                    off = i * 8 + 4
                    indices = struct.unpack_from("<4B", raw, off)
                    new_indices = tuple(int_map.get(v, v) for v in indices)
                    if new_indices != indices:
                        struct.pack_into("<4B", patched, off, *new_indices)
                        remapped_slots += sum(1 for a, b in zip(indices, new_indices) if a != b)
            else:
                raise ValueError(f"Unsupported Blend.buf stride for vg_remap: {stride}")

            map_hash = hashlib.sha256(
                json.dumps(sorted(int_map.items())).encode("utf-8")
            ).hexdigest()[:12]
            idem_suffix = f"vg_remap:{map_hash}"
            desc = f"Single-pass Vertex Group remap across {remapped_slots} slot(s) ({len(int_map)} rule(s))"
            summary = {
                "vertex_count": count,
                "remapped_slots": remapped_slots,
                "mapping_count": len(int_map),
            }
            is_idempotent = False

        elif action == "set_vertex_color_channel":
            ch_key = (color_channel or "").upper()
            if ch_key not in _CHANNEL_INDEX:
                raise ValueError("color_channel must be one of R, G, B, A")
            if color_value is None or not (0 <= color_value <= 255):
                raise ValueError("color_value must be an integer in 0..255")
            ch_off = color_offset + _CHANNEL_INDEX[ch_key]
            if ch_off >= stride:
                raise ValueError("color_offset + channel exceeds stride")
            count = len(raw) // stride
            changed_verts = 0
            for i in range(count):
                pos = i * stride + ch_off
                if patched[pos] != color_value:
                    patched[pos] = color_value
                    changed_verts += 1
            idem_suffix = f"vcolor:{ch_key}={color_value}:off{color_offset}"
            desc = f"Set vertex color channel {ch_key}={color_value} on {changed_verts} vertex(es)"
            summary = {
                "vertex_count": count,
                "changed_vertices": changed_verts,
                "channel": ch_key,
                "value": color_value,
            }
            is_idempotent = True

        elif action == "fix_efmi_shapekey_batch_start":
            if len(raw) != EFMI_SHAPEKEY_BATCH_CONFIGS_BYTES:
                raise ValueError(
                    f"ShapeKeyBatchConfigs.buf must be exactly {EFMI_SHAPEKEY_BATCH_CONFIGS_BYTES} bytes, got {len(raw)}"
                )
            if new_batch_start is None or new_batch_start < 0:
                raise ValueError("new_batch_start must be a non-negative integer")
            old_val = struct.unpack_from("<I", raw, 32)[0]
            if old_val != new_batch_start:
                struct.pack_into("<I", patched, 32, new_batch_start)
            idem_suffix = f"efmi_sk_batch_start:{new_batch_start}"
            desc = f"Updated EFMI ShapeKeyBatchConfigs.buf batchStart {old_val} -> {new_batch_start}"
            summary = {"old_batch_start": old_val, "new_batch_start": new_batch_start}
            is_idempotent = True

        elif action == "reorder_stride":
            if not target_stride or target_stride <= 0:
                raise ValueError("reorder_stride requires positive target_stride")
            if not stride_layout:
                raise ValueError(
                    "reorder_stride requires stride_layout list of {src_offset, dst_offset, size}"
                )
            count = len(raw) // stride
            out_buf = bytearray(count * target_stride)
            for r in stride_layout:
                src_off = int(r["src_offset"])
                dst_off = int(r["dst_offset"])
                size = int(r["size"])
                if (
                    src_off < 0
                    or dst_off < 0
                    or size <= 0
                    or src_off + size > stride
                    or dst_off + size > target_stride
                ):
                    raise ValueError(f"Invalid stride_layout slice: {r}")
            for i in range(count):
                s_base = i * stride
                d_base = i * target_stride
                for r in stride_layout:
                    src_off = int(r["src_offset"])
                    dst_off = int(r["dst_offset"])
                    size = int(r["size"])
                    out_buf[d_base + dst_off : d_base + dst_off + size] = raw[
                        s_base + src_off : s_base + src_off + size
                    ]
            patched = out_buf
            layout_sig = hashlib.sha256(
                json.dumps(stride_layout, sort_keys=True).encode("utf-8")
            ).hexdigest()[:10]
            idem_suffix = f"reorder:{stride}->{target_stride}:{layout_sig}"
            desc = (
                f"Reordered vertex buffer stride {stride} -> {target_stride} "
                f"across {count} vertex(es)"
            )
            summary = {
                "vertex_count": count,
                "old_stride": stride,
                "new_stride": target_stride,
                "slice_count": len(stride_layout),
            }
            is_idempotent = False

        elif action == "agremap_vg_remap":
            # Apache-2.0 Anime-Game-Remap (AGRemap) declarative JSON mapping interop
            if not agremap_mapping_file:
                raise ValueError(
                    "agremap_vg_remap requires agremap_mapping_file (Apache-2.0 AGRemap JSON)"
                )
            map_path = Path(agremap_mapping_file)
            if not map_path.exists():
                raise FileNotFoundError(f"AGRemap mapping file not found: {agremap_mapping_file}")
            raw_map = json.loads(map_path.read_text(encoding="utf-8"))
            vg_entries = raw_map.get("vg_remap", raw_map)
            int_map = {int(k): int(v) for k, v in vg_entries.items()}
            if not int_map:
                raise ValueError("AGRemap mapping contains no vertex group rules")
            count = len(raw) // stride
            remapped_slots = 0
            if stride >= 32:
                for i in range(count):
                    off = i * stride + 16
                    indices = struct.unpack_from("<4I", raw, off)
                    new_indices = tuple(int_map.get(v, v) for v in indices)
                    if new_indices != indices:
                        struct.pack_into("<4I", patched, off, *new_indices)
                        remapped_slots += sum(1 for a, b in zip(indices, new_indices) if a != b)
            elif stride == 16:
                for i in range(count):
                    off = i * 16 + 8
                    indices = struct.unpack_from("<4H", raw, off)
                    new_indices = tuple(int_map.get(v, v) for v in indices)
                    if new_indices != indices:
                        struct.pack_into("<4H", patched, off, *new_indices)
                        remapped_slots += sum(1 for a, b in zip(indices, new_indices) if a != b)
            elif stride == 8:
                for i in range(count):
                    off = i * 8 + 4
                    indices = struct.unpack_from("<4B", raw, off)
                    new_indices = tuple(int_map.get(v, v) for v in indices)
                    if new_indices != indices:
                        struct.pack_into("<4B", patched, off, *new_indices)
                        remapped_slots += sum(1 for a, b in zip(indices, new_indices) if a != b)
            else:
                raise ValueError(f"Unsupported Blend.buf stride for agremap_vg_remap: {stride}")
            map_hash = hashlib.sha256(
                json.dumps(sorted(int_map.items())).encode("utf-8")
            ).hexdigest()[:12]
            idem_suffix = f"agremap:{map_hash}"
            desc = f"AGRemap (Apache-2.0) single-pass VG remap across {remapped_slots} slot(s)"
            summary = {
                "vertex_count": count,
                "remapped_slots": remapped_slots,
                "mapping_count": len(int_map),
                "license_boundary": "Apache-2.0",
                "source_file": map_path.name,
            }
            is_idempotent = False

        else:
            raise ValueError(f"Unsupported patch_plan_buffer action: {action}")

        idem_key = f"buf:{game_id}:{rel_path}:{idem_suffix}"
        if bytes(patched) == raw:
            plan = PatchPlan(
                plan_id=plan_id,
                mod_root=str(root_p),
                game_id=GameId(game_id),
                status="no_op",
                idempotency_key=idem_key,
                precondition_hashes={rel_path: orig_sha},
                blast_radius="single_buffer",
                requires_human_confirm=False,
            )
        else:
            blob_path, blob_sha = _stage_binary_blob(ctx, bytes(patched))
            plan = PatchPlan(
                plan_id=plan_id,
                mod_root=str(root_p),
                game_id=GameId(game_id),
                status="ready",
                idempotency_key=idem_key,
                precondition_hashes={rel_path: orig_sha},
                operations=[
                    PatchOperation(
                        op="replace_staged_blob",
                        rel_path=rel_path,
                        description=desc,
                        idempotent=is_idempotent,
                        staged_blob_path=blob_path,
                        staged_blob_sha256=blob_sha,
                        binary_summary=summary,
                    )
                ],
                blast_radius="single_buffer",
                requires_human_confirm=True,
            )

        dumped = plan.model_dump(mode="json")
        ctx.plan_cache[plan_id] = dumped
        return dumped

    def patch_plan_mesh_blender(
        mod_root: str,
        game_id: str,
        operation: str = "reexport_validate",
        blender_exe: str | None = None,
        blender_version: str | None = None,
        input_mesh_rel: str | None = None,
        max_influences: int | None = None,
        outline_value: int | None = None,
    ) -> dict[str, Any]:
        root_p = Path(mod_root).resolve()
        rules = _load_game_rules(ctx.rules_root, game_id)
        profile = build_blender_profile(
            game_id=game_id,
            game_rules=rules,
            blender_version=blender_version,
            max_influences_override=max_influences,
        )
        disc = discover_blender_installations(
            state_root=ctx.state_root,
            repo_root=ctx.rules_root.parent,
            disallowed_versions=profile["disallowed_versions"],
        )
        detected = resolve_external_tool(
            "blender",
            explicit_path=blender_exe,
            state_root=ctx.state_root,
            repo_root=ctx.rules_root.parent,
        )
        if not blender_exe and disc["selected"] is not None:
            detected = disc["selected"]["path"]
            if blender_version is None and disc["selected"]["version"] != "unknown":
                profile = build_blender_profile(
                    game_id=game_id,
                    game_rules=rules,
                    blender_version=disc["selected"]["version"],
                    max_influences_override=max_influences,
                )
        plan_id = f"plan_{uuid.uuid4().hex[:10]}"
        constraints = [
            "Always run Blender via isolated subprocess with `-b --factory-startup --python-exit-code 1 --python <script>`.",
            "Never use `bpy.app.timers`, modal operators, or blocking `input()` under headless `-b` (known deadlock hazard).",
        ]

        if profile["blocked"]:
            return {
                "plan_id": plan_id,
                "status": "blocked_disallowed_blender_version",
                "mod_root": str(root_p),
                "game_id": game_id,
                "operation": operation,
                "blender_detected": detected is not None,
                "blender_path": detected,
                "disallowed_versions": profile["disallowed_versions"],
                "blender_profile": profile,
                "staged_script_path": None,
                "staged_script_sha256": None,
                "script_ast_verified": False,
                "timers_free_verified": False,
                "planned_command": None,
                "headless_constraints": constraints,
                "requires_human_confirm": True,
            }

        script_src = render_headless_script(
            operation=operation,
            profile=profile,
            outline_value=outline_value,
        )
        safe_ok, safety_issues = verify_headless_script_safety(script_src)
        if not safe_ok:
            raise ValueError(f"Generated Blender script failed headless safety check: {safety_issues}")

        script_bytes = script_src.encode("utf-8")
        script_sha = hashlib.sha256(script_bytes).hexdigest()
        scripts_dir = ctx.state_root / "sessions" / ctx.evidence.session_id / "staged_scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        staged_script = scripts_dir / f"{script_sha[:16]}_{operation}.py"
        if not staged_script.exists():
            staged_script.write_bytes(script_bytes)

        staged_report = scripts_dir / f"{plan_id}_report.json"
        staged_out_blend = scripts_dir / f"{plan_id}_output.blend"
        cli_args = [
            detected or "blender",
            "-b",
            "--factory-startup",
            "--python-exit-code",
            "1",
            "--python",
            str(staged_script),
            "--",
            "--report",
            str(staged_report),
        ]
        if input_mesh_rel:
            cli_args.extend(["--input", str((root_p / input_mesh_rel).resolve())])
        if operation != "reexport_validate":
            cli_args.extend(["--output", str(staged_out_blend)])

        return {
            "plan_id": plan_id,
            "status": "external_tool_plan",
            "mod_root": str(root_p),
            "game_id": game_id,
            "operation": operation,
            "blender_detected": detected is not None,
            "blender_path": detected,
            "disallowed_versions": profile["disallowed_versions"],
            "blender_profile": profile,
            "staged_script_path": str(staged_script),
            "staged_script_sha256": script_sha,
            "script_ast_verified": True,
            "timers_free_verified": True,
            "planned_command": cli_args,
            "script_preview": script_src,
            "headless_constraints": constraints,
            "requires_human_confirm": True,
        }

    ctx.registry.register(
        ToolSpec(
            name="patch_plan_ini",
            family=ToolFamily.PATCH_PLAN,
            description="Pure dry-run lossless CST INI patch planner (zero regex rewriting) emitting Unified Diff and precondition SHA-256.",
            input_schema={
                "type": "object",
                "required": ["cst_handle", "game_id", "operations"],
                "properties": {
                    "cst_handle": {"type": "string"},
                    "game_id": {"type": "string"},
                    "operations": {"type": "array", "items": {"type": "string"}},
                    "hash_map": {"type": "object", "additionalProperties": {"type": "string"}},
                    "disable_rel_path": {"type": "string"},
                    "keybind_map": {"type": "object", "additionalProperties": {"type": "string"}},
                    "reserved_profile_path": {"type": "string"},
                    "filter_index_map": {"type": "object", "additionalProperties": {"type": "string"}},
                    "migration_meta": {
                        "type": "object",
                        "description": "Per old hash: hash_lookup_catalog match fields (part_map, source, reviewed) used by migrate_hashes to remap match_first_index/match_index_count.",
                        "additionalProperties": {"type": "object"},
                    },
                    "mod_verified": {
                        "type": "boolean",
                        "default": False,
                        "description": "Opt-in: mod already repaired/configured/key-tested; required before remap_keybinds rewrites the author's keys.",
                    },
                },
            },
            destructive=False,
            handler=patch_plan_ini,
            stage="P0",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="patch_plan_texture",
            family=ToolFamily.PATCH_PLAN,
            description="Pure dry-run DDS texture planner: native zero-recompression DX10 sRGB/linear header staging + texconv plan & normal flip guard.",
            input_schema={
                "type": "object",
                "required": ["mod_root", "rel_path", "game_id"],
                "properties": {
                    "mod_root": {"type": "string"},
                    "rel_path": {"type": "string"},
                    "game_id": {"type": "string"},
                    "action": {
                        "type": "string",
                        "enum": ["fix_dx10_srgb_header", "plan_texconv_reencode"],
                        "default": "fix_dx10_srgb_header",
                    },
                    "target_format": {"type": "string"},
                    "flip_normal_green": {"type": "boolean", "default": False},
                    "already_flipped_flag": {"type": "boolean", "default": False},
                    "execute_in_staging": {"type": "boolean", "default": False},
                    "texconv_exe": {"type": "string"},
                },
            },
            destructive=False,
            handler=patch_plan_texture,
            stage="P0",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="patch_plan_buffer",
            family=ToolFamily.PATCH_PLAN,
            description="Pure dry-run binary .buf/.ib planner: single-pass Blend VG remap, AGRemap interop, stride reorder, VertexColor outline fix, and EFMI ShapeKey batchStart.",
            input_schema={
                "type": "object",
                "required": ["mod_root", "rel_path", "game_id", "action", "stride"],
                "properties": {
                    "mod_root": {"type": "string"},
                    "rel_path": {"type": "string"},
                    "game_id": {"type": "string"},
                    "action": {
                        "type": "string",
                        "enum": [
                            "vg_remap",
                            "set_vertex_color_channel",
                            "fix_efmi_shapekey_batch_start",
                            "reorder_stride",
                            "agremap_vg_remap",
                        ],
                    },
                    "stride": {"type": "integer"},
                    "vg_map": {"type": "object", "additionalProperties": {"type": "integer"}},
                    "color_channel": {"type": "string"},
                    "color_value": {"type": "integer"},
                    "color_offset": {"type": "integer", "default": 0},
                    "new_batch_start": {"type": "integer"},
                    "target_stride": {"type": "integer"},
                    "stride_layout": {"type": "array", "items": {"type": "object"}},
                    "agremap_mapping_file": {"type": "string"},
                },
            },
            destructive=False,
            handler=patch_plan_buffer,
            stage="P1",
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="patch_plan_mesh_blender",
            family=ToolFamily.PATCH_PLAN,
            description="Pure dry-run multi-version headless Blender script planner (3.6/4.0/4.1+ templates, AST no-timers guard, WWMI 4.2 ban).",
            input_schema={
                "type": "object",
                "required": ["mod_root", "game_id"],
                "properties": {
                    "mod_root": {"type": "string"},
                    "game_id": {"type": "string"},
                    "operation": {
                        "type": "string",
                        "enum": list(SUPPORTED_BLENDER_OPERATIONS),
                        "default": "reexport_validate",
                    },
                    "blender_exe": {"type": "string"},
                    "blender_version": {"type": "string"},
                    "input_mesh_rel": {"type": "string"},
                    "max_influences": {"type": "integer"},
                    "outline_value": {"type": "integer"},
                },
            },
            destructive=False,
            handler=patch_plan_mesh_blender,
            stage="P1",
        )
    )

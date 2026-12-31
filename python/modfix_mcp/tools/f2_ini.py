"""Family 2: Lossless INI CST/AST parsing, declarative 5-game static lint, and CST conflict audit (P0)."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..contracts import ToolFamily
from ..efmi_rules import lint_merged_skeleton_section
from ..hash_risk import attach_hash_risk
from ..keybind_engine import audit_mod_keybinds
from ..native_bridge import parse_ini_cst, render_ini_cst
from ..nrmm_guard import lint_against_managed_backup
from ..registry import ToolSpec
from ..shader_registry import load_shader_registry, registry_diagnostics
from ..structure_audit import (
    FileIndex,
    classify_duplicate_section,
    detect_default_off_toggles,
    enrich_missing_file_diag,
    lint_missing_namespace,
)
from ..text_codec import decode_text_bytes, read_text_lenient

if TYPE_CHECKING:
    from ..server import ModfixContext


def _load_game_rules(rules_root: Path, game_id: str) -> dict[str, Any]:
    p = rules_root / "games" / f"{game_id.lower()}.json"
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def _load_ignored_markers(rules_root: Path) -> list[str]:
    p = rules_root / "managers" / "known_markers.json"
    if not p.exists():
        return [".JASM_", "nhd.json", "_emm_notes.json", "EFMI-MCP", "manager_group.ini"]
    data = json.loads(p.read_text(encoding="utf-8"))
    return list(data.get("ignored_markers", []))


def _section_kv_lines(doc: dict[str, Any], sec: dict[str, Any]) -> list[dict[str, Any]]:
    start = sec["start_line"]
    end = sec["end_line"]
    return [ln for ln in doc["lines"][start - 1 : end] if ln["kind"] == "key_value"]


def _collect_companion_symbols(
    mod_root: Path, entry_rel: str, markers: list[str]
) -> tuple[set[str], set[str], set[str], dict[str, dict[str, Any]]]:
    """Collect Resource, CommandList/CustomShader, referenced resources, and Resource file metadata from sibling INIs."""
    res_defs: set[str] = set()
    cmd_defs: set[str] = set()
    res_refs: set[str] = set()
    res_files: dict[str, dict[str, Any]] = {}
    entry_norm = Path(entry_rel).as_posix().lower()
    for p in sorted(mod_root.rglob("*.ini")):
        rel = p.relative_to(mod_root).as_posix()
        if rel.lower() == entry_norm:
            continue
        if any(part.upper().startswith("DISABLED") for part in p.relative_to(mod_root).parts):
            continue
        if any(m.lower() in rel.lower() for m in markers):
            continue
        try:
            src = read_text_lenient(p)
        except OSError:
            continue
        cdoc = parse_ini_cst(src)
        syms = cdoc.get("symbols", {})
        res_defs.update(r.lower() for r in syms.get("resources_defined", []))
        cmd_defs.update(c.lower() for c in syms.get("commandlists_defined", []))
        cmd_defs.update(cs.lower() for cs in syms.get("custom_shaders_defined", []))
        for rref in syms.get("resources_referenced", []):
            rname = rref["name"].lower()
            res_refs.add(rname)
            if rref.get("is_namespaced"):
                res_refs.add(rname.split("\\")[-1])
        for rkey, rmeta in syms.get("resource_files", {}).items():
            res_files.setdefault(rkey, {**rmeta, "ini_dir": str(p.parent)})
    return res_defs, cmd_defs, res_refs, res_files


def _ib_bytes_per_index(rinfo: dict[str, Any]) -> int:
    fmt = str(rinfo.get("format") or "").lower()
    if "r16" in fmt:
        return 2
    if "r32" in fmt:
        return 4
    stride = rinfo.get("stride")
    if isinstance(stride, int) and stride in (2, 4):
        return stride
    return 4


def _nrmm_group_and_mod(rel_parts: tuple[str, ...]) -> tuple[str, str] | None:
    """Return (group_name, mod_name) if path lives under NRMM `_MANAGED_/<group>/<mod>/...`."""
    for idx, part in enumerate(rel_parts):
        if part.upper() == "_MANAGED_" and idx + 2 < len(rel_parts):
            return (rel_parts[idx + 1].lower(), rel_parts[idx + 2].lower())
    return None


def _is_same_nrmm_group_different_skin(
    a_grp: tuple[str, str] | None,
    b_grp: tuple[str, str] | None,
) -> bool:
    return (
        a_grp is not None
        and b_grp is not None
        and a_grp[0] == b_grp[0]
        and a_grp[1] != b_grp[1]
    )


def register(ctx: ModfixContext) -> None:
    def ini_parse_cst(
        mod_root: str,
        entry_ini: str,
        include_companions: bool = True,
    ) -> dict[str, Any]:
        root_p = Path(mod_root).resolve()
        full = root_p / entry_ini
        raw = full.read_bytes()
        src, source_encoding = decode_text_bytes(raw)
        doc = parse_ini_cst(src)
        roundtrip_ok = render_ini_cst(doc) == src

        companion_res: set[str] = set()
        companion_cmd: set[str] = set()
        companion_refs: set[str] = set()
        companion_res_files: dict[str, dict[str, Any]] = {}
        if include_companions and root_p.exists():
            markers = _load_ignored_markers(ctx.rules_root)
            companion_res, companion_cmd, companion_refs, companion_res_files = (
                _collect_companion_symbols(root_p, entry_ini, markers)
            )

        handle = f"cst_{uuid.uuid4().hex[:10]}"
        ctx.cst_cache[handle] = {
            "mod_root": str(root_p),
            "entry_ini": entry_ini,
            "source": src,
            "source_encoding": source_encoding,
            "source_sha256": hashlib.sha256(raw).hexdigest(),
            "doc": doc,
            "companion_resources": sorted(companion_res),
            "companion_commandlists": sorted(companion_cmd),
            "companion_referenced_resources": sorted(companion_refs),
            "companion_resource_files": companion_res_files,
        }
        return {
            "cst_handle": handle,
            "entry_ini": entry_ini,
            "has_utf8_bom": doc["has_utf8_bom"],
            "source_encoding": source_encoding,
            "roundtrip_byte_identical": roundtrip_ok,
            "section_count": len(doc["sections"]),
            "sections": doc["sections"],
            "namespaces": doc["namespaces"],
            "unbalanced_if_depth": doc["unbalanced_if_depth"],
            "syntax_quirks": doc["syntax_quirks"],
            "symbols": doc.get("symbols", {}),
        }

    def ini_lint_static(
        cst_handle: str,
        game_id: str,
        gpu_vendor: str = "unknown",
        target_api: str = "dx11",
    ) -> dict[str, Any]:
        if cst_handle not in ctx.cst_cache:
            raise KeyError(f"Unknown cst_handle: {cst_handle}")
        entry = ctx.cst_cache[cst_handle]
        doc = entry["doc"]
        mod_root = Path(entry["mod_root"])
        file_rel = entry["entry_ini"]
        ini_dir = (mod_root / file_rel).parent
        symbols = doc.get("symbols", {})
        rules = _load_game_rules(ctx.rules_root, game_id)
        diags: list[dict[str, Any]] = []

        def add_diag(severity: str, rule_id: str, line: int | None, message: str) -> None:
            diags.append(
                {
                    "severity": severity,
                    "rule_id": rule_id,
                    "file": file_rel,
                    "line": line,
                    "message": message,
                }
            )

        # --- Universal CST lints ---
        if doc["unbalanced_if_depth"] != 0:
            add_diag(
                "error",
                "INI_UNBALANCED_IF",
                None,
                f"Unbalanced if/endif depth: {doc['unbalanced_if_depth']}",
            )

        for dup in symbols.get("duplicate_sections", []):
            # Identical / export-template duplicates are warnings; differing overrides stay errors.
            dup_cls = classify_duplicate_section(doc, dup)
            add_diag(
                dup_cls["severity"],
                "INI_DUPLICATE_SECTION",
                dup["lines"][1],
                f"Duplicate section [{dup['name']}] also defined at line {dup['lines'][0]}. {dup_cls['hint']}".rstrip(),
            )

        referenced_res: set[str] = set(entry.get("companion_referenced_resources", []))
        for rref in symbols.get("resources_referenced", []):
            rname_low = rref["name"].lower()
            referenced_res.add(rname_low)
            if rref.get("is_namespaced"):
                referenced_res.add(rname_low.split("\\")[-1])

        file_index: FileIndex | None = None
        for fref in symbols.get("filename_refs", []):
            rel_ref = fref["filename"].replace("\\", "/")
            if not (ini_dir / rel_ref).exists():
                sec_kind = fref.get("section_kind")
                sec_name_ref = fref.get("section") or ""
                if sec_kind == "resource" and sec_name_ref.lower() not in referenced_res:
                    add_diag(
                        "warning",
                        "INI_MISSING_FILE_UNUSED",
                        fref["line"],
                        f"Unreferenced resource file '{fref['filename']}' in unused section [{sec_name_ref}] does not exist on disk.",
                    )
                else:
                    add_diag(
                        "error",
                        "INI_MISSING_REFERENCED_FILE",
                        fref["line"],
                        f"Referenced file '{fref['filename']}' in [{sec_name_ref}] does not exist on disk.",
                    )
                    # Look in the mod itself first (case, Buffer/Texture misplacement, unextracted archive).
                    file_index = file_index or FileIndex.build(mod_root)
                    enrich_missing_file_diag(
                        diags[-1],
                        mod_root=mod_root,
                        ini_dir=ini_dir,
                        filename=fref["filename"],
                        doc=doc,
                        section=sec_name_ref,
                        file_index=file_index,
                    )

        defined_res = {r.lower() for r in symbols.get("resources_defined", [])} | set(
            entry.get("companion_resources", [])
        )
        defined_cmd = (
            {c.lower() for c in symbols.get("commandlists_defined", [])}
            | {cs.lower() for cs in symbols.get("custom_shaders_defined", [])}
            | set(entry.get("companion_commandlists", []))
        )

        res_files_map: dict[str, dict[str, Any]] = dict(entry.get("companion_resource_files", {}))
        for rkey, rmeta in symbols.get("resource_files", {}).items():
            res_files_map[rkey] = {**rmeta, "ini_dir": str(ini_dir)}

        for rref in symbols.get("resources_referenced", []):
            if rref["is_namespaced"]:
                continue
            rname = rref["name"]
            if rname.lower() not in defined_res:
                add_diag(
                    "error",
                    "INI_UNDEFINED_RESOURCE",
                    rref["line"],
                    f"Local resource '{rname}' referenced in [{rref['section']}] is not defined.",
                )

        lines = doc["lines"]
        for ln in lines:
            if ln["kind"] == "key_value" and ln["key"].lower() == "analyse_options":
                add_diag(
                    "warning",
                    "INI_ANALYSE_OPTIONS_RESIDUAL",
                    ln["line_no"],
                    f"Residual debug directive `analyse_options = {ln['value'].strip()}` in [{ln.get('section')}]; remove to avoid frame-dump overhead.",
                )
            elif ln["kind"] == "comment":
                c_strip = ln["raw"].strip()
                if c_strip.startswith(";-;") and "are errored conditional lines" not in c_strip.lower():
                    add_diag(
                        "error",
                        "INI_NRMM_ERROR_MARKER",
                        ln["line_no"],
                        f"NRMM errored conditional marker `;-;` found at line {ln['line_no']}.",
                    )

        for sec in doc["sections"]:
            if sec.get("is_raw_shader_regex"):
                continue
            sec_name = sec["name"]
            sec_low = sec_name.lower()
            sec_kind = sec.get("kind", "other")
            start = sec["start_line"]
            end = sec["end_line"]
            sec_lines = lines[start - 1 : end]
            kvs = _section_kv_lines(doc, sec)

            # Check local CommandList / CustomShader calls
            for kv in kvs:
                if kv["key"].lower() in ("run", "post run", "pre run"):
                    target = kv["value"].split(";", 1)[0].strip()
                    target_low = target.lower()
                    if (
                        target
                        and "\\" not in target
                        and not target_low.startswith(("builtincommandlist", "builtincustomshader"))
                        and target_low not in defined_cmd
                    ):
                        add_diag(
                            "error",
                            "INI_UNDEFINED_COMMANDLIST",
                            kv["line_no"],
                            f"Local CommandList '{target}' called in [{sec_name}] is not defined.",
                        )

            # Check IB drawindexed / drawindexedinstanced bounds against on-disk .ib file capacity
            current_ib: str | None = None
            ib_stack: list[str | None] = []
            for ln in sec_lines:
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
                val_nc = ln["value"].split(";", 1)[0].strip()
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
                        if k_low == "drawindexed":
                            start_index = int(parts[1]) if len(parts) >= 2 else 0
                        else:
                            # DX11 DrawIndexedInstanced(IndexCountPerInstance, InstanceCount, StartIndexLocation, ...)
                            start_index = int(parts[2]) if len(parts) >= 3 else 0
                    except ValueError:
                        continue
                    rinfo = res_files_map.get(current_ib)
                    if rinfo and rinfo.get("filename"):
                        ib_path = Path(rinfo["ini_dir"]) / str(rinfo["filename"]).replace("\\", "/")
                        if ib_path.exists() and ib_path.is_file():
                            idx_bytes = _ib_bytes_per_index(rinfo)
                            max_indices = ib_path.stat().st_size // idx_bytes
                            if index_count > 0 and (start_index < 0 or start_index + index_count > max_indices):
                                add_diag(
                                    "error",
                                    "INI_IB_OUT_OF_BOUNDS",
                                    ln["line_no"],
                                    (
                                        f"{ln['key']} draws indices [{start_index}..{start_index + index_count}) in [{sec_name}], "
                                        f"exceeding '{rinfo['filename']}' capacity ({max_indices} indices, {idx_bytes}B/idx)."
                                    ),
                                )

            if "vertexlimitraise" in sec_low and any(
                ln["kind"] == "control_flow" and ln["raw"].strip().lower().startswith("if")
                for ln in sec_lines
            ):
                add_diag(
                    "error",
                    "VERTEX_LIMIT_RAISE_CONDITIONAL",
                    start,
                    "VertexLimitRaise must remain unconditional at top-level.",
                )

            if target_api == "dx12" and sec_kind == "shader_override" and any(
                kv["key"].lower() == "handling" and kv["value"].strip().lower() == "skip"
                for kv in kvs
            ):
                add_diag(
                    "warning",
                    "DX12_SHARED_PSO_SKIP",
                    start,
                    "DX12 ShaderOverride handling=skip skips entire PSO direct draws.",
                )

            # --- GIMI declarative rules ---
            if game_id == "gimi":
                slot_rules = rules.get("slot_rules", {})
                if slot_rules.get("ban_orfix_on_face", True) and "face" in sec_low:
                    for kv in kvs:
                        if kv["key"].lower() in ("run", "post run", "pre run") and (
                            "orfix" in kv["value"].lower() or "nnfix" in kv["value"].lower()
                        ):
                            add_diag(
                                "error",
                                "GIMI_NO_ORFIX_ON_FACE",
                                kv["line_no"],
                                f"Section [{sec_name}] invokes ORFix/NNFix on Face; causes white/rainbow face.",
                            )
                if "face" in sec_low and sec_kind == "texture_override":
                    for kv in kvs:
                        val_low = kv["value"].lower()
                        if kv["key"].lower() == "ps-t0" and "face" in val_low and "diffuse" in val_low:
                            add_diag(
                                "error",
                                "GIMI_FACE_PS_T0_LEGACY",
                                kv["line_no"],
                                f"GI 6.1+ Face Diffuse in [{sec_name}] uses legacy `ps-t0 = ...`; migrate to `this = ...`.",
                            )
                if sec_kind == "texture_override" and "face" not in sec_low:
                    texfx_lines = [
                        kv["line_no"]
                        for kv in kvs
                        if kv["key"].lower() in ("run", "post run", "pre run")
                        and "texfx" in kv["value"].lower()
                    ]
                    orfix_calls = [
                        (kv["line_no"], kv["value"].lower())
                        for kv in kvs
                        if kv["key"].lower() in ("run", "post run", "pre run")
                        and ("orfix" in kv["value"].lower() or "nnfix" in kv["value"].lower())
                    ]
                    if (
                        slot_rules.get("texfx_after_orfix", True)
                        and texfx_lines
                        and orfix_calls
                        and min(texfx_lines) < min(ln for ln, _ in orfix_calls)
                    ):
                        add_diag(
                            "error",
                            "GIMI_TEXFX_BEFORE_ORFIX",
                            min(texfx_lines),
                            f"Section [{sec_name}] runs TexFx before ORFix/NNFix; TexFx must run after ORFix.",
                        )
                    slot_map = {kv["key"].lower(): kv["value"].lower() for kv in kvs}
                    ps0 = slot_map.get("ps-t0", "")
                    ps1 = slot_map.get("ps-t1", "")
                    for call_line, call_val in orfix_calls:
                        is_nnfix = "nnfix" in call_val
                        if not is_nnfix and "diffuse" in ps0 and "normal" not in ps0 and "lightmap" in ps1:
                            add_diag(
                                "error",
                                "GIMI_ORFIX_SLOT_MISMATCH",
                                call_line,
                                f"Section [{sec_name}] binds Diffuse on ps-t0 + LightMap on ps-t1 (no NormalMap) but calls ORFix; use NNFix instead.",
                            )
                        elif is_nnfix and "normal" in ps0:
                            add_diag(
                                "error",
                                "GIMI_ORFIX_SLOT_MISMATCH",
                                call_line,
                                f"Section [{sec_name}] binds NormalMap on ps-t0 but calls NNFix; use ORFix instead.",
                            )

            # --- SRMI 3.2+ declarative rules ---
            if game_id == "srmi":
                p32 = rules.get("pipeline_3_2_contract", {})
                if (
                    p32.get("comment_out_position_override", True)
                    and sec_kind == "texture_override"
                    and "position" in sec_low
                    and "positioncs" not in sec_low
                    and any(kv["key"].lower() in ("hash", "vb0") for kv in kvs)
                ):
                    add_diag(
                        "error",
                        "SRMI_3_2_POSITION_OVERRIDE_ACTIVE",
                        start,
                        f"HSR 3.2+ requires commenting out legacy Position override [{sec_name}] and migrating active flag to Blend/IB.",
                    )

                cs_types = [t.lower() for t in p32.get("structured_buffer_types", ["PositionCS", "BlendCS"])]
                req_draw_types = {int(v) for v in p32.get("required_draw_types", [1, 8])}
                if sec_kind == "texture_override" and any(ct in sec_low for ct in cs_types):
                    draw_type_kvs = [kv for kv in kvs if kv["key"].lower() == "draw_type"]
                    has_cf_draw_type = any(
                        ln["kind"] == "control_flow"
                        and "draw_type" in ln["raw"].lower()
                        and any(f"== {dt}" in ln["raw"].replace(" ", "").replace("==", " == ") for dt in req_draw_types)
                        for ln in sec_lines
                    )
                    if draw_type_kvs:
                        for kv in draw_type_kvs:
                            val_tok = kv["value"].split(";")[0].strip()
                            try:
                                dt_val = int(val_tok)
                            except ValueError:
                                dt_val = -1
                            if dt_val not in req_draw_types:
                                add_diag(
                                    "error",
                                    "SRMI_3_2_CS_DRAW_TYPE_INVALID",
                                    kv["line_no"],
                                    f"HSR 3.2+ CS section [{sec_name}] has invalid draw_type={val_tok}; expected one of {sorted(req_draw_types)}.",
                                )
                    elif not has_cf_draw_type:
                        add_diag(
                            "error",
                            "SRMI_3_2_CS_MISSING_DRAW_TYPE",
                            start,
                            f"HSR 3.2+ CS section [{sec_name}] is missing required draw_type ({sorted(req_draw_types)}).",
                        )

            # --- ZZMI declarative rules ---
            if game_id == "zzmi":
                if rules.get("require_ref_keyword_on_slotfix", True):
                    for kv in kvs:
                        k_low = kv["key"].lower()
                        v_clean = kv["value"].strip()
                        v_low = v_clean.lower()
                        if (
                            k_low.startswith("resource\\zzmi\\")
                            and v_low.startswith("resource")
                            and not v_low.startswith("ref ")
                        ):
                            add_diag(
                                "error",
                                "ZZMI_SLOTFIX_MISSING_REF",
                                kv["line_no"],
                                f"ZZMI SlotFix assignment `{kv['key']} = {v_clean}` is missing the required `ref` keyword.",
                            )
                has_zzmi_set = any(
                    kv["key"].lower() in ("run", "post run", "pre run")
                    and "commandlist\\zzmi\\settextures" in kv["value"].lower()
                    for kv in kvs
                )
                if has_zzmi_set:
                    for kv in kvs:
                        if kv["key"].lower() == "ps-t7":
                            add_diag(
                                "error",
                                "ZZMI_LEGACY_19291_PST7_CONFLICT",
                                kv["line_no"],
                                f"Legacy `ps-t7` binding in [{sec_name}] conflicts with CommandList\\ZZMI\\SetTextures.",
                            )

            # --- WWMI per-section declarative rules ---
            if game_id == "wwmi":
                for kv in kvs:
                    k_low = kv["key"].lower()
                    v_clean = kv["value"].strip()
                    v_low = v_clean.lower()
                    if k_low in ("run", "post run", "pre run") and "commandlist\\wwmi\\" in v_low:
                        add_diag(
                            "error",
                            "WWMI_LEGACY_NAMESPACE",
                            kv["line_no"],
                            f"Section [{sec_name}] invokes legacy `{v_clean}`; migrate to `CommandList\\WWMIv1\\...`.",
                        )
                    if k_low.startswith("resource\\wwmi\\"):
                        add_diag(
                            "error",
                            "WWMI_LEGACY_NAMESPACE",
                            kv["line_no"],
                            f"Section [{sec_name}] assigns legacy `{kv['key']}`; migrate to `Resource\\WWMIv1\\...`.",
                        )
                    if (
                        k_low.startswith("resource\\wwmiv1\\")
                        and v_low.startswith("resource")
                        and not v_low.startswith("ref ")
                    ):
                        add_diag(
                            "error",
                            "WWMI_SLOT_MISSING_REF",
                            kv["line_no"],
                            f"WWMIv1 slot assignment `{kv['key']} = {v_clean}` is missing the required `ref` keyword.",
                        )

            # --- EFMI declarative rules ---
            if game_id == "efmi":
                # EFMI 1.5.1: MergedSkeleton UAV must be RWStructuredBuffer + stride 16 on every vendor.
                diags.extend(
                    lint_merged_skeleton_section(doc, sec, rules, file_rel=file_rel, gpu_vendor=gpu_vendor)
                )

                nvidia_rule = rules.get("gpu_vendor_rules", {}).get("nvidia", {})
                nv_sec = nvidia_rule.get("section", "ResourceConfigWithBones").lower()
                nv_pref = nvidia_rule.get("preferred_type", "RWBuffer")
                if sec_low == nv_sec:
                    for kv in kvs:
                        if kv["key"].lower() == "type" and kv["value"].strip().lower() != nv_pref.lower():
                            sev = "error" if gpu_vendor == "nvidia" else "warning"
                            add_diag(
                                sev,
                                "EFMI_NVIDIA_CONFIG_WITH_BONES_TYPE",
                                kv["line_no"],
                                f"EFMI NVIDIA rule prefers `type = {nv_pref}` on [{sec_name}] (found `{kv['value'].strip()}`).",
                            )

                if "blackmodfix" in sec_low or "black_mod_fix" in sec_low or "efmi_black_fix" in sec_low:
                    add_diag(
                        "error",
                        "EFMI_OBSOLETE_BLACK_MOD_FIX",
                        start,
                        f"Obsolete EFMI 1.3 Black Mod Fix section [{sec_name}] detected; remove to prevent shader load stalls.",
                    )
                for kv in kvs:
                    if kv["key"].lower() in ("run", "post run", "pre run"):
                        v_low = kv["value"].lower()
                        if "blackmodfix" in v_low or "black_mod_fix" in v_low or "efmi_black_fix" in v_low:
                            add_diag(
                                "error",
                                "EFMI_OBSOLETE_BLACK_MOD_FIX",
                                kv["line_no"],
                                f"Obsolete EFMI 1.3 Black Mod Fix call `{kv['value'].strip()}` in [{sec_name}].",
                            )

                bin_c = rules.get("binary_contracts", {})
                if bin_c.get("efmittl_forbid_nonzero_base_vertex_location", True):
                    has_efmittl = any(
                        "efmittl" in kv["value"].lower()
                        for kv in kvs
                        if kv["key"].lower() in ("run", "post run", "pre run")
                    )
                    if has_efmittl:
                        for kv in kvs:
                            if kv["key"].lower() == "drawindexed":
                                parts = [p.strip() for p in kv["value"].split(",")]
                                if len(parts) >= 3:
                                    try:
                                        base_vtx = int(parts[2])
                                    except ValueError:
                                        base_vtx = 0
                                    if base_vtx != 0:
                                        add_diag(
                                            "error",
                                            "EFMI_NONZERO_BASE_VERTEX_LOCATION",
                                            kv["line_no"],
                                            f"EFMITTL forbids non-zero BaseVertexLocation ({base_vtx}) in [{sec_name}].",
                                        )

        # --- SRMI file-level rule: $active migration from legacy Position to Blend/IB ---
        if game_id == "srmi":
            p32 = rules.get("pipeline_3_2_contract", {})
            if p32.get("move_active_flag_to_blend_or_ib", True):
                blend_or_ib_has_active = False
                legacy_pos_active_lines: list[tuple[str, int]] = []
                for sec in doc["sections"]:
                    if sec.get("is_raw_shader_regex") or sec.get("kind") != "texture_override":
                        continue
                    s_low = sec["name"].lower()
                    sec_kvs = _section_kv_lines(doc, sec)
                    active_kvs = [kv for kv in sec_kvs if kv["key"].lower() == "$active"]
                    if not active_kvs:
                        continue
                    if "blend" in s_low or s_low.endswith("ib") or "ib" in s_low.split("_"):
                        blend_or_ib_has_active = True
                    elif "position" in s_low and "positioncs" not in s_low:
                        legacy_pos_active_lines.append((sec["name"], active_kvs[0]["line_no"]))
                if legacy_pos_active_lines and not blend_or_ib_has_active:
                    for s_name, ln_no in legacy_pos_active_lines:
                        add_diag(
                            "error",
                            "SRMI_3_2_ACTIVE_FLAG_IN_POSITION",
                            ln_no,
                            f"HSR 3.2+ requires migrating `$active` from legacy Position section [{s_name}] to a Blend or IB section.",
                        )

        # --- WWMI file-level declarative rules (comments/metadata + dual-entity merged skeleton) ---
        if game_id == "wwmi":
            arch = rules.get("architecture_constraints", {})
            disallowed_blenders = arch.get("blender_disallowed_versions", ["4.2"])
            for ln in lines:
                if ln["kind"] == "comment":
                    low = ln["raw"].lower()
                    if "blender" in low:
                        for ver in disallowed_blenders:
                            if f"blender {ver}" in low or f"blender{ver}" in low:
                                add_diag(
                                    "warning",
                                    "WWMI_BLENDER_4_2_EXPORT_WARNING",
                                    ln["line_no"],
                                    f"Mod header references disallowed Blender {ver} export (known WWMI Tools compatibility hazard).",
                                )
            if arch.get("merged_skeleton_dual_entity_hard_limit", True):
                merged_skel_targets: set[str] = set()
                first_merged_line: int | None = None
                for sec in doc["sections"]:
                    if sec.get("is_raw_shader_regex") or sec.get("kind") != "texture_override":
                        continue
                    sec_kvs = _section_kv_lines(doc, sec)
                    set_skel_calls = [
                        kv
                        for kv in sec_kvs
                        if kv["key"].lower() in ("run", "post run", "pre run")
                        and "setmergedskeleton" in kv["value"].lower()
                    ]
                    if set_skel_calls:
                        if first_merged_line is None:
                            first_merged_line = set_skel_calls[0]["line_no"]
                        sec_hash = next(
                            (kv["value"].strip().lower() for kv in sec_kvs if kv["key"].lower() == "hash"),
                            sec["name"].lower(),
                        )
                        merged_skel_targets.add(sec_hash)
                        if len(set_skel_calls) > 1:
                            add_diag(
                                "warning",
                                "WWMI_MERGED_SKELETON_DUAL_ENTITY_LIMIT",
                                set_skel_calls[1]["line_no"],
                                f"Section [{sec['name']}] invokes SetMergedSkeleton multiple times (WWMI dual-entity merged skeleton hard limit).",
                            )
                if len(merged_skel_targets) >= 2:
                    add_diag(
                        "warning",
                        "WWMI_MERGED_SKELETON_DUAL_ENTITY_LIMIT",
                        first_merged_line,
                        f"Found {len(merged_skel_targets)} distinct TextureOverride hashes invoking SetMergedSkeleton; WWMI enforces a dual-entity merged skeleton hard limit.",
                    )

        # --- EFMI file-level declarative rules (obsolete black mod fix comments + non-merged cross-IB vb2 stride) ---
        if game_id == "efmi":
            for ln in lines:
                if ln["kind"] == "comment":
                    low = ln["raw"].lower()
                    if "black mod fix" in low or "blackmodfix" in low or "efmi 1.3 black" in low:
                        add_diag(
                            "warning",
                            "EFMI_OBSOLETE_BLACK_MOD_FIX",
                            ln["line_no"],
                            "Mod header references obsolete EFMI 1.3 Black Mod Fix (may stall shader load).",
                        )

            bin_c = rules.get("binary_contracts", {})
            allowed_vb2 = [int(s) for s in bin_c.get("non_merged_crossib_vb2_strides", [12, 4])]
            has_merged_skeleton = any(
                "mergedskeleton" in sec["name"].lower() for sec in doc["sections"]
            )
            if not has_merged_skeleton and allowed_vb2:
                res_strides: dict[str, tuple[int, int, str]] = {}
                for sec in doc["sections"]:
                    if sec.get("is_raw_shader_regex") or sec.get("kind") != "resource":
                        continue
                    for kv in _section_kv_lines(doc, sec):
                        if kv["key"].lower() == "stride":
                            try:
                                res_strides[sec["name"].lower()] = (
                                    int(kv["value"].split(";")[0].strip()),
                                    kv["line_no"],
                                    sec["name"],
                                )
                            except ValueError:
                                pass
                checked_vb2: set[str] = set()
                for sec in doc["sections"]:
                    if sec.get("is_raw_shader_regex") or sec.get("kind") != "texture_override":
                        continue
                    for kv in _section_kv_lines(doc, sec):
                        if kv["key"].lower() == "vb2":
                            target_res = kv["value"].split(";")[0].strip()
                            if target_res.lower().startswith("ref "):
                                target_res = target_res[4:].strip()
                            t_low = target_res.lower()
                            if t_low in res_strides and t_low not in checked_vb2:
                                checked_vb2.add(t_low)
                                stride_val, s_line, orig_name = res_strides[t_low]
                                if stride_val not in allowed_vb2:
                                    add_diag(
                                        "error",
                                        "EFMI_CROSSIB_VB2_STRIDE_INVALID",
                                        s_line,
                                        f"Non-merged cross-IB vb2 resource [{orig_name}] has stride={stride_val}; expected one of {allowed_vb2}.",
                                    )

        # --- Authoritative ShaderOverride filter_index registry (non-canonical fi / OutlineZero hijack) ---
        diags.extend(registry_diagnostics(doc, load_shader_registry(ctx.rules_root, game_id), file_rel))

        # --- Structure lints: missing namespace, default-off toggles ("fake failure") ---
        diags.extend(lint_missing_namespace(doc, game_id=game_id, rel_path=file_rel, mod_root=mod_root))
        diags.extend(detect_default_off_toggles(doc, rel_path=file_rel, mod_root=mod_root))

        # --- NRMM managed-rewrite pollution vs `<name>.ini_managed_backup` ---
        diags.extend(lint_against_managed_backup(mod_root / file_rel, file_rel, active_text=entry["source"]))

        return {
            "cst_handle": cst_handle,
            "game_id": game_id,
            "gpu_vendor": gpu_vendor,
            "target_api": target_api,
            "diagnostic_count": len(diags),
            "diagnostics": diags,
        }

    def ini_audit_conflicts(
        mods_root: str,
        game_id: str,
    ) -> dict[str, Any]:
        root = Path(mods_root)
        markers = _load_ignored_markers(ctx.rules_root)
        hash_entries: dict[str, list[dict[str, Any]]] = {}
        shader_fi_entries: dict[str, list[dict[str, Any]]] = {}
        active_ini_per_dir: dict[str, list[str]] = {}

        for p in sorted(root.rglob("*.ini")):
            rel_parts = p.relative_to(root).parts
            rel_posix = p.relative_to(root).as_posix()
            if any(part.upper().startswith("DISABLED") for part in rel_parts):
                continue
            if any(m.lower() in rel_posix.lower() for m in markers):
                continue

            parent_rel = p.parent.relative_to(root).as_posix()
            active_ini_per_dir.setdefault(parent_rel, []).append(p.name)
            nrmm_grp = _nrmm_group_and_mod(rel_parts)

            txt = read_text_lenient(p)
            doc = parse_ini_cst(txt)
            syms = doc.get("symbols", {})
            for h_entry in syms.get("hashes", []):
                h = h_entry["hash"].lower()
                hash_entries.setdefault(h, []).append(
                    {
                        "file": rel_posix,
                        "section": h_entry["section"],
                        "match_first_index": h_entry["match_first_index"],
                        "match_index_count": h_entry.get("match_index_count"),
                        "match_priority": h_entry.get("match_priority"),
                        "line": h_entry["line"],
                        "nrmm_group": nrmm_grp,
                    }
                )
            for sfi in syms.get("shader_filter_indices", []):
                sh = sfi["hash"].lower()
                shader_fi_entries.setdefault(sh, []).append(
                    {
                        "file": rel_posix,
                        "section": sfi["section"],
                        "filter_index": sfi["filter_index"],
                        "allow_duplicate_hash": sfi.get("allow_duplicate_hash"),
                        "line": sfi["line"],
                        "nrmm_group": nrmm_grp,
                    }
                )

        def _parse_prio(val: str | None) -> int:
            if val is None:
                return 0
            try:
                return int(val.split(";")[0].strip())
            except ValueError:
                return 0

        collisions: dict[str, Any] = {}
        priority_layered: dict[str, Any] = {}
        for h, entries in hash_entries.items():
            colliding_entries: list[dict[str, Any]] = []
            layered_entries: list[dict[str, Any]] = []
            for i, a in enumerate(entries):
                has_collision = False
                has_layered = False
                for j, b in enumerate(entries):
                    if i == j or a["file"] == b["file"]:
                        continue
                    if _is_same_nrmm_group_different_skin(a["nrmm_group"], b["nrmm_group"]):
                        continue
                    first_overlap = (
                        a["match_first_index"] is None
                        or b["match_first_index"] is None
                        or a["match_first_index"] == b["match_first_index"]
                    )
                    count_overlap = (
                        a["match_index_count"] is None
                        or b["match_index_count"] is None
                        or a["match_index_count"] == b["match_index_count"]
                    )
                    if not (first_overlap and count_overlap):
                        continue
                    explicit_prio = a["match_priority"] is not None or b["match_priority"] is not None
                    if explicit_prio and _parse_prio(a["match_priority"]) != _parse_prio(b["match_priority"]):
                        has_layered = True
                    else:
                        has_collision = True
                        break
                clean_a = {k: v for k, v in a.items() if k != "nrmm_group"}
                if has_collision:
                    colliding_entries.append(clean_a)
                elif has_layered:
                    layered_entries.append(clean_a)
            if colliding_entries:
                collisions[h] = {
                    "files": sorted({e["file"] for e in colliding_entries}),
                    "entries": colliding_entries,
                }
            if layered_entries:
                priority_layered[h] = {
                    "files": sorted({e["file"] for e in layered_entries}),
                    "entries": layered_entries,
                }

        shader_fi_conflicts: dict[str, Any] = {}
        for sh, entries in shader_fi_entries.items():
            conflicting: list[dict[str, Any]] = []
            for i, a in enumerate(entries):
                for j, b in enumerate(entries):
                    if i == j or a["file"] == b["file"]:
                        continue
                    if _is_same_nrmm_group_different_skin(a["nrmm_group"], b["nrmm_group"]):
                        continue
                    if a["filter_index"] != b["filter_index"]:
                        conflicting.append({k: v for k, v in a.items() if k != "nrmm_group"})
                        break
            if conflicting:
                shader_fi_conflicts[sh] = {
                    "shader_hash": sh,
                    "distinct_filter_indices": sorted({e["filter_index"] for e in conflicting}),
                    "files": sorted({e["file"] for e in conflicting}),
                    "entries": conflicting,
                }

        # Pass 8: classify each collision (same NRMM group / co-deploy risk / shared component / gated).
        hash_risk_summary = attach_hash_risk(collisions, mods_root=root, all_hash_entries=hash_entries)
        multi_ini_dirs = {d: fs for d, fs in active_ini_per_dir.items() if len(fs) > 1}
        return {
            "mods_root": str(root.resolve()),
            "game_id": game_id,
            "hash_collision_count": len(collisions),
            "hash_collisions": collisions,
            "hash_risk_summary": hash_risk_summary,
            "shader_filter_index_conflict_count": len(shader_fi_conflicts),
            "shader_filter_index_conflicts": shader_fi_conflicts,
            "priority_layered_hashes": priority_layered,
            "multi_active_ini_dirs": multi_ini_dirs,
        }

    def ini_audit_keybinds(
        mod_root: str,
        game_id: str,
        reserved_profile_path: str | None = None,
    ) -> dict[str, Any]:
        root_p = Path(mod_root).resolve()
        if not root_p.exists():
            raise FileNotFoundError(f"mod_root does not exist: {mod_root}")
        markers = _load_ignored_markers(ctx.rules_root)
        return audit_mod_keybinds(
            root_p,
            game_id=game_id,
            rules_root=ctx.rules_root,
            ignored_markers=markers,
            reserved_profile_path=reserved_profile_path,
        )

    ctx.registry.register(
        ToolSpec(
            name="ini_parse_cst",
            family=ToolFamily.INI,
            description="Parse 3DMigoto/XXMI INI into a byte-identical lossless CST + derived section/symbol index.",
            input_schema={
                "type": "object",
                "required": ["mod_root", "entry_ini"],
                "properties": {
                    "mod_root": {"type": "string"},
                    "entry_ini": {"type": "string"},
                    "include_companions": {"type": "boolean", "default": True},
                },
            },
            destructive=False,
            handler=ini_parse_cst,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="ini_lint_static",
            family=ToolFamily.INI,
            description="Run universal & declarative 5-game static lints (GIMI/SRMI/ZZMI/WWMI/EFMI) over lossless CST.",
            input_schema={
                "type": "object",
                "required": ["cst_handle", "game_id"],
                "properties": {
                    "cst_handle": {"type": "string"},
                    "game_id": {"type": "string"},
                    "gpu_vendor": {"type": "string", "default": "unknown"},
                    "target_api": {"type": "string", "default": "dx11"},
                },
            },
            destructive=False,
            handler=ini_lint_static,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="ini_audit_conflicts",
            family=ToolFamily.INI,
            description="Scan Mods/ tree using CST for cross-mod hash collisions (match_first_index aware) and multi-active-INI hazards.",
            input_schema={
                "type": "object",
                "required": ["mods_root", "game_id"],
                "properties": {
                    "mods_root": {"type": "string"},
                    "game_id": {"type": "string"},
                },
            },
            destructive=False,
            handler=ini_audit_conflicts,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="ini_audit_keybinds",
            family=ToolFamily.INI,
            description="Audit [Key*] bindings via CST for punctuation/numpad VK syntax, global hotkey collisions, condition-aware in-mod duplicates, and conflict-free adaptation suggestions.",
            input_schema={
                "type": "object",
                "required": ["mod_root", "game_id"],
                "properties": {
                    "mod_root": {"type": "string"},
                    "game_id": {"type": "string"},
                    "reserved_profile_path": {"type": "string"},
                },
            },
            destructive=False,
            handler=ini_audit_keybinds,
        )
    )

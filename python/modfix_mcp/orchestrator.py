"""Deterministic AI Repair Orchestrator & Actionable Playbook Generator (pure read-only / dry-run).

Chains F0 (host/core/cooldown gate) -> F1 (workspace/DRM) -> F2 (CST/5-game lint/conflicts) ->
F3 (hash catalog/DDS/buffer/shader) -> F5 (dry-run staged plans) into a single structured report
so an AI agent immediately knows *why* a mod is broken and *exact* next tool calls to fix it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .hash_risk import mod_collision_risk
from .keybind_engine import _extract_doc_key_sections, audit_key_sections
from .keybind_policy import REMAPPABLE_RULE_IDS
from .plugin_dedup import find_duplicate_copies, summarize_duplicate_copies
from .shader_registry import (
    annotate_conflicts_with_registry,
    load_shader_registry,
    recommended_canonical_fi,
)

if TYPE_CHECKING:
    from .server import ModfixContext

# Exact mapping from F2 static lint rule_ids -> F5 lossless CST patch_plan_ini operations
_LINT_RULE_TO_INI_OP: dict[str, str] = {
    "GIMI_NO_ORFIX_ON_FACE": "remove_face_orfix",
    "GIMI_FACE_PS_T0_LEGACY": "fix_gi_face_this",
    "GIMI_TEXFX_BEFORE_ORFIX": "fix_gi_texfx_order",
    "SRMI_3_2_POSITION_OVERRIDE_ACTIVE": "fix_srmi_3_2_position",
    "SRMI_3_2_ACTIVE_FLAG_IN_POSITION": "fix_srmi_3_2_position",
    "SRMI_3_2_CS_DRAW_TYPE_INVALID": "fix_srmi_3_2_cs_draw_type",
    "SRMI_3_2_CS_MISSING_DRAW_TYPE": "fix_srmi_3_2_cs_draw_type",
    "ZZMI_SLOTFIX_MISSING_REF": "fix_zzmi_slotfix_ref",
    "ZZMI_LEGACY_19291_PST7_CONFLICT": "fix_zzmi_remove_legacy_pst7",
    "WWMI_LEGACY_NAMESPACE": "fix_wwmi_v1_namespace",
    "WWMI_SLOT_MISSING_REF": "fix_wwmi_slot_ref",
    "EFMI_INTEL_RWSTRUCTUREDBUFFER": "fix_efmi_merged_skeleton_buffer",
    "EFMI_MERGED_SKELETON_LEGACY_BUFFER": "fix_efmi_merged_skeleton_buffer",
    "EFMI_NVIDIA_CONFIG_WITH_BONES_TYPE": "fix_efmi_nvidia_config_bones",
    "EFMI_OBSOLETE_BLACK_MOD_FIX": "fix_efmi_remove_black_mod_fix",
    "INI_ANALYSE_OPTIONS_RESIDUAL": "clean_analyse_options",
    "INI_MISSING_FILE_UNUSED": "prune_unused_missing_resources",
    # Plans under _MANAGED_ carry requires_human_confirm; tx refuses them without human_confirmed.
    "NRMM_OVERRULE_DOWNGRADE": "restore_nrmm_overrule",
    "NRMM_ERROR_MARKER_VS_BACKUP": "restore_nrmm_overrule",
}

# Ops whose plans always carry requires_human_confirm: never advertise them as P1_AUTO.
_CONFIRM_REQUIRED_INI_OPS: frozenset[str] = frozenset({"restore_nrmm_overrule"})

_LOSSLESS_SRGB_PAIRS: set[frozenset[str]] = {
    frozenset({"BC1_UNORM", "BC1_UNORM_SRGB"}),
    frozenset({"BC2_UNORM", "BC2_UNORM_SRGB"}),
    frozenset({"BC3_UNORM", "BC3_UNORM_SRGB"}),
    frozenset({"BC7_UNORM", "BC7_UNORM_SRGB"}),
    frozenset({"R8G8B8A8_UNORM", "R8G8B8A8_UNORM_SRGB"}),
}

_PRIORITY_ORDER = {
    "P0_BLOCKER": 0,
    "P1_AUTO": 1,
    "P2_CONFIRM": 2,
    "P3_EVIDENCE": 3,
    "P4_MANUAL": 4,
}


def _call_internal(ctx: ModfixContext, tool_name: str, **kwargs: Any) -> dict[str, Any]:
    return ctx.registry.get(tool_name).handler(**kwargs)


def _evaluate_patch_cooldown(
    patch_release_utc: str | None,
    cooldown_hours: float = 24.0,
) -> dict[str, Any]:
    if not patch_release_utc:
        return {"checked": False, "active": False, "cooldown_hours": cooldown_hours}
    raw = patch_release_utc.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    elapsed_hours = (datetime.now(UTC) - dt.astimezone(UTC)).total_seconds() / 3600.0
    active = 0.0 <= elapsed_hours < cooldown_hours
    remaining = round(max(0.0, cooldown_hours - elapsed_hours), 2) if active else 0.0
    return {
        "checked": True,
        "active": active,
        "patch_release_utc": patch_release_utc,
        "elapsed_hours": round(elapsed_hours, 2),
        "cooldown_hours": cooldown_hours,
        "remaining_hours": remaining,
    }


def _is_block_compressed_dds(fmt_name: str) -> bool:
    u = fmt_name.upper()
    return u.startswith(("BC", "DXT"))


def _infer_buffer_kind_and_stride(
    rel_path: str,
    byte_size: int,
    declared_meta: dict[str, Any] | None = None,
) -> tuple[str, int]:
    low = Path(rel_path).name.lower()
    ext = Path(rel_path).suffix.lower()
    if ext == ".ib":
        d_fmt = str((declared_meta or {}).get("format") or "").lower()
        if "r16" in d_fmt:
            return "index", 2
        if "r32" in d_fmt:
            return "index", 4
        stride = 4 if byte_size % 4 == 0 else (2 if byte_size % 2 == 0 else 4)
        return "index", stride

    d_stride = (declared_meta or {}).get("stride")
    d_fmt = str((declared_meta or {}).get("format") or "").lower()
    # Typed float/shader auxiliary buffers (e.g. Shaders/InteractionBlend*.buf with format=R32*_FLOAT) are generic, not skinning buffers
    if d_fmt and d_stride is None:
        return "generic", 4
    if "interaction" in low or "shapekey" in low or "morph" in low:
        return "generic", d_stride if isinstance(d_stride, int) and d_stride > 0 else 4

    if "position" in low:
        return "position", d_stride if isinstance(d_stride, int) and d_stride > 0 else 40
    if "blend" in low:
        if isinstance(d_stride, int) and d_stride > 0:
            return "blend", d_stride
        for cand in (32, 16, 8):
            if byte_size > 0 and byte_size % cand == 0:
                return "blend", cand
        return "blend", 32
    if "texcoord" in low or "color" in low:
        if isinstance(d_stride, int) and d_stride > 0:
            return "vertex_color", d_stride
        for cand in (12, 20, 28, 16):
            if byte_size > 0 and byte_size % cand == 0:
                return "vertex_color", cand
        return "vertex_color", 12
    return "generic", d_stride if isinstance(d_stride, int) and d_stride > 0 else 4


def _build_ai_summary(
    verdict: str,
    game_id: str,
    steps: list[dict[str, Any]],
    staged_plans: list[dict[str, Any]],
) -> str:
    if verdict == "blocked_drm":
        return "ABORT: DRM/encrypted/private-DLL boundary detected. Do NOT modify or attempt circumvention."
    if verdict == "host_frozen":
        return "FREEZE MOD WRITES: Resolve P0 host/core-lib or major-patch cooldown blockers first before patching any mod."
    if verdict == "healthy":
        return f"Healthy ({game_id}): Zero static INI, texture, buffer, shader, or conflict errors found."
    if verdict == "auto_fixable":
        plan_ids = ", ".join(p["plan_id"] for p in staged_plans[:4])
        return (
            f"Auto-fixable ({game_id}): {len(staged_plans)} dry-run plan(s) pre-staged [{plan_ids}]. "
            "Review diffs, apply via tx_apply_patch, then run verify_static_gate."
        )
    if verdict == "needs_human_confirm":
        return (
            f"Needs human confirmation ({game_id}): {len(steps)} action(s) include binary/texture-reencode/conflict-disable "
            "or risky steps. Present playbook options to user before calling tx_apply_patch(human_confirmed=True)."
        )
    return (
        f"Needs runtime evidence ({game_id}): Static evidence alone is insufficient. "
        "Enable dump family via mcp_scope_tools(enable_families=['dump']) and analyze FrameAnalysis."
    )


def diagnose_and_plan_mod(
    ctx: ModfixContext,
    mod_root: str,
    *,
    game_id: str | None = None,
    gpu_vendor: str = "unknown",
    target_api: str = "dx11",
    loader_root: str | None = None,
    mods_root: str | None = None,
    game_exe_dir: str | None = None,
    catalog_path: str | None = None,
    reserved_profile_path: str | None = None,
    patch_release_utc: str | None = None,
    cooldown_hours: float = 24.0,
    auto_stage_plans: bool = True,
) -> dict[str, Any]:
    """Run full read-only/dry-run diagnostic pipeline and return an AI-actionable Repair Playbook."""
    root_p = Path(mod_root).resolve()
    if not root_p.exists():
        raise FileNotFoundError(f"mod_root does not exist: {mod_root}")

    steps: list[dict[str, Any]] = []
    staged_plans: list[dict[str, Any]] = []
    step_seq = 0

    def add_step(
        priority: str,
        category: str,
        risk_tier: str,
        root_cause: str,
        recommended_tool: str | None,
        recommended_args: dict[str, Any] | None,
        rationale: str,
    ) -> None:
        nonlocal step_seq
        step_seq += 1
        steps.append(
            {
                "step_id": f"S{step_seq:02d}",
                "priority": priority,
                "category": category,
                "risk_tier": risk_tier,
                "root_cause": root_cause,
                "recommended_tool": recommended_tool,
                "recommended_args": recommended_args or {},
                "rationale": rationale,
            }
        )

    # 1. Scan workspace & DRM boundary first (read-only)
    scan = _call_internal(ctx, "mod_scan_workspace", mod_root=str(root_p), game_id=game_id)
    eff_game = (game_id or scan.get("inferred_game_id") or "generic").lower()
    if eff_game == "unknown":
        eff_game = "generic"

    if scan["protection_status"] == "unsupported_drm_protected":
        add_step(
            "P0_BLOCKER",
            "drm_boundary",
            "blocked_drm",
            f"Detected DRM / private DLL / obfuscated INI signal(s): {', '.join(scan['drm_signals'])}",
            None,
            None,
            "Hard invariant: abort immediately on encrypted/machine-locked/private-DLL mods without circumvention.",
        )
        return {
            "mod_root": str(root_p),
            "mod_name": root_p.name,
            "game_id": eff_game,
            "verdict": "blocked_drm",
            "ai_summary": _build_ai_summary("blocked_drm", eff_game, steps, staged_plans),
            "freeze_mod_writes": True,
            "major_patch_cooldown": _evaluate_patch_cooldown(patch_release_utc, cooldown_hours),
            "workspace_summary": {
                "structure": scan["workspace_structure"],
                "protection_status": scan["protection_status"],
                "drm_signals": scan["drm_signals"],
                "asset_count": scan["asset_count"],
            },
            "playbook_steps": steps,
            "staged_plans": staged_plans,
        }

    # 2. Host, Core-Lib & Major-Patch Cooldown Gate (F0)
    cooldown = _evaluate_patch_cooldown(patch_release_utc, cooldown_hours)
    host_freeze = False
    host_probe: dict[str, Any] | None = None
    core_audit: dict[str, Any] | None = None

    if cooldown["active"]:
        host_freeze = True
        add_step(
            "P0_BLOCKER",
            "host_env",
            "manual_host_action",
            (
                f"Major-patch cooldown active ({cooldown['elapsed_hours']}h since patch; "
                f"{cooldown['remaining_hours']}h remaining in {cooldown['cooldown_hours']}h window)."
            ),
            "env_probe_host",
            {"game_id": eff_game, "loader_root": loader_root or "<loader_root>"},
            "Avoid blindly rewriting mods during the first 12-30h after a major game patch while XXMI core updates stabilize.",
        )

    if loader_root:
        host_probe = _call_internal(
            ctx,
            "env_probe_host",
            game_id=eff_game,
            loader_root=loader_root,
            game_exe_dir=game_exe_dir,
        )
        if gpu_vendor == "unknown" and host_probe.get("primary_gpu_vendor", "unknown") != "unknown":
            gpu_vendor = host_probe["primary_gpu_vendor"]
        for warn in host_probe.get("preflight_warnings", []):
            add_step(
                "P4_MANUAL",
                "host_env",
                "manual_host_action",
                f"Host preflight [{warn['code']}]: {warn['message']}",
                None,
                None,
                "Fix host loader/graphics settings before attributing visual issues to mod files.",
            )

    if mods_root or game_exe_dir:
        core_audit = _call_internal(
            ctx,
            "env_audit_core_libs",
            game_id=eff_game,
            mods_root=mods_root or str(root_p.parent),
            game_exe_dir=game_exe_dir,
            loader_root=loader_root,
        )
        if core_audit.get("freeze_mod_writes"):
            host_freeze = True
            if core_audit.get("stale_game_dir_dlls"):
                add_step(
                    "P0_BLOCKER",
                    "host_env",
                    "manual_host_action",
                    f"Stale injector files in game_exe_dir: {core_audit['stale_game_dir_dlls']}",
                    None,
                    None,
                    "Remove stale d3d11.dll/dxgi.dll/d3dx.ini from the game binary folder before editing mods.",
                )
            if core_audit.get("singleton_violations"):
                add_step(
                    "P0_BLOCKER",
                    "host_env",
                    "manual_host_action",
                    f"Duplicate global singleton libs detected: {list(core_audit['singleton_violations'].keys())}",
                    None,
                    None,
                    "Global libraries (ORFix/RabbitFX/TexFx/EFMITTL/TTL/SlotFix/KatFX/NeonRookieFX) must exist once "
                    "in XXMI Core, not duplicated in Mods/.",
                )
            for fc in core_audit.get("foreign_content", []):
                if fc.get("freeze_mod_writes"):
                    add_step(
                        "P0_BLOCKER",
                        "host_env",
                        "manual_host_action",
                        f"Foreign {fc['category']} in Mods: {fc['rel_path']}",
                        None,
                        None,
                        fc["suggestion"],
                    )
        for cw in core_audit.get("core_compat_warnings", []):
            add_step(
                "P4_MANUAL",
                "host_env",
                "manual_host_action",
                f"Core compat [{cw['code']}]: {cw['message']}",
                None,
                None,
                cw.get("suggestion") or "",
            )

    if scan.get("non_idempotent_artifacts"):
        add_step(
            "P4_MANUAL",
            "host_env",
            "needs_human_confirm",
            f"Found {len(scan['non_idempotent_artifacts'])} non-idempotent external fixer artifact(s)/backup(s).",
            None,
            None,
            "Verify prior state before running non-idempotent binary steps (e.g. VG remap) to prevent double corruption.",
        )

    # 3. Single-pass O(N) INI CST parse, shared mod-level symbol table, 5-game lint & hash lookup (F2 + F3)
    all_inis = list(scan["entry_inis"]) + list(scan["companion_inis"])
    ini_diagnostics: list[dict[str, Any]] = []
    ini_handles: dict[str, str] = {}
    all_hashes: set[str] = set()
    ini_hashes_by_file: dict[str, set[str]] = {}
    mod_res_defs: set[str] = set()
    mod_cmd_defs: set[str] = set()
    mod_res_refs: set[str] = set()
    mod_res_files: dict[str, dict[str, Any]] = {}
    ini_declared_buf_meta: dict[str, dict[str, Any]] = {}

    for rel_ini in all_inis:
        parsed = _call_internal(
            ctx,
            "ini_parse_cst",
            mod_root=str(root_p),
            entry_ini=rel_ini,
            include_companions=False,
        )
        cst_h = parsed["cst_handle"]
        ini_handles[rel_ini] = cst_h
        syms = parsed.get("symbols", {})
        file_hashes = {h["hash"].lower() for h in syms.get("hashes", [])}
        ini_hashes_by_file[rel_ini] = file_hashes
        all_hashes.update(file_hashes)

        mod_res_defs.update(r.lower() for r in syms.get("resources_defined", []))
        mod_cmd_defs.update(c.lower() for c in syms.get("commandlists_defined", []))
        mod_cmd_defs.update(cs.lower() for cs in syms.get("custom_shaders_defined", []))
        for rref in syms.get("resources_referenced", []):
            rn = rref["name"].lower()
            mod_res_refs.add(rn)
            if rref.get("is_namespaced"):
                mod_res_refs.add(rn.split("\\")[-1])
        ini_dir = (root_p / rel_ini).parent
        for rkey, rmeta in syms.get("resource_files", {}).items():
            enriched_rmeta = {**rmeta, "ini_dir": str(ini_dir)}
            mod_res_files.setdefault(rkey, enriched_rmeta)
            fname = rmeta.get("filename")
            if fname:
                try:
                    buf_rel = (ini_dir / str(fname).replace("\\", "/")).resolve().relative_to(root_p).as_posix().lower()
                except ValueError:
                    buf_rel = None
                if buf_rel:
                    ini_declared_buf_meta[buf_rel] = rmeta

    # Share the single-pass mod-wide symbol table across all parsed INI handles before linting
    sorted_res_defs = sorted(mod_res_defs)
    sorted_cmd_defs = sorted(mod_cmd_defs)
    sorted_res_refs = sorted(mod_res_refs)
    for rel_ini in all_inis:
        cst_h = ini_handles[rel_ini]
        cache_entry = ctx.cst_cache[cst_h]
        cache_entry["companion_resources"] = sorted_res_defs
        cache_entry["companion_commandlists"] = sorted_cmd_defs
        cache_entry["companion_referenced_resources"] = sorted_res_refs
        cache_entry["companion_resource_files"] = mod_res_files

        lint = _call_internal(
            ctx,
            "ini_lint_static",
            cst_handle=cst_h,
            game_id=eff_game,
            gpu_vendor=gpu_vendor,
            target_api=target_api,
        )
        ini_diagnostics.extend(lint.get("diagnostics", []))

    # In-memory keybind audit across all parsed CST docs (zero extra disk reads)
    all_key_sections: list[dict[str, Any]] = []
    for rel_ini in all_inis:
        doc = ctx.cst_cache[ini_handles[rel_ini]]["doc"]
        all_key_sections.extend(_extract_doc_key_sections(doc, rel_ini))
    keybind_audit = audit_key_sections(
        all_key_sections,
        game_id=eff_game,
        rules_root=ctx.rules_root,
        reserved_profile_path=reserved_profile_path,
    )
    kb_diags_by_file: dict[str, list[dict[str, Any]]] = {}
    for kd in keybind_audit.get("diagnostics", []):
        kb_diags_by_file.setdefault(kd.get("file", ""), []).append(kd)

    # Hash catalog lookup
    outdated_hash_map: dict[str, str] = {}
    outdated_meta: dict[str, dict[str, Any]] = {}
    unknown_hashes: list[str] = []
    verified_current_hashes: list[str] = []
    cycle_hashes: list[str] = []
    if all_hashes:
        lookup = _call_internal(
            ctx,
            "hash_lookup_catalog",
            game_id=eff_game,
            hashes=sorted(all_hashes),
            catalog_path=catalog_path,
        )
        for m in lookup.get("matches", []):
            st = m["status"]
            if st == "outdated" and m.get("new_hash"):
                outdated_hash_map[m["old_hash"].lower()] = str(m["new_hash"]).lower()
                if m.get("hop_meta"):
                    outdated_meta[m["old_hash"].lower()] = {
                        "part_map": m.get("part_map"),
                        "source": "auto_candidate" if m.get("auto_unreviewed") else "catalog",
                        "reviewed": not m.get("auto_unreviewed"),
                    }
            elif st == "verified_current":
                verified_current_hashes.append(m["old_hash"].lower())
            elif st == "cycle_error":
                cycle_hashes.append(m["old_hash"].lower())
            else:
                unknown_hashes.append(m["old_hash"].lower())

    # Map INI diagnostics + hash migrations per INI file -> dry-run patch plans
    for rel_ini in all_inis:
        file_diags = [d for d in ini_diagnostics if d.get("file") == rel_ini]
        auto_ops: list[str] = []
        manual_diags: list[dict[str, Any]] = []
        for d in file_diags:
            rid = d["rule_id"]
            if rid in _LINT_RULE_TO_INI_OP:
                op = _LINT_RULE_TO_INI_OP[rid]
                if op not in auto_ops:
                    auto_ops.append(op)
            else:
                manual_diags.append(d)

        file_kb_diags = kb_diags_by_file.get(rel_ini, [])
        for kd in file_kb_diags:
            krid = kd["rule_id"]
            if krid == "KEY_PUNCT_OR_NUMPAD_VK" and "normalize_keybinds_vk" not in auto_ops:
                auto_ops.append("normalize_keybinds_vk")
            elif krid in REMAPPABLE_RULE_IDS and "remap_keybinds" not in auto_ops:
                auto_ops.append("remap_keybinds")
            elif krid == "KEY_MISSING_BINDING":
                add_step(
                    "P4_MANUAL",
                    "keybind_adapt",
                    "manual_host_action",
                    f"{rel_ini}:{kd.get('line')} [{krid}]: {kd['message']}",
                    None,
                    None,
                    "Add an explicit `key = ...` binding or comment out the unused [Key*] section.",
                )

        file_hash_map = {
            old_h: new_h
            for old_h, new_h in outdated_hash_map.items()
            if old_h in ini_hashes_by_file.get(rel_ini, set())
        }
        if file_hash_map and "migrate_hashes" not in auto_ops:
            auto_ops.append("migrate_hashes")
        file_migration_meta = {h: outdated_meta[h] for h in file_hash_map if h in outdated_meta}

        if auto_ops:
            cat = "hash_migration" if auto_ops == ["migrate_hashes"] else "ini_patch"
            if auto_stage_plans and not host_freeze:
                plan = _call_internal(
                    ctx,
                    "patch_plan_ini",
                    cst_handle=ini_handles[rel_ini],
                    game_id=eff_game,
                    operations=auto_ops,
                    hash_map=file_hash_map or None,
                    reserved_profile_path=reserved_profile_path,
                    **({"migration_meta": file_migration_meta} if file_migration_meta else {}),
                )
                if plan["status"] == "ready":
                    staged_plans.append(
                        {
                            "plan_id": plan["plan_id"],
                            "kind": "ini",
                            "rel_path": rel_ini,
                            "operations": auto_ops,
                            "requires_human_confirm": plan["requires_human_confirm"],
                            "idempotency_key": plan["idempotency_key"],
                            "unified_diff_preview": plan["unified_diff"][:1200],
                        }
                    )
                    plan_needs_confirm = bool(plan["requires_human_confirm"])
                    step_prio = "P2_CONFIRM" if plan_needs_confirm else "P1_AUTO"
                    step_kind = "needs_human_confirm" if plan_needs_confirm else "auto_fixable"
                    # Confirm-required plans keep only plan_id: tx_apply_patch refuses them until the
                    # caller passes human_confirmed=true after the user has reviewed the diff.
                    step_args: dict[str, Any] = {"plan_id": plan["plan_id"]}
                    if file_hash_map:
                        add_step(
                            step_prio,
                            "hash_migration",
                            step_kind,
                            f"{rel_ini}: {len(file_hash_map)} outdated hash(es) matched catalog migrations.",
                            "tx_apply_patch",
                            step_args,
                            "Pre-staged lossless CST hash migration ready for atomic apply + verify_static_gate.",
                        )
                    ini_only_ops = [op for op in auto_ops if op != "migrate_hashes"]
                    if ini_only_ops:
                        add_step(
                            step_prio,
                            "ini_patch",
                            step_kind,
                            f"{rel_ini}: {len(ini_only_ops)} static INI rule fix(es) staged ({', '.join(ini_only_ops)}).",
                            "tx_apply_patch",
                            step_args,
                            "Lossless CST patch preserves BOM, CRLF, inline `;`, and ShaderRegex blocks.",
                        )
            else:
                ops_need_confirm = any(op in _CONFIRM_REQUIRED_INI_OPS for op in auto_ops)
                add_step(
                    "P4_MANUAL" if host_freeze else ("P2_CONFIRM" if ops_need_confirm else "P1_AUTO"),
                    cat,
                    "manual_host_action"
                    if host_freeze
                    else ("needs_human_confirm" if ops_need_confirm else "auto_fixable"),
                    f"{rel_ini}: Recommended CST operations: {', '.join(auto_ops)}",
                    "patch_plan_ini",
                    {
                        "cst_handle": ini_handles[rel_ini],
                        "game_id": eff_game,
                        "operations": auto_ops,
                        **({"hash_map": file_hash_map} if file_hash_map else {}),
                        **({"migration_meta": file_migration_meta} if file_migration_meta else {}),
                    },
                    "Generate dry-run CST patch plan once host blockers are cleared.",
                )

        for md in manual_diags:
            rid = md["rule_id"]
            if rid == "WWMI_BLENDER_4_2_EXPORT_WARNING":
                add_step(
                    "P2_CONFIRM",
                    "mesh_blender",
                    "needs_human_confirm",
                    f"{rel_ini}:{md.get('line')}: {md['message']}",
                    "patch_plan_mesh_blender",
                    {
                        "mod_root": str(root_p),
                        "game_id": eff_game,
                        "operation": "reexport_validate",
                        "blender_version": "4.1.1",
                    },
                    "Re-validate/re-export mesh with a non-4.2 Blender version to eliminate WWMI export corruption.",
                )
            elif rid == "EFMI_CROSSIB_VB2_STRIDE_INVALID":
                add_step(
                    "P2_CONFIRM",
                    "buffer_patch",
                    "needs_human_confirm",
                    f"{rel_ini}:{md.get('line')}: {md['message']}",
                    "patch_plan_buffer",
                    {"mod_root": str(root_p), "game_id": eff_game, "action": "reorder_stride"},
                    "Align non-merged cross-IB vb2 stride to EFMI contract ([12, 4]).",
                )
            elif rid == "INI_IB_OUT_OF_BOUNDS":
                add_step(
                    "P2_CONFIRM",
                    "ini_patch",
                    "needs_human_confirm",
                    f"{rel_ini}:{md.get('line')} [{rid}]: {md['message']}",
                    "patch_plan_ini",
                    {
                        "cst_handle": ini_handles[rel_ini],
                        "game_id": eff_game,
                        "operations": ["fix_ib_drawindexed_clamp"],
                    },
                    "Clamp out-of-bounds drawindexed count to on-disk .ib capacity with human confirmation.",
                )
            else:
                sev = md.get("severity", "warning")
                add_step(
                    "P2_CONFIRM" if sev in ("error", "critical") else "P4_MANUAL",
                    "ini_patch",
                    "needs_human_confirm" if sev in ("error", "critical") else "manual_host_action",
                    f"{rel_ini}:{md.get('line')} [{rid}]: {md['message']}",
                    None,
                    None,
                    "Inspect INI section manually or gather additional asset/dump context before modifying.",
                )

    # 4. DDS Texture inspection (fast 148B header mode in orchestrator -> optional auto DX10 sRGB staging)
    dds_assets = [a for a in scan["assets"] if a["ext"] == ".dds"]
    tex_issues = 0
    if dds_assets:
        dds_paths = [str(root_p / a["path"]) for a in dds_assets]
        tex_rep = _call_internal(
            ctx,
            "tex_inspect_dds",
            file_paths=dds_paths,
            game_id=eff_game,
            fast_header_only=True,
        )
        for a, tinfo in zip(dds_assets, tex_rep.get("textures", []), strict=True):
            rel = a["path"]
            violations = tinfo.get("color_space_violations") or []
            if not tinfo.get("valid_magic") or tinfo.get("truncated_payload"):
                tex_issues += 1
                add_step(
                    "P2_CONFIRM",
                    "texture_patch",
                    "needs_human_confirm",
                    f"{rel}: Invalid or truncated DDS payload.",
                    None,
                    None,
                    "Re-acquire or re-export the corrupted DDS texture from source asset.",
                )
                continue
            if violations:
                tex_issues += 1
                v0 = violations[0]
                cur_fmt = str(tinfo.get("dxgi_format_name", "")).upper()
                exp_fmt = str(v0.get("expected_format", "")).upper()
                if (
                    tinfo.get("header_kind") == "dx10"
                    and frozenset({cur_fmt, exp_fmt}) in _LOSSLESS_SRGB_PAIRS
                ):
                    if auto_stage_plans and not host_freeze:
                        tplan = _call_internal(
                            ctx,
                            "patch_plan_texture",
                            mod_root=str(root_p),
                            rel_path=rel,
                            game_id=eff_game,
                            action="fix_dx10_srgb_header",
                            target_format=exp_fmt,
                        )
                        if tplan["status"] == "ready":
                            staged_plans.append(
                                {
                                    "plan_id": tplan["plan_id"],
                                    "kind": "texture_dx10_header",
                                    "rel_path": rel,
                                    "operations": [f"dx10_header:{cur_fmt}->{exp_fmt}"],
                                    "requires_human_confirm": tplan["requires_human_confirm"],
                                    "idempotency_key": tplan["idempotency_key"],
                                }
                            )
                            add_step(
                                "P1_AUTO",
                                "texture_patch",
                                "auto_fixable",
                                f"{rel}: DX10 color-space mismatch ({cur_fmt} -> {exp_fmt} for {v0['role']}).",
                                "tx_apply_patch",
                                {"plan_id": tplan["plan_id"]},
                                "Lossless zero-recompression DX10 header fix pre-staged.",
                            )
                    else:
                        add_step(
                            "P1_AUTO",
                            "texture_patch",
                            "auto_fixable",
                            f"{rel}: DX10 color-space mismatch ({cur_fmt} -> {exp_fmt}).",
                            "patch_plan_texture",
                            {
                                "mod_root": str(root_p),
                                "rel_path": rel,
                                "game_id": eff_game,
                                "action": "fix_dx10_srgb_header",
                                "target_format": exp_fmt,
                            },
                            "Zero-recompression DX10 sRGB/Linear header patch.",
                        )
                else:
                    add_step(
                        "P2_CONFIRM",
                        "texture_patch",
                        "needs_human_confirm",
                        f"{rel}: Format {cur_fmt} violates {eff_game} {v0['role']} contract ({exp_fmt}); requires re-encode.",
                        "patch_plan_texture",
                        {
                            "mod_root": str(root_p),
                            "rel_path": rel,
                            "game_id": eff_game,
                            "action": "plan_texconv_reencode",
                            "target_format": exp_fmt,
                            "execute_in_staging": True,
                        },
                        "Re-encode via DirectXTex texconv inside session staging, then apply via tx_apply_patch.",
                    )
            fmt_for_b4 = str(tinfo.get("dxgi_format_name", ""))
            block4_hazard = _is_block_compressed_dds(fmt_for_b4) and not tinfo.get("block4_ok")
            if tinfo.get("oversized_32mb") or block4_hazard:
                tex_issues += 1
                add_step(
                    "P2_CONFIRM",
                    "texture_patch",
                    "needs_human_confirm",
                    f"{rel}: DDS geometry/size hazard (format={fmt_for_b4}, block4_ok={tinfo.get('block4_ok')}, oversized_32mb={tinfo.get('oversized_32mb')}).",
                    "patch_plan_texture",
                    {
                        "mod_root": str(root_p),
                        "rel_path": rel,
                        "game_id": eff_game,
                        "action": "plan_texconv_reencode",
                    },
                    "Re-encode texture to block4-aligned dimensions with mipmaps.",
                )

    # 5. Binary buffer inspection (Position / Blend / Index / VertexColor / EFMI ShapeKeys)
    buf_assets = [a for a in scan["assets"] if a["ext"] in (".buf", ".ib")]
    buf_issues = 0
    shapekey_checked_dirs: set[Path] = set()
    for a in buf_assets:
        rel = a["path"]
        full = root_p / rel
        declared = ini_declared_buf_meta.get(rel.lower())
        kind, stride = _infer_buffer_kind_and_stride(rel, a["size"], declared_meta=declared)
        sk_dir: str | None = None
        if (
            eff_game == "efmi"
            and full.parent not in shapekey_checked_dirs
            and (full.parent / "ShapeKeyBatchConfigs.buf").exists()
        ):
            sk_dir = str(full.parent)
            shapekey_checked_dirs.add(full.parent)
        brep = _call_internal(
            ctx,
            "buf_inspect_binary",
            file_path=str(full),
            stride=stride,
            buffer_kind=kind,
            game_id=eff_game,
            efmi_shapekey_dir=sk_dir,
        )
        if not brep["alignment"]["aligned"]:
            buf_issues += 1
            add_step(
                "P2_CONFIRM",
                "buffer_patch",
                "needs_human_confirm",
                f"{rel}: Buffer byte length ({a['size']}) is not aligned to inferred stride {stride}.",
                "buf_inspect_binary",
                {"file_path": str(full), "stride": stride, "buffer_kind": kind},
                "Confirm stride in INI [Resource*] section; misaligned buffers cause severe vertex explosion.",
            )
        blend_sum = brep.get("blend_summary")
        if blend_sum and (blend_sum.get("exceeds_bone_palette") or blend_sum.get("bad_weight_sum_count", 0) > 0):
            buf_issues += 1
            add_step(
                "P2_CONFIRM",
                "mesh_blender",
                "needs_human_confirm",
                (
                    f"{rel}: Blend buffer issue (max_vg={blend_sum.get('max_vg')}, "
                    f"exceeds_palette={blend_sum.get('exceeds_bone_palette')}, "
                    f"bad_weights={blend_sum.get('bad_weight_sum_count')})."
                ),
                "patch_plan_mesh_blender",
                {"mod_root": str(root_p), "game_id": eff_game, "operation": "normalize_weights"},
                "Normalize bone weights or apply verified VG remap via patch_plan_buffer(action='vg_remap').",
            )
        vc_sum = brep.get("vertex_color_summary")
        if vc_sum and vc_sum.get("outline_warning"):
            buf_issues += 1
            add_step(
                "P2_CONFIRM",
                "buffer_patch",
                "needs_human_confirm",
                f"{rel}: {vc_sum['outline_warning']}",
                "patch_plan_buffer",
                {
                    "mod_root": str(root_p),
                    "rel_path": rel,
                    "game_id": eff_game,
                    "action": "set_vertex_color_channel",
                    "stride": stride,
                    "color_channel": vc_sum.get("outline_channel") or "A",
                    "color_value": 100,
                },
                "Adjust outline vertex color channel with human confirmation.",
            )
        sk_sum = brep.get("efmi_shapekeys")
        if sk_sum and (not sk_sum.get("batch_configs_valid") or not sk_sum.get("offsets_valid")):
            buf_issues += 1
            add_step(
                "P2_CONFIRM",
                "buffer_patch",
                "needs_human_confirm",
                f"EFMI ShapeKey trio validation failed in {sk_dir}.",
                "patch_plan_buffer",
                {
                    "mod_root": str(root_p),
                    "rel_path": "ShapeKeyBatchConfigs.buf",
                    "game_id": "efmi",
                    "action": "fix_efmi_shapekey_batch_start",
                    "stride": 560,
                },
                "Verify 560B ShapeKeyBatchConfigs.buf, stride-4 VertexIds, and stride-6 FP16 VertexOffsets.",
            )

    # 6. Shader BOM / bytecode inspection
    shader_assets = [a for a in scan["assets"] if a["ext"] in (".hlsl", ".txt", ".asm", ".bin", ".dxbc", ".dxil")]
    shader_bom_issues = 0
    if shader_assets:
        srep = _call_internal(
            ctx,
            "shader_inspect_bytecode",
            file_paths=[str(root_p / a["path"]) for a in shader_assets],
        )
        for a, sinfo in zip(shader_assets, srep.get("shaders", []), strict=True):
            if sinfo.get("x3000_bom_risk"):
                shader_bom_issues += 1
                add_step(
                    "P2_CONFIRM",
                    "shader_patch",
                    "needs_human_confirm",
                    f"{a['path']}: UTF BOM detected ({sinfo.get('bom_kind')}); triggers fxc/3DMigoto error X3000.",
                    None,
                    None,
                    "Strip BOM and re-save shader as plain UTF-8 without BOM.",
                )

    # 7. Cross-mod conflict audit when mods_root is supplied
    mod_conflicts: list[dict[str, Any]] = []
    mod_shader_fi_conflicts: list[dict[str, Any]] = []
    if mods_root:
        mods_p = Path(mods_root).resolve()
        conflict_rep = _call_internal(ctx, "ini_audit_conflicts", mods_root=str(mods_p), game_id=eff_game)
        try:
            mod_rel_prefix = root_p.relative_to(mods_p).as_posix().lower() + "/"
        except ValueError:
            mod_rel_prefix = ""
        for h, info in conflict_rep.get("hash_collisions", {}).items():
            files = info.get("files", [])
            if not mod_rel_prefix or any(f.lower().startswith(mod_rel_prefix) for f in files):
                mod_conflicts.append({"hash": h, "files": files})
                add_step(
                    "P2_CONFIRM",
                    "conflict_resolution",
                    "needs_human_confirm",
                    f"Cross-mod hash collision on {h} across: {', '.join(files)}",
                    "patch_plan_ini",
                    {
                        "cst_handle": next(iter(ini_handles.values()), "<cst_handle>"),
                        "game_id": eff_game,
                        "operations": ["disable_conflicting_mod"],
                    },
                    "Non-destructively rename one colliding mod INI to DISABLED_* (never delete).",
                )
        _reg = load_shader_registry(ctx.rules_root, eff_game)
        annotate_conflicts_with_registry(conflict_rep.get("shader_filter_index_conflicts", {}), _reg)
        for sh, sinfo in conflict_rep.get("shader_filter_index_conflicts", {}).items():
            files = sinfo.get("files", [])
            if not mod_rel_prefix or any(f.lower().startswith(mod_rel_prefix) for f in files):
                distinct = sinfo.get("distinct_filter_indices", [])
                canonical_fi, _basis = recommended_canonical_fi(sh, distinct, _reg)
                fi_args: dict[str, Any] = {
                    "cst_handle": next(iter(ini_handles.values()), "<cst_handle>"),
                    "game_id": eff_game,
                    "operations": ["link_shader_filter_index"],
                }
                if canonical_fi is None:
                    # Not in the registry: keep the old caller-map fallback.
                    canonical_fi = distinct[0] if distinct else "100"
                    fi_args["filter_index_map"] = {sh: canonical_fi}
                mod_shader_fi_conflicts.append(
                    {"shader_hash": sh, "distinct_filter_indices": distinct, "files": files}
                )
                add_step(
                    "P2_CONFIRM",
                    "conflict_resolution",
                    "needs_human_confirm",
                    f"ShaderOverride filter_index conflict on {sh} ({distinct}) across: {', '.join(files)}",
                    "patch_plan_ini",
                    fi_args,
                    "Remap to the registry canonical filter_index (declaration + vs/ps refs across all INIs); "
                    "allow_duplicate_hash=overrule only suppresses the warning and does not stop fi overwrites.",
                )

    # 8. If unknown hashes remain and no catalog migration/verified hit covered them, guide dump workflow
    if unknown_hashes and not outdated_hash_map and not verified_current_hashes and (
        ini_diagnostics or tex_issues or buf_issues
    ):
        add_step(
            "P3_EVIDENCE",
            "runtime_evidence",
            "needs_runtime_evidence",
            f"{len(unknown_hashes)} hash(es) not found in local catalog/verified baseline: {unknown_hashes[:5]}",
            "mcp_scope_tools",
            {"enable_families": ["dump"]},
            "If mod still fails in-game after static fixes, capture FrameAnalysis and run dump_parse_frame_analysis + dump_match_geometry.",
        )

    steps.sort(key=lambda s: _PRIORITY_ORDER.get(s["priority"], 99))

    # Determine overall verdict
    if host_freeze:
        verdict = "host_frozen"
    elif any(s["risk_tier"] == "needs_human_confirm" for s in steps):
        verdict = "needs_human_confirm"
    elif staged_plans or any(s["risk_tier"] == "auto_fixable" for s in steps):
        verdict = "auto_fixable"
    elif any(s["risk_tier"] == "needs_runtime_evidence" for s in steps):
        verdict = "needs_runtime_evidence"
    else:
        verdict = "healthy"

    return {
        "mod_root": str(root_p),
        "mod_name": root_p.name,
        "game_id": eff_game,
        "gpu_vendor": gpu_vendor,
        "verdict": verdict,
        "ai_summary": _build_ai_summary(verdict, eff_game, steps, staged_plans),
        "freeze_mod_writes": host_freeze,
        "major_patch_cooldown": cooldown,
        "workspace_summary": {
            "structure": scan["workspace_structure"],
            "protection_status": scan["protection_status"],
            "entry_inis": scan["entry_inis"],
            "companion_inis": scan["companion_inis"],
            "asset_count": scan["asset_count"],
            "manager_markers_found": scan["manager_markers_found"],
            "intrusive_manager_tags_found": scan["intrusive_manager_tags_found"],
        },
        "diagnostics_summary": {
            "ini_error_count": sum(1 for d in ini_diagnostics if d.get("severity") in ("error", "critical")),
            "ini_warning_count": sum(1 for d in ini_diagnostics if d.get("severity") == "warning"),
            "rule_id_counts": {
                rid: sum(1 for d in ini_diagnostics if d.get("rule_id") == rid)
                for rid in sorted({d.get("rule_id") for d in ini_diagnostics if d.get("rule_id")})
            },
            "hashes_total": len(all_hashes),
            "hashes_verified_current": len(verified_current_hashes),
            "hashes_outdated": len(outdated_hash_map),
            "hashes_unknown": len(unknown_hashes),
            "hashes_cycle_error": len(cycle_hashes),
            "texture_issue_count": tex_issues,
            "buffer_issue_count": buf_issues,
            "shader_bom_issue_count": shader_bom_issues,
            "keybind_issue_count": keybind_audit.get("diagnostic_count", 0),
            "conflict_count": len(mod_conflicts),
            "shader_filter_index_conflict_count": len(mod_shader_fi_conflicts),
        },
        "keybind_summary": {
            "keybind_count": keybind_audit.get("keybind_count", 0),
            "diagnostic_count": keybind_audit.get("diagnostic_count", 0),
            "diagnostics": keybind_audit.get("diagnostics", [])[:20],
        },
        "playbook_steps": steps,
        "staged_plans": staged_plans,
        "conflicts": mod_conflicts,
        "shader_filter_index_conflicts": mod_shader_fi_conflicts,
    }


def _discover_mod_dirs(mods_root: Path) -> list[Path]:
    """Find active mod directories under mods_root, expanding NRMM `_MANAGED_/<group>/<mod>` two-level layouts."""
    discovered: list[Path] = []
    for child in sorted(mods_root.iterdir()):
        if not child.is_dir():
            continue
        name = child.name
        if name.upper().startswith("DISABLED") or name.startswith("."):
            continue
        if name.upper() == "_MANAGED_":
            for group_dir in sorted(child.iterdir()):
                if (
                    not group_dir.is_dir()
                    or group_dir.name.startswith(".")
                    or group_dir.name.upper().startswith("DISABLED")
                ):
                    continue
                for mod_dir in sorted(group_dir.iterdir()):
                    if (
                        not mod_dir.is_dir()
                        or mod_dir.name.startswith(".")
                        or mod_dir.name.upper().startswith("DISABLED")
                    ):
                        continue
                    if any(p.is_file() for p in mod_dir.rglob("*")):
                        discovered.append(mod_dir)
            continue
        # Only treat directories that contain at least one file as mod folders
        if any(p.is_file() for p in child.rglob("*")):
            discovered.append(child)
    return discovered


def diagnose_mods_batch(
    ctx: ModfixContext,
    mods_root: str,
    *,
    game_id: str | None = None,
    gpu_vendor: str = "unknown",
    loader_root: str | None = None,
    game_exe_dir: str | None = None,
    catalog_path: str | None = None,
    patch_release_utc: str | None = None,
    cooldown_hours: float = 24.0,
) -> dict[str, Any]:
    """Batch-audit an entire Mods/ tree into compact per-mod verdicts + global conflicts & host status."""
    mods_p = Path(mods_root).resolve()
    if not mods_p.exists():
        raise FileNotFoundError(f"mods_root does not exist: {mods_root}")

    eff_game = (game_id or "generic").lower()
    core_audit = _call_internal(
        ctx,
        "env_audit_core_libs",
        game_id=eff_game,
        mods_root=str(mods_p),
        game_exe_dir=game_exe_dir,
        loader_root=loader_root,
    )
    conflict_rep = _call_internal(
        ctx,
        "ini_audit_conflicts",
        mods_root=str(mods_p),
        game_id=eff_game,
    )
    cooldown = _evaluate_patch_cooldown(patch_release_utc, cooldown_hours)

    mod_dirs = _discover_mod_dirs(mods_p)
    collisions = conflict_rep.get("hash_collisions", {})

    mod_summaries: list[dict[str, Any]] = []
    verdict_counts: dict[str, int] = {}

    for mdir in mod_dirs:
        rep = diagnose_and_plan_mod(
            ctx,
            str(mdir),
            game_id=game_id,
            gpu_vendor=gpu_vendor,
            catalog_path=catalog_path,
            patch_release_utc=patch_release_utc,
            cooldown_hours=cooldown_hours,
            auto_stage_plans=False,
        )
        prefix = mdir.relative_to(mods_p).as_posix().lower() + "/"
        mod_coll = [
            h
            for h, info in collisions.items()
            if any(f.lower().startswith(prefix) for f in info.get("files", []))
        ]
        mod_risk = mod_collision_risk(collisions, mod_coll)
        verdict = rep["verdict"]
        if core_audit.get("freeze_mod_writes") and verdict not in ("blocked_drm", "healthy"):
            verdict = "host_frozen"
        elif mod_risk["actionable_hashes"] and verdict == "healthy":
            # Same-group NRMM variants, shared components and default-off gated overrides stay healthy.
            verdict = "needs_human_confirm"

        verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1
        top_action = rep["playbook_steps"][0]["root_cause"] if rep["playbook_steps"] else None
        mod_summaries.append(
            {
                "mod_name": mdir.name,
                "mod_root": str(mdir),
                "game_id": rep["game_id"],
                "verdict": verdict,
                "step_count": len(rep["playbook_steps"]),
                "conflict_count": len(mod_coll),
                "colliding_hashes": mod_coll,
                "collision_risk_classes": mod_risk["risk_classes"],
                "top_issue": top_action,
            }
        )

    try:
        duplicate_copies = summarize_duplicate_copies(find_duplicate_copies(mods_p, rules_root=ctx.rules_root))
    except OSError as exc:
        duplicate_copies = {"error": f"duplicate_copies_unavailable: {exc}"}

    return {
        "mods_root": str(mods_p),
        "game_id": eff_game,
        "freeze_mod_writes": bool(core_audit.get("freeze_mod_writes") or cooldown.get("active")),
        "major_patch_cooldown": cooldown,
        "core_lib_audit": core_audit,
        "hash_collision_count": conflict_rep.get("hash_collision_count", 0),
        "hash_collisions": collisions,
        "hash_risk_summary": conflict_rep.get("hash_risk_summary"),
        "duplicate_copies": duplicate_copies,
        "mod_count": len(mod_summaries),
        "verdict_counts": verdict_counts,
        "mods": mod_summaries,
    }

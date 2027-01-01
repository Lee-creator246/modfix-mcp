"""Family 1: Mod workspace inventory, protection boundary detection, and runtime log slicing (P0)."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..contracts import ToolFamily
from ..orchestrator import diagnose_and_plan_mod, diagnose_mods_batch
from ..registry import ToolSpec
from ..structure_audit import audit_mod_folder_structure
from ..text_codec import decode_text_lenient
from ..verified_ledger import compact_batch_report, run_ledger_batch_audit

if TYPE_CHECKING:
    from ..server import ModfixContext

DRM_EXTENSIONS = {".enc", ".locked", ".hwid"}
DRM_DLL_NAMES = {"d3d11.dll", "dxgi.dll", "nvapi64.dll"}

_SEVENZ_MAGIC = b"7z\xbc\xaf\x27\x1c"
_SEVENZ_AES_CODEC_ID = b"\x06\xf1\x07\x01"

_NON_IDEMPOTENT_FIXER_PATTERNS: list[tuple[str, str]] = [
    ("genshin_swap_global_cn", "Known non-idempotent GIMI swap script; re-running may corrupt buffers/INI."),
    ("genshin_merge_mods", "Known GIMI merge script artifact; avoid re-running without rollback."),
    ("gi-facefix", "CC BY-NC-ND 4.0 / non-idempotent FaceFix artifact; inspect before re-patching."),
    ("orfix_for_complex_mods", "Root-level ORFix fixer footprint; verify face/slot overrides."),
    ("hsr_convert_c", "Known non-idempotent SRMI multi-instance converter; avoid blind re-run."),
    ("universal_mod_fixer", "Known non-idempotent fixer that can break toggles."),
    ("hsr_fix.py", "Known external SRMI fixer (CC BY-NC-ND 4.0); verify baseline before patching."),
    ("jane.remapper", "Non-idempotent ZZMI VG remapper (double run corrupts Blend.buf)."),
    ("dialyn.remapper", "Non-idempotent ZZMI VG remapper (double run corrupts Blend.buf)."),
    ("wuwa_mod_fixer", "External GPL-3.0 WWMI fixer footprint; verify rollback before re-applying."),
    ("wojufixer", "External AGPL-3.0 WWMI fixer footprint; verify rollback before re-applying."),
    ("blackmodfix", "Obsolete EFMI 1.3 Black Mod Fix artifact; may stall shader loading."),
    ("efmi_black_fix", "Obsolete EFMI 1.3 Black Mod Fix artifact; may stall shader loading."),
    ("endfield-mod-repair", "External EFMI CLI (exit code 4 may still partially mutate disk; verify SHA-256)."),
    ("endfield_mod_repair", "External EFMI CLI (exit code 4 may still partially mutate disk; verify SHA-256)."),
]

_RESIDUAL_BACKUP_SUFFIXES = {".bak", ".orig"}

_LOG_ERROR_CATEGORIES: list[tuple[str, tuple[str, ...]]] = [
    ("missing_file", ("Error opening", "File not found")),
    ("duplicate_entry", ("WARNING: Duplicate", "Duplicate section")),
    ("scope_unbalanced", ("scope unbalanced", "unmatched endif")),
    ("unrecognised_entry", ("Unrecognised entry", "Unrecognized entry")),
    ("shader_compile", ("error X3000", "error X3004", "error X3013", "Compilation failed")),
    ("texture_mismatch", ("RecreateCompatibleTexture", "FNV hash =")),
    ("crash_code", ("0xc0e90002", "0xc0000005", "ACCESS_VIOLATION")),
]


def _load_manager_config(rules_root: Path) -> tuple[list[str], list[str]]:
    p = rules_root / "managers" / "known_markers.json"
    if not p.exists():
        return (
            [".JASM_", "nhd.json", "_emm_notes.json", "EFMI-MCP", "_MANAGED_"],
            ["_MANAGED_", "$managed_slot_id"],
        )
    data = json.loads(p.read_text(encoding="utf-8"))
    return list(data.get("ignored_markers", [])), list(data.get("intrusive_manager_tags", []))


def _is_binary_or_encrypted_ini(raw: bytes) -> bool:
    """Detect obfuscated/binary-encrypted INI files (NUL bytes or invalid non-UTF8/UTF16 text)."""
    if not raw:
        return False
    # Allow standard UTF-16 BOM text files, otherwise NUL bytes indicate binary/encrypted payload
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            raw.decode("utf-16")
            return False
        except UnicodeDecodeError:
            return True
    if b"\x00" in raw:
        return True
    try:
        raw.decode("utf-8")
        return False
    except UnicodeDecodeError:
        # Try cp1252/gbk heuristic: high ratio of control bytes means binary/encrypted
        ctrl = sum(1 for b in raw[:512] if b < 9 or (13 < b < 32))
        return ctrl > max(4, len(raw[:512]) // 20)


def _infer_game_id(ini_texts: list[str]) -> str:
    joined = "\n".join(ini_texts).lower()
    if "commandlist\\zzmi\\" in joined or "resource\\zzmi\\" in joined:
        return "zzmi"
    if "resourcemergedskeletondatarw" in joined or "efmittl" in joined or "efmi" in joined:
        return "efmi"
    if "wwmi" in joined or "commandlist\\wwmiv1\\" in joined:
        return "wwmi"
    if "commandlist\\global\\orfix\\" in joined or "orfix" in joined or "texfx" in joined:
        return "gimi"
    if "rabbitfx" in joined or "positioncs" in joined or "srmi" in joined:
        return "srmi"
    return "unknown"


def _inspect_encrypted_archive(suffix: str, raw: bytes) -> str | None:
    """Return encryption reason if a .zip or .7z archive is password-encrypted, else None."""
    if suffix == ".zip":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                for info in zf.infolist():
                    if info.flag_bits & 0x1:
                        return "zip_encrypted_entry"
        except zipfile.BadZipFile:
            return None
    elif suffix == ".7z" and raw.startswith(_SEVENZ_MAGIC) and _SEVENZ_AES_CODEC_ID in raw:
        return "7z_aes_encrypted"
    return None


def _detect_non_idempotent_file(rel: str, suffix: str, name_low: str) -> dict[str, str] | None:
    if suffix in _RESIDUAL_BACKUP_SUFFIXES or name_low.endswith("_backup.ini") or name_low.startswith("backup_"):
        return {
            "path": rel,
            "pattern": "backup_residual",
            "warning": "Residual backup file from an external fixer/edit detected; verify whether mod was already patched before re-applying non-idempotent steps.",
        }
    rel_low = rel.lower()
    for pat, msg in _NON_IDEMPOTENT_FIXER_PATTERNS:
        if pat in rel_low:
            return {"path": rel, "pattern": pat, "warning": msg}
    return None


def _classify_log_line(line: str) -> str | None:
    for cat, keywords in _LOG_ERROR_CATEGORIES:
        if any(kw in line for kw in keywords):
            return cat
    return None


def register(ctx: ModfixContext) -> None:
    def mod_scan_workspace(
        mod_root: str,
        game_id: str | None = None,
        include_disabled: bool = False,
    ) -> dict[str, Any]:
        root = Path(mod_root)
        if not root.exists():
            raise FileNotFoundError(f"mod_root does not exist: {mod_root}")

        markers, intrusive_tags = _load_manager_config(ctx.rules_root)
        entry_inis: list[str] = []
        companion_inis: list[str] = []
        manager_markers_found: list[str] = []
        intrusive_tags_found: set[str] = set()
        drm_signals: list[str] = []
        encrypted_archives: list[dict[str, Any]] = []
        non_idempotent_artifacts: list[dict[str, str]] = []
        assets: list[dict[str, Any]] = []
        ini_texts: list[str] = []

        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if not include_disabled and any(
                part.upper().startswith("DISABLED") for part in p.relative_to(root).parts
            ):
                continue
            if any(m.lower() in rel.lower() for m in markers):
                manager_markers_found.append(rel)
                continue

            suffix = p.suffix.lower()
            name_low = p.name.lower()
            if suffix in DRM_EXTENSIONS or name_low in DRM_DLL_NAMES:
                drm_signals.append(rel)

            raw = p.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()

            if suffix in (".zip", ".7z"):
                enc_reason = _inspect_encrypted_archive(suffix, raw)
                if enc_reason:
                    encrypted_archives.append(
                        {"path": rel, "format": suffix.lstrip("."), "reason": enc_reason}
                    )

            artifact_hit = _detect_non_idempotent_file(rel, suffix, name_low)
            if artifact_hit is not None:
                non_idempotent_artifacts.append(artifact_hit)

            if suffix == ".ini":
                if _is_binary_or_encrypted_ini(raw):
                    drm_signals.append(f"{rel} (binary/obfuscated INI)")
                else:
                    txt, _enc = decode_text_lenient(raw)
                    ini_texts.append(txt)
                    txt_low = txt.lower()
                    for tag in intrusive_tags:
                        if tag.lower() in txt_low:
                            intrusive_tags_found.add(tag)
                    for pat, msg in _NON_IDEMPOTENT_FIXER_PATTERNS:
                        if pat in txt_low and not any(
                            a["path"] == rel and a["pattern"] == pat
                            for a in non_idempotent_artifacts
                        ):
                            non_idempotent_artifacts.append(
                                {"path": rel, "pattern": pat, "warning": msg}
                            )
                if p.parent == root:
                    entry_inis.append(rel)
                else:
                    companion_inis.append(rel)
            assets.append({"path": rel, "ext": suffix, "size": len(raw), "sha256": sha})

        inferred = _infer_game_id(ini_texts)
        total_inis = len(entry_inis) + len(companion_inis)
        has_buffers = any(a["ext"] in (".buf", ".ib") for a in assets)
        has_textures = any(a["ext"] == ".dds" for a in assets)
        if total_inis == 0:
            if encrypted_archives:
                structure = "encrypted_archive_only"
            else:
                structure = "empty" if not assets else "assets_only"
        elif total_inis == 1 and has_textures and not has_buffers:
            structure = "texture_only"
        elif total_inis > 1:
            structure = "merged_multi_ini"
        else:
            structure = "single_mod"

        protection_status = "unsupported_drm_protected" if drm_signals else "clean"
        return {
            "mod_root": str(root.resolve()),
            "game_id": game_id or inferred,
            "inferred_game_id": inferred,
            "workspace_structure": structure,
            "protection_status": protection_status,
            "drm_signals": drm_signals,
            "encrypted_archives": encrypted_archives,
            "non_idempotent_artifacts": non_idempotent_artifacts,
            "entry_inis": entry_inis,
            "companion_inis": companion_inis,
            "manager_markers_found": manager_markers_found,
            "intrusive_manager_tags_found": sorted(intrusive_tags_found),
            "asset_count": len(assets),
            "assets": assets,
            "structure_diagnostics": audit_mod_folder_structure(
                root, markers=markers, game_id=game_id or inferred
            ),
        }

    def mod_parse_runtime_log(
        log_path: str,
        last_reload_only: bool = True,
    ) -> dict[str, Any]:
        p = Path(log_path)
        if not p.exists():
            raise FileNotFoundError(f"Log file not found: {log_path}")
        size_bytes = p.stat().st_size
        size_mb = round(size_bytes / (1024 * 1024), 3)

        # Stream line-by-line to locate the final reload boundary without duplicate list copies
        start_idx = 0
        all_lines_after_reload: list[tuple[int, str]] = []
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, raw_line in enumerate(fh):
                ln = raw_line.rstrip("\r\n")
                if last_reload_only and ("Reloading configuration" in ln or "Parsing d3dx.ini" in ln):
                    start_idx = idx
                    all_lines_after_reload = [(idx + 1, ln)]
                else:
                    all_lines_after_reload.append((idx + 1, ln))

        is_proton = any("Z:\\" in ln or "z:\\" in ln for _, ln in all_lines_after_reload[:120])
        d3dcompiler_signal = any("d3dcompiler" in ln.lower() for _, ln in all_lines_after_reload)

        matched: list[dict[str, Any]] = []
        category_counts: dict[str, int] = {}
        for line_no, ln in all_lines_after_reload:
            cat = _classify_log_line(ln)
            if cat is not None:
                matched.append({"line": line_no, "category": cat, "text": ln})
                category_counts[cat] = category_counts.get(cat, 0) + 1

        return {
            "log_path": str(p.resolve()),
            "log_size_mb": size_mb,
            "oversized_log_warning": size_mb > 100.0,
            "is_proton_linux": is_proton,
            "d3dcompiler_signal": d3dcompiler_signal,
            "slice_start_line": start_idx + 1,
            "error_count": len(matched),
            "category_counts": category_counts,
            "errors": matched,
        }

    def mod_diagnose_and_plan(
        mod_root: str,
        game_id: str | None = None,
        gpu_vendor: str = "unknown",
        target_api: str = "dx11",
        loader_root: str | None = None,
        mods_root: str | None = None,
        game_exe_dir: str | None = None,
        catalog_path: str | None = None,
        patch_release_utc: str | None = None,
        cooldown_hours: float = 24.0,
        auto_stage_plans: bool = True,
    ) -> dict[str, Any]:
        return diagnose_and_plan_mod(
            ctx,
            mod_root=mod_root,
            game_id=game_id,
            gpu_vendor=gpu_vendor,
            target_api=target_api,
            loader_root=loader_root,
            mods_root=mods_root,
            game_exe_dir=game_exe_dir,
            catalog_path=catalog_path,
            patch_release_utc=patch_release_utc,
            cooldown_hours=cooldown_hours,
            auto_stage_plans=auto_stage_plans,
        )

    def mod_batch_audit(
        mods_root: str,
        game_id: str | None = None,
        gpu_vendor: str = "unknown",
        loader_root: str | None = None,
        game_exe_dir: str | None = None,
        catalog_path: str | None = None,
        patch_release_utc: str | None = None,
        cooldown_hours: float = 24.0,
        incremental: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        if incremental or force:
            # Ledger mode: skip unchanged verified mods (unless force), record verdicts in
            # <state_root>/verified_mods_ledger.json and add an OK/WARN/CRIT delta summary.
            return run_ledger_batch_audit(
                ctx,
                mods_root=mods_root,
                game_id=game_id,
                gpu_vendor=gpu_vendor,
                loader_root=loader_root,
                game_exe_dir=game_exe_dir,
                catalog_path=catalog_path,
                patch_release_utc=patch_release_utc,
                cooldown_hours=cooldown_hours,
                force=force,
            )
        report = diagnose_mods_batch(
            ctx,
            mods_root=mods_root,
            game_id=game_id,
            gpu_vendor=gpu_vendor,
            loader_root=loader_root,
            game_exe_dir=game_exe_dir,
            catalog_path=catalog_path,
            patch_release_utc=patch_release_utc,
            cooldown_hours=cooldown_hours,
        )
        # Over-budget reports are saved to the evidence store and returned compact
        # (counts, top collisions/mods, full_report_evidence_id); small ones are unchanged.
        return compact_batch_report(ctx, report)

    ctx.registry.register(
        ToolSpec(
            name="mod_scan_workspace",
            family=ToolFamily.SCAN,
            description="Inventory mod directory tree, detect DRM/private DLL/obfuscated INI boundaries, infer game, and respect host manager markers.",
            input_schema={
                "type": "object",
                "required": ["mod_root"],
                "properties": {
                    "mod_root": {"type": "string"},
                    "game_id": {"type": "string"},
                    "include_disabled": {"type": "boolean", "default": False},
                },
            },
            destructive=False,
            handler=mod_scan_workspace,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="mod_parse_runtime_log",
            family=ToolFamily.SCAN,
            description="Stream-slice latest reload block of d3d11_log.txt / Launcher log and categorize error/crash signals.",
            input_schema={
                "type": "object",
                "required": ["log_path"],
                "properties": {
                    "log_path": {"type": "string"},
                    "last_reload_only": {"type": "boolean", "default": True},
                },
            },
            destructive=False,
            handler=mod_parse_runtime_log,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="mod_diagnose_and_plan",
            family=ToolFamily.SCAN,
            description="End-to-end read-only/dry-run diagnostic orchestrator returning a prioritized AI Repair Playbook and pre-staged plan_ids.",
            input_schema={
                "type": "object",
                "required": ["mod_root"],
                "properties": {
                    "mod_root": {"type": "string"},
                    "game_id": {"type": "string"},
                    "gpu_vendor": {"type": "string", "default": "unknown"},
                    "target_api": {"type": "string", "default": "dx11"},
                    "loader_root": {"type": "string"},
                    "mods_root": {"type": "string"},
                    "game_exe_dir": {"type": "string"},
                    "catalog_path": {"type": "string"},
                    "patch_release_utc": {"type": "string"},
                    "cooldown_hours": {"type": "number", "default": 24.0},
                    "auto_stage_plans": {"type": "boolean", "default": True},
                },
            },
            destructive=False,
            handler=mod_diagnose_and_plan,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="mod_batch_audit",
            family=ToolFamily.SCAN,
            description=(
                "Batch-audit an entire Mods/ tree into per-mod verdicts, global cross-mod hash collisions, and host freeze checks. "
                "Optional incremental=true skips mods whose active INIs (path+size+mtime) are unchanged since they were last "
                "verified (no error-level findings), and adds an OK/WARN/CRIT summary with deltas vs the previous run; "
                "force=true re-audits every mod. Read-only on user mods: the only write is the tool's own "
                "verified_mods_ledger.json under the .modfix state root (never inside Mods/). "
                "Reports over the 16 KB budget are saved to the evidence store and returned compact "
                "(counts, top collisions/mods, full_report_evidence_id)."
            ),
            input_schema={
                "type": "object",
                "required": ["mods_root"],
                "properties": {
                    "mods_root": {"type": "string"},
                    "game_id": {"type": "string"},
                    "gpu_vendor": {"type": "string", "default": "unknown"},
                    "loader_root": {"type": "string"},
                    "game_exe_dir": {"type": "string"},
                    "catalog_path": {"type": "string"},
                    "patch_release_utc": {"type": "string"},
                    "cooldown_hours": {"type": "number", "default": 24.0},
                    "incremental": {"type": "boolean", "default": False},
                    "force": {"type": "boolean", "default": False},
                },
            },
            destructive=False,
            handler=mod_batch_audit,
        )
    )

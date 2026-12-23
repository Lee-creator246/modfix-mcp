"""Family 0: Meta-router, evidence projection, and host/core environment gate (P0)."""

from __future__ import annotations

import json
import os
import platform
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..contracts import ToolFamily
from ..native_bridge import parse_ini_cst
from ..registry import ToolSpec
from ..text_codec import read_text_lenient

if TYPE_CHECKING:
    from ..server import ModfixContext

SINGLETON_LIB_PATTERNS = ("orfix.ini", "orfixapi.ini", "rabbitfx", "texfx", "efmittl", "slotfix")
STALE_GAME_DIR_FILES = ("d3d11.dll", "dxgi.dll", "d3dx.ini", "nvapi64.dll")


def _probe_windows_gpu_vendors() -> tuple[list[str], str]:
    """Fast read-only Windows registry probe for display adapter vendors (< 1ms, no subprocess)."""
    if platform.system() != "Windows":
        return [], "unknown"
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return [], "unknown"

    vendors: list[str] = []
    base_key = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base_key) as root:
            for i in range(16):
                try:
                    sub_name = winreg.EnumKey(root, i)
                except OSError:
                    break
                if not sub_name.isdigit():
                    continue
                try:
                    with winreg.OpenKey(root, sub_name) as sub:
                        desc, _ = winreg.QueryValueEx(sub, "DriverDesc")
                        desc_str = str(desc)
                        if desc_str and desc_str not in vendors:
                            vendors.append(desc_str)
                except OSError:
                    continue
    except OSError:
        return [], "unknown"

    low_all = " | ".join(vendors).lower()
    # Prefer discrete GPU classification when dual-GPU (e.g. Intel iGPU + NVIDIA dGPU)
    if "nvidia" in low_all or "geforce" in low_all or "rtx" in low_all:
        primary = "nvidia"
    elif "amd" in low_all or "radeon" in low_all:
        primary = "amd"
    elif "intel" in low_all or "arc" in low_all or "uhd" in low_all or "iris" in low_all:
        primary = "intel"
    else:
        primary = "unknown"
    return vendors, primary


def _probe_d3dx_ini_cst(d3dx_path: Path) -> dict[str, Any]:
    """Parse d3dx.ini via lossless CST so commented settings never trigger false positives."""
    if not d3dx_path.exists():
        return {"present": False}

    src = read_text_lenient(d3dx_path)
    doc = parse_ini_cst(src)
    has_exclude_disabled = False
    force_cpu_affinity_on = False
    hunting_enabled = False
    debug_logging_on = False
    loader_delay_ms: int | None = None

    for ln in doc["lines"]:
        if ln["kind"] != "key_value":
            continue
        k = ln["key"].lower()
        v = ln["value"].strip().lower()
        sec_low = (ln.get("section") or "").lower()

        if k == "exclude_recursive" and "disabled" in v:
            has_exclude_disabled = True
        elif k == "force_cpu_affinity" and v in ("1", "true", "on"):
            force_cpu_affinity_on = True
        elif k == "hunting" and v in ("1", "2", "true", "on"):
            hunting_enabled = True
        elif k in ("calls", "debug", "debug_locks") and v in ("1", "true", "on"):
            debug_logging_on = True
        elif k == "delay" and sec_low == "loader":
            try:
                loader_delay_ms = int(v.split()[0])
            except ValueError:
                pass

    return {
        "present": True,
        "has_exclude_disabled": has_exclude_disabled,
        "force_cpu_affinity_on": force_cpu_affinity_on,
        "hunting_enabled": hunting_enabled,
        "debug_logging_on": debug_logging_on,
        "loader_delay_ms": loader_delay_ms,
    }


def _load_ignored_markers(rules_root: Path) -> list[str]:
    p = rules_root / "managers" / "known_markers.json"
    if not p.exists():
        return [".JASM_", "nhd.json", "_emm_notes.json", "EFMI-MCP", "manager_group.ini"]
    data = json.loads(p.read_text(encoding="utf-8"))
    return list(data.get("ignored_markers", []))


def register(ctx: ModfixContext) -> None:
    def mcp_scope_tools(
        enable_families: list[str] | None = None,
        disable_families: list[str] | None = None,
    ) -> dict[str, Any]:
        return ctx.registry.scope(enable_families=enable_families, disable_families=disable_families)

    def evidence_query(
        evidence_id: str,
        list_key: str | None = None,
        fields: list[str] | None = None,
        offset: int = 0,
        limit: int = 50,
        max_bytes: int = 16384,
    ) -> dict[str, Any]:
        return ctx.evidence.query(
            evidence_id=evidence_id,
            list_key=list_key,
            fields=fields,
            offset=offset,
            limit=limit,
            max_bytes=max_bytes,
        )

    def env_probe_host(
        game_id: str,
        loader_root: str,
        game_exe_dir: str | None = None,
    ) -> dict[str, Any]:
        loader_p = Path(loader_root)
        d3dx_flags = _probe_d3dx_ini_cst(loader_p / "d3dx.ini")
        gpu_adapters, primary_gpu_vendor = _probe_windows_gpu_vendors()
        is_proton_linux = (
            platform.system() == "Linux"
            or bool(os.environ.get("WINEPREFIX"))
            or loader_root.lower().startswith("z:\\")
            or (bool(game_exe_dir) and str(game_exe_dir).lower().startswith("z:\\"))
        )

        warnings: list[dict[str, str]] = []
        unknowns: list[str] = []

        if primary_gpu_vendor == "unknown":
            unknowns.append("gpu_vendor (could not determine display adapter from host)")
        if game_id.lower() == "gimi":
            unknowns.append("gi_dcr_enabled (verify Dynamic Character Resolution is OFF in Genshin Graphics settings)")
            warnings.append(
                {
                    "code": "GIMI_DCR_CHECK_REQUIRED",
                    "message": "Ensure Genshin Impact Dynamic Character Resolution (DCR) is disabled before diagnosing mesh distortion.",
                }
            )
        if d3dx_flags.get("present"):
            if not d3dx_flags.get("has_exclude_disabled"):
                warnings.append(
                    {
                        "code": "D3DX_MISSING_EXCLUDE_DISABLED",
                        "message": "d3dx.ini does not configure `exclude_recursive = DISABLED*`; disabled mods may still load.",
                    }
                )
            if d3dx_flags.get("debug_logging_on"):
                warnings.append(
                    {
                        "code": "D3DX_DEBUG_LOGGING_BLOAT_RISK",
                        "message": "d3dx.ini has calls/debug logging enabled; d3d11_log.txt may grow >100MB and degrade FPS.",
                    }
                )
            delay_ms = d3dx_flags.get("loader_delay_ms")
            if game_id.lower() == "wwmi" and delay_ms is not None and delay_ms < 500:
                warnings.append(
                    {
                        "code": "WWMI_DELAY_TOO_LOW",
                        "message": f"WWMI [Loader] delay = {delay_ms}ms is below the recommended 500ms minimum.",
                    }
                )
        if is_proton_linux and game_id.lower() == "wwmi":
            warnings.append(
                {
                    "code": "WWMI_PROTON_D3DCOMPILER_RISK",
                    "message": "Linux/Proton detected for WWMI; verify d3dcompiler_47 override (XXMI issue #325).",
                }
            )

        return {
            "game_id": game_id,
            "os": platform.system(),
            "os_release": platform.release(),
            "is_proton_linux": is_proton_linux,
            "gpu_adapters": gpu_adapters,
            "primary_gpu_vendor": primary_gpu_vendor,
            "loader_root_exists": loader_p.exists(),
            "game_exe_dir_exists": Path(game_exe_dir).exists() if game_exe_dir else None,
            "d3dx_flags": d3dx_flags,
            "preflight_warnings": warnings,
            "unknowns": unknowns,
        }

    def env_audit_core_libs(
        game_id: str,
        mods_root: str,
        game_exe_dir: str | None = None,
        loader_root: str | None = None,
    ) -> dict[str, Any]:
        stale_game_dlls: list[str] = []
        if game_exe_dir and Path(game_exe_dir).exists():
            gd = Path(game_exe_dir)
            for fname in STALE_GAME_DIR_FILES:
                if (gd / fname).exists():
                    stale_game_dlls.append(str(gd / fname))

        markers = _load_ignored_markers(ctx.rules_root)
        duplicates: dict[str, list[str]] = {}
        mods_p = Path(mods_root)
        if mods_p.exists():
            for p in sorted(mods_p.rglob("*.ini")):
                rel_parts = p.relative_to(mods_p).parts
                rel_posix = p.relative_to(mods_p).as_posix()
                if any(part.upper().startswith("DISABLED") for part in rel_parts):
                    continue
                if any(m.lower() in rel_posix.lower() for m in markers):
                    continue
                low_name = p.name.lower()
                for key in SINGLETON_LIB_PATTERNS:
                    if key in low_name:
                        duplicates.setdefault(key, []).append(str(p))

        core_libs_present: list[str] = []
        if loader_root and Path(loader_root).exists():
            core_dir = Path(loader_root) / "Core"
            if core_dir.exists():
                core_libs_present = [p.name for p in sorted(core_dir.rglob("*.ini"))]

        singleton_violations = {
            k: v
            for k, v in duplicates.items()
            if (k in ("orfix.ini", "orfixapi.ini") and len(v) >= 1) or len(v) > 1
        }
        return {
            "game_id": game_id,
            "stale_game_dir_dlls": stale_game_dlls,
            "core_libs_present": core_libs_present,
            "singleton_violations": singleton_violations,
            "freeze_mod_writes": bool(stale_game_dlls or singleton_violations),
        }

    ctx.registry.register(
        ToolSpec(
            name="mcp_scope_tools",
            family=ToolFamily.ENV,
            description="Dynamically enable/disable MCP tool families to bound schema context tokens.",
            input_schema={
                "type": "object",
                "properties": {
                    "enable_families": {"type": "array", "items": {"type": "string"}},
                    "disable_families": {"type": "array", "items": {"type": "string"}},
                },
            },
            destructive=False,
            handler=mcp_scope_tools,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="evidence_query",
            family=ToolFamily.ENV,
            description="Paginate and project persisted session evidence by evidence_id within byte budget.",
            input_schema={
                "type": "object",
                "required": ["evidence_id"],
                "properties": {
                    "evidence_id": {"type": "string"},
                    "list_key": {"type": "string"},
                    "fields": {"type": "array", "items": {"type": "string"}},
                    "offset": {"type": "integer", "default": 0},
                    "limit": {"type": "integer", "default": 50},
                    "max_bytes": {"type": "integer", "default": 16384},
                },
            },
            destructive=False,
            handler=evidence_query,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="env_probe_host",
            family=ToolFamily.ENV,
            description="Inspect host OS/GPU/Proton, CST-parsed loader d3dx.ini flags, and pre-flight runtime environment.",
            input_schema={
                "type": "object",
                "required": ["game_id", "loader_root"],
                "properties": {
                    "game_id": {"type": "string"},
                    "loader_root": {"type": "string"},
                    "game_exe_dir": {"type": "string"},
                },
            },
            destructive=False,
            handler=env_probe_host,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="env_audit_core_libs",
            family=ToolFamily.ENV,
            description="Audit stale game-dir injector files and duplicate global singleton libraries (ORFix/RabbitFX/TexFx/EFMITTL/SlotFix).",
            input_schema={
                "type": "object",
                "required": ["game_id", "mods_root"],
                "properties": {
                    "game_id": {"type": "string"},
                    "mods_root": {"type": "string"},
                    "game_exe_dir": {"type": "string"},
                    "loader_root": {"type": "string"},
                },
            },
            destructive=False,
            handler=env_audit_core_libs,
        )
    )

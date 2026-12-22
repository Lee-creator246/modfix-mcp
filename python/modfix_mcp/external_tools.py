"""Open-source external toolchain discovery & license-aware registry (pure read-only, MIT)."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
from pathlib import Path
from typing import Any

OPEN_SOURCE_TOOL_REGISTRY: dict[str, dict[str, Any]] = {
    "texconv": {
        "display_name": "DirectXTex texconv",
        "executables": ["texconv.exe", "texconv"],
        "license": "MIT",
        "upstream": "https://github.com/microsoft/DirectXTex",
        "purpose": "DDS BC7/sRGB conversion, mipmap generation, and block4 resize.",
        "install_hint": "winget install Microsoft.DirectXTex.Texconv  (or drop texconv.exe into .tools/directxtex/)",
        "isolation_mode": "subprocess_in_staging",
    },
    "texdiag": {
        "display_name": "DirectXTex texdiag",
        "executables": ["texdiag.exe", "texdiag"],
        "license": "MIT",
        "upstream": "https://github.com/microsoft/DirectXTex",
        "purpose": "Gold-standard DDS diagnostics and format verification.",
        "install_hint": "winget install Microsoft.DirectXTex.Texdiag",
        "isolation_mode": "readonly_subprocess",
    },
    "dxc": {
        "display_name": "DirectX Shader Compiler (DXC)",
        "executables": ["dxc.exe", "dxc"],
        "license": "NCSA-LLVM / MIT (external binary)",
        "upstream": "https://github.com/microsoft/DirectXShaderCompiler",
        "purpose": "SM6 DXIL compilation, disassembly, and reflection.",
        "install_hint": "Download release from microsoft/DirectXShaderCompiler into .tools/dxc/",
        "isolation_mode": "readonly_subprocess",
    },
    "fxc": {
        "display_name": "DirectX Effect Compiler (FXC)",
        "executables": ["fxc.exe", "fxc"],
        "license": "Proprietary (Windows SDK)",
        "upstream": "Windows SDK",
        "purpose": "SM4/5 HLSL compilation & error X3000 verification.",
        "install_hint": "Install Windows 10/11 SDK or point tools_config.json to fxc.exe",
        "isolation_mode": "readonly_subprocess",
    },
    "flip": {
        "display_name": "NVlabs FLIP Evaluator",
        "executables": ["flip.exe", "flip", "flip-cuda.exe", "flip-cuda"],
        "license": "BSD-3-Clause",
        "upstream": "https://github.com/NVlabs/flip",
        "purpose": "Perceptual LDR/HDR visual regression diff for verify_visual_offline.",
        "install_hint": "uv pip install flip-evaluator  (or pip install flip-evaluator)",
        "isolation_mode": "readonly_subprocess",
    },
    "blender": {
        "display_name": "Blender (Headless Subprocess)",
        "executables": ["blender.exe", "blender"],
        "license": "GPL-3.0 (external isolated subprocess only)",
        "upstream": "https://www.blender.org/",
        "purpose": "Headless -b mesh validation, weight normalization, normal transfer, EFMI X-mirror.",
        "install_hint": "winget install BlenderFoundation.Blender  (avoid 4.2.x for WWMI; drop portable into .tools/Blender 4.1/)",
        "isolation_mode": "external_subprocess_only",
    },
    "renderdoccmd": {
        "display_name": "RenderDoc CLI",
        "executables": ["renderdoccmd.exe", "renderdoccmd", "rdc-cli.exe", "rdc-cli"],
        "license": "MIT",
        "upstream": "https://github.com/baldurk/renderdoc",
        "purpose": "Read-only capture inspection and replay.",
        "install_hint": "winget install BaldurKarlsson.RenderDoc",
        "isolation_mode": "readonly_subprocess",
    },
    "pixtool": {
        "display_name": "Microsoft PIX CLI",
        "executables": ["pixtool.exe", "pixtool"],
        "license": "Proprietary",
        "upstream": "https://devblogs.microsoft.com/pix/",
        "purpose": "Optional DX12 runtime capture bridge.",
        "install_hint": "Install Microsoft PIX for Windows",
        "isolation_mode": "readonly_subprocess",
    },
    "rustc": {
        "display_name": "Rust Compiler",
        "executables": ["rustc.exe", "rustc"],
        "license": "MIT OR Apache-2.0",
        "upstream": "https://www.rust-lang.org/",
        "purpose": "Compile native _modfix_native PyO3 extension.",
        "install_hint": "winget install Rustlang.Rustup",
        "isolation_mode": "build_toolchain",
    },
    "cargo": {
        "display_name": "Cargo Package Manager",
        "executables": ["cargo.exe", "cargo"],
        "license": "MIT OR Apache-2.0",
        "upstream": "https://www.rust-lang.org/",
        "purpose": "Build & test Rust workspace crates.",
        "install_hint": "winget install Rustlang.Rustup",
        "isolation_mode": "build_toolchain",
    },
}

_BLENDER_VER_RE = re.compile(r"blender[^0-9]*(\d+\.\d+(?:\.\d+)?)", re.IGNORECASE)


def _load_tools_config(state_root: Path | None, repo_root: Path | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(repo_root / "tools_config.json")
    if state_root is not None:
        candidates.append(state_root / "tools_config.json")
    for cfg in candidates:
        if not cfg.exists():
            continue
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, str) and v.strip():
                    merged[k.lower()] = v.strip()
    return merged


def _search_portable_dirs(
    executables: list[str], state_root: Path | None, repo_root: Path | None
) -> list[Path]:
    found: list[Path] = []
    exec_low = {e.lower() for e in executables}
    roots: list[Path] = []
    if repo_root is not None:
        roots.append(repo_root / ".tools")
    if state_root is not None:
        roots.append(state_root / "tools")
    for base in roots:
        if not base.exists() or not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file() and p.name.lower() in exec_low:
                found.append(p.resolve())
    return found


def _search_windows_standard_locations(tool_name: str, executables: list[str]) -> list[Path]:
    if platform.system() != "Windows":
        return []
    found: list[Path] = []
    tlow = tool_name.lower()

    if tlow == "blender":
        for base in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Blender Foundation",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Blender Foundation",
        ):
            if base.exists():
                for exe in sorted(base.glob("Blender */blender.exe")):
                    if exe.is_file():
                        found.append(exe.resolve())

    if tlow in ("fxc", "dxc"):
        kits_bin = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Windows Kits" / "10" / "bin"
        if kits_bin.exists():
            for exe in sorted(kits_bin.glob(f"10.*/x64/{tlow}.exe"), reverse=True):
                if exe.is_file():
                    found.append(exe.resolve())
                    break

    scoop_shims = Path.home() / "scoop" / "shims"
    if scoop_shims.exists():
        for exe_name in executables:
            cand = scoop_shims / exe_name
            if cand.is_file():
                found.append(cand.resolve())
    return found


def resolve_external_tool(
    tool_name: str,
    *,
    explicit_path: str | None = None,
    state_root: Path | None = None,
    repo_root: Path | None = None,
) -> str | None:
    """Resolve an external tool path in strict priority: explicit > env > tools_config > .tools > PATH > standard OS dirs."""
    key = tool_name.lower().strip()
    meta = OPEN_SOURCE_TOOL_REGISTRY.get(key)
    executables = list(meta["executables"]) if meta else [tool_name]

    # 1. Explicit caller path
    if explicit_path:
        ep = Path(explicit_path)
        if ep.is_file():
            return str(ep.resolve())
        return None

    # 2. Environment override: MODFIX_TOOL_<NAME>
    env_val = os.environ.get(f"MODFIX_TOOL_{key.upper()}")
    if env_val:
        ep = Path(env_val)
        if ep.is_file():
            return str(ep.resolve())

    # 3. tools_config.json (state_root overrides repo_root)
    cfg = _load_tools_config(state_root, repo_root)
    if key in cfg:
        cp = Path(cfg[key])
        if cp.is_file():
            return str(cp.resolve())

    # 4. Portable local .tools/ directory
    portable = _search_portable_dirs(executables, state_root, repo_root)
    if portable:
        return str(portable[0])

    # 5. System PATH
    for exe_name in executables:
        hit = shutil.which(exe_name)
        if hit:
            return hit

    # 6. Standard OS install directories
    std = _search_windows_standard_locations(key, executables)
    if std:
        return str(std[0])
    return None


def _version_tuple(v_str: str) -> tuple[int, int, int]:
    parts = [int(p) for p in re.findall(r"\d+", v_str)[:3]]
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


def discover_blender_installations(
    *,
    state_root: Path | None = None,
    repo_root: Path | None = None,
    disallowed_versions: list[str] | None = None,
) -> dict[str, Any]:
    """Discover all available Blender executables across config/.tools/PATH/Program Files and pick a safe version."""
    disallowed = [str(v) for v in (disallowed_versions or [])]
    raw_paths: list[Path] = []

    env_val = os.environ.get("MODFIX_TOOL_BLENDER")
    if env_val and Path(env_val).is_file():
        raw_paths.append(Path(env_val).resolve())

    cfg = _load_tools_config(state_root, repo_root)
    if "blender" in cfg and Path(cfg["blender"]).is_file():
        raw_paths.append(Path(cfg["blender"]).resolve())

    raw_paths.extend(_search_portable_dirs(["blender.exe", "blender"], state_root, repo_root))
    path_hit = shutil.which("blender")
    if path_hit:
        raw_paths.append(Path(path_hit).resolve())
    raw_paths.extend(_search_windows_standard_locations("blender", ["blender.exe", "blender"]))

    seen: set[str] = set()
    installs: list[dict[str, Any]] = []
    for p in raw_paths:
        ps = str(p)
        low_ps = ps.lower()
        if low_ps in seen:
            continue
        seen.add(low_ps)
        m = _BLENDER_VER_RE.search(ps)
        ver = m.group(1) if m else "unknown"
        is_bad = ver != "unknown" and any(ver.startswith(b) for b in disallowed)
        installs.append({"path": ps, "version": ver, "disallowed": is_bad})

    # Prefer known non-disallowed versions sorted highest-safe-first; keep explicit/config order as tie-breaker
    safe_candidates = [inst for inst in installs if not inst["disallowed"]]
    known_safe = sorted(
        [inst for inst in safe_candidates if inst["version"] != "unknown"],
        key=lambda x: _version_tuple(x["version"]),
        reverse=True,
    )
    unknown_safe = [inst for inst in safe_candidates if inst["version"] == "unknown"]
    selected = known_safe[0] if known_safe else (unknown_safe[0] if unknown_safe else None)

    return {
        "installations": installs,
        "selected": selected,
        "disallowed_versions": disallowed,
    }


def build_tools_inventory(
    *,
    state_root: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Build full license-annotated inventory of external open-source tools and their resolution status."""
    inventory: dict[str, dict[str, Any]] = {}
    for key, meta in OPEN_SOURCE_TOOL_REGISTRY.items():
        path = resolve_external_tool(key, state_root=state_root, repo_root=repo_root)
        inventory[key] = {
            "display_name": meta["display_name"],
            "detected": path is not None,
            "path": path,
            "license": meta["license"],
            "upstream": meta["upstream"],
            "purpose": meta["purpose"],
            "install_hint": meta["install_hint"],
            "isolation_mode": meta["isolation_mode"],
        }
    return inventory

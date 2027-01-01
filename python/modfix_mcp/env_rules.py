"""Declarative host/loader environment rules (WP-E) used by F0 ``env_*`` tools.

Everything here is strictly read-only: it walks a Mods root, reads INI text leniently and
parses it with the CST, and returns findings. Nothing is renamed, moved or rewritten.

Rules live in ``rules/managers/env_rules.json``; when that file is absent the legacy
built-in singleton tuple is used so older rule packs keep working.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .native_bridge import parse_ini_cst
from .text_codec import read_text_lenient

ENV_RULES_REL = Path("managers") / "env_rules.json"

LEGACY_SINGLETON_PATTERNS = ("orfix.ini", "orfixapi.ini", "rabbitfx", "texfx", "efmittl", "slotfix")
_LEGACY_ANY_COPY = ("orfix.ini", "orfixapi.ini")

_DEFAULT_FOREIGN: dict[str, Any] = {
    "proxy_dll_names": [
        "d3d9.dll",
        "d3d10.dll",
        "d3d11.dll",
        "d3d12.dll",
        "dxgi.dll",
        "vulkan-1.dll",
        "dinput8.dll",
        "winmm.dll",
        "version.dll",
        "opengl32.dll",
        "nvapi64.dll",
    ],
    "proxy_dll_freeze_mod_writes": True,
    "zml_name_patterns": ["zml"],
    "script_extensions": [".py", ".pyw", ".bat", ".cmd", ".ps1", ".exe", ".sh", ".vbs"],
    "source_repo_vcs_dirs": [".git", ".svn", ".hg"],
    "source_repo_manifest_files": [
        "cargo.toml",
        "package.json",
        "pyproject.toml",
        "cmakelists.txt",
        "go.mod",
    ],
    "source_repo_manifest_extensions": [".sln", ".vcxproj", ".csproj"],
    "source_code_extensions": [".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".rs", ".cs", ".go"],
    "never_descend_dirs": [
        ".git",
        ".svn",
        ".hg",
        "node_modules",
        "__pycache__",
        ".modfix",
        ".venv",
    ],
    "max_findings": 200,
}

_DEFAULT_D3DX_EXPECTED: dict[str, Any] = {
    "show_warnings": {
        "expected": "0",
        "accepted": ["0", "false", "off", "no"],
        "code": "D3DX_SHOW_WARNINGS_ON",
        "suggestion": "Set `show_warnings = 0` in d3dx.ini (silent logs).",
    },
    "log_level": {
        "expected": "warning",
        "accepted": ["warning", "warn", "error", "critical", "fatal", "off", "none", "silent"],
        "code": "D3DX_LOG_LEVEL_TOO_VERBOSE",
        "suggestion": "Set `log_level = warning` in d3dx.ini (silent logs).",
    },
}


# --------------------------------------------------------------------------------------
# Rule loading
# --------------------------------------------------------------------------------------


def _legacy_singletons() -> list[dict[str, Any]]:
    return [
        {
            "id": pat,
            "label": pat,
            "patterns": [pat],
            "games": ["*"],
            "any_copy_in_mods_is_violation": pat in _LEGACY_ANY_COPY,
        }
        for pat in LEGACY_SINGLETON_PATTERNS
    ]


def load_env_rules(rules_root: Path | str | None) -> dict[str, Any]:
    """Load env rules; fall back to the legacy tuple when the JSON is absent or unreadable."""
    data: dict[str, Any] = {}
    source = "builtin_fallback"
    if rules_root is not None:
        p = Path(rules_root) / ENV_RULES_REL
        if p.exists():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
                    source = ENV_RULES_REL.as_posix()
            except (OSError, ValueError):
                data = {}
    singletons = data.get("singleton_libs")
    if not isinstance(singletons, list) or not singletons:
        singletons = _legacy_singletons()
    foreign = dict(_DEFAULT_FOREIGN)
    if isinstance(data.get("foreign_content"), dict):
        foreign.update(data["foreign_content"])
    d3dx = dict(_DEFAULT_D3DX_EXPECTED)
    if isinstance(data.get("d3dx_expected"), dict):
        d3dx.update(data["d3dx_expected"])
    compat = (
        data.get("core_compat_checks") if isinstance(data.get("core_compat_checks"), list) else []
    )
    return {
        "source": source,
        "singleton_libs": singletons,
        "foreign_content": foreign,
        "d3dx_expected": d3dx,
        "core_compat_checks": compat,
    }


def is_disabled_name(name: str) -> bool:
    """3DMigoto ``exclude_recursive = DISABLED*`` semantics: case-insensitive name prefix."""
    return name.upper().startswith("DISABLED")


def _game_matches(games: Any, game_id: str) -> bool:
    if not games:
        return True
    low = {str(g).lower() for g in games}
    return "*" in low or game_id.lower() in low


# --------------------------------------------------------------------------------------
# Mods-root walk (single pass, read-only)
# --------------------------------------------------------------------------------------


@dataclass
class _DirInfo:
    rel: str  # posix, "" for the Mods root itself
    files: list[str] = field(default_factory=list)
    subdirs: list[str] = field(default_factory=list)  # all entries, incl. pruned ones
    has_ini_direct: bool = False
    has_ini_subtree: bool = False
    has_script_direct: bool = False
    has_script_subtree: bool = False
    # DISABLED* single files are skipped like DISABLED* folders (AGENTS.md invariant #5);
    # a disabled .ini still shows the folder is a mod folder (not a tool / loose DLL).
    disabled_files: list[str] = field(default_factory=list)
    has_disabled_ini_direct: bool = False
    has_disabled_ini_subtree: bool = False

    @property
    def has_mod_ini_direct(self) -> bool:
        return self.has_ini_direct or self.has_disabled_ini_direct

    @property
    def has_mod_ini_subtree(self) -> bool:
        return self.has_ini_subtree or self.has_disabled_ini_subtree


@dataclass
class ModsTree:
    root: Path
    dirs: dict[str, _DirInfo]
    ini_files: list[str]  # rel posix paths, non-disabled, non-marker


def _rel_join(parent: str, name: str) -> str:
    return f"{parent}/{name}" if parent else name


def _parent_rel(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def walk_mods_root(
    mods_root: Path,
    markers: list[str],
    never_descend: list[str],
    script_exts: list[str],
    exclude_abs: list[Path] | None = None,
) -> ModsTree:
    """Walk ``mods_root`` once, skipping DISABLED* folders and files, manager markers and noise dirs."""
    markers_low = [m.lower() for m in markers if m]
    never_low = {d.lower() for d in never_descend}
    script_set = {e.lower() for e in script_exts}
    excluded: set[str] = set()
    for p in exclude_abs or []:
        try:
            excluded.add(os.path.normcase(str(Path(p).resolve())))
        except OSError:
            continue

    dirs: dict[str, _DirInfo] = {}
    ini_files: list[str] = []
    root_s = str(mods_root)
    for cur, dnames, fnames in os.walk(root_s, topdown=True):
        rel = Path(cur).relative_to(mods_root).as_posix()
        rel = "" if rel == "." else rel
        info = _DirInfo(rel=rel, subdirs=list(dnames))
        keep: list[str] = []
        for d in sorted(dnames):
            d_rel = _rel_join(rel, d)
            if is_disabled_name(d):
                continue
            if d.lower() in never_low:
                continue
            if any(m in d_rel.lower() for m in markers_low):
                continue
            if excluded and os.path.normcase(str((Path(cur) / d).resolve())) in excluded:
                continue
            keep.append(d)
        dnames[:] = keep
        for f in sorted(fnames):
            f_rel = _rel_join(rel, f)
            if any(m in f_rel.lower() for m in markers_low):
                continue
            if is_disabled_name(f):
                info.disabled_files.append(f)
                if os.path.splitext(f.lower())[1] == ".ini":
                    info.has_disabled_ini_direct = True
                continue
            info.files.append(f)
            low = f.lower()
            ext = os.path.splitext(low)[1]
            if ext == ".ini":
                info.has_ini_direct = True
                ini_files.append(f_rel)
            elif ext in script_set:
                info.has_script_direct = True
        dirs[rel] = info

    # Bottom-up subtree flags
    for rel in sorted(dirs, key=lambda r: r.count("/") + (1 if r else 0), reverse=True):
        info = dirs[rel]
        info.has_ini_subtree = info.has_ini_subtree or info.has_ini_direct
        info.has_script_subtree = info.has_script_subtree or info.has_script_direct
        info.has_disabled_ini_subtree = (
            info.has_disabled_ini_subtree or info.has_disabled_ini_direct
        )
        if rel:
            parent = dirs.get(_parent_rel(rel))
            if parent is not None:
                parent.has_ini_subtree = parent.has_ini_subtree or info.has_ini_subtree
                parent.has_disabled_ini_subtree = (
                    parent.has_disabled_ini_subtree or info.has_disabled_ini_subtree
                )
                parent.has_script_subtree = parent.has_script_subtree or info.has_script_subtree
    return ModsTree(root=mods_root, dirs=dirs, ini_files=sorted(ini_files))


# --------------------------------------------------------------------------------------
# Singleton libraries
# --------------------------------------------------------------------------------------


def _lib_matches_name(lib: dict[str, Any], name_low: str) -> bool:
    if name_low in {str(n).lower() for n in lib.get("exact_names", [])}:
        return True
    return any(str(p).lower() in name_low for p in lib.get("patterns", []))


def _instance_root(lib: dict[str, Any], file_rel: str) -> str:
    """Shallowest ancestor dir whose own name matches the lib, else the file's parent dir."""
    parts = file_rel.split("/")[:-1]
    for i, part in enumerate(parts):
        if _lib_matches_name(lib, part.lower()):
            return "/".join(parts[: i + 1])
    return "/".join(parts)


def _merge_instances(instances: list[str]) -> list[str]:
    merged: list[str] = []
    for inst in sorted(set(instances), key=lambda r: (r.count("/"), r)):
        if inst and any(m and (inst == m or inst.startswith(m + "/")) for m in merged):
            continue
        merged.append(inst)
    return merged


def _find_builtin_copies(
    lib: dict[str, Any], loader_root: Path, rel_dirs: list[str]
) -> tuple[list[str], bool]:
    """Return (matching builtin files, any builtin dir exists)."""
    found: list[str] = []
    any_dir = False
    for rd in rel_dirs:
        bdir = loader_root / rd
        if not bdir.is_dir():
            continue
        any_dir = True
        for p in sorted(bdir.rglob("*")):
            if not p.is_file() or not _lib_matches_name(lib, p.name.lower()):
                continue
            if any(is_disabled_name(part) for part in p.relative_to(bdir).parts):
                continue  # a disabled builtin copy is not loaded by 3DMigoto
            found.append(str(p))
    return found, any_dir


def audit_singletons(
    tree: ModsTree | None,
    libs: list[dict[str, Any]],
    game_id: str,
    loader_root: str | None,
) -> tuple[dict[str, list[str]], list[dict[str, Any]]]:
    """Return legacy ``{lib_id: [files]}`` violations plus rich findings."""
    violations: dict[str, list[str]] = {}
    findings: list[dict[str, Any]] = []
    if tree is None:
        return violations, findings
    game_low = game_id.lower()
    loader_p = Path(loader_root) if loader_root else None
    for lib in libs:
        if not _game_matches(lib.get("games"), game_low):
            continue
        files = [r for r in tree.ini_files if _lib_matches_name(lib, r.rsplit("/", 1)[-1].lower())]
        if not files:
            continue
        instances = _merge_instances([_instance_root(lib, r) for r in files])
        reason: str | None = None
        builtin_paths: list[str] = []
        builtin_dirs = (lib.get("builtin") or {}).get(game_low) or []
        if builtin_dirs:
            if loader_p is not None and loader_p.exists():
                builtin_paths, any_dir = _find_builtin_copies(lib, loader_p, list(builtin_dirs))
                if builtin_paths or any_dir:
                    reason = "duplicate_of_builtin"
            else:
                reason = "duplicate_of_builtin_assumed"
        if reason is None and lib.get("any_copy_in_mods_is_violation"):
            reason = "any_copy_forbidden"
        if reason is None and len(instances) > 1:
            reason = "duplicate_instances"
        if reason is None:
            continue
        abs_files = [str(tree.root / r) for r in files]
        lib_id = str(lib.get("id"))
        violations[lib_id] = abs_files
        findings.append(
            {
                "lib_id": lib_id,
                "label": lib.get("label", lib_id),
                "reason": reason,
                "severity": "error",
                "files": abs_files,
                "instances": [inst or "." for inst in instances],
                "builtin_locations": [
                    str((loader_p or Path("<loader_root>")) / d) for d in builtin_dirs
                ],
                "builtin_files_found": builtin_paths,
                "suggestion": lib.get(
                    "suggestion",
                    "Keep one copy per game Mods root; rename the extra copies to DISABLED_*.",
                ),
            }
        )
    return violations, findings


# --------------------------------------------------------------------------------------
# Foreign content (proxy DLLs, ZML plugins, source repos, tool folders)
# --------------------------------------------------------------------------------------


def _is_source_repo(
    info: _DirInfo, tree: ModsTree, rules: dict[str, Any]
) -> tuple[bool, bool, list[str]]:
    """Return (vcs_present, strong_markers_present, marker_names)."""
    vcs = {d.lower() for d in rules["source_repo_vcs_dirs"]}
    manifests = {f.lower() for f in rules["source_repo_manifest_files"]}
    man_exts = {e.lower() for e in rules["source_repo_manifest_extensions"]}
    code_exts = {e.lower() for e in rules["source_code_extensions"]}
    markers: list[str] = []
    vcs_present = False
    for d in info.subdirs:
        if d.lower() in vcs:
            vcs_present = True
            markers.append(d + "/")
    for f in info.files:
        low = f.lower()
        if low in vcs:  # e.g. ".git" file in worktrees/submodules
            vcs_present = True
            markers.append(f)
        elif low in manifests or os.path.splitext(low)[1] in man_exts:
            markers.append(f)
    src = next(
        (tree.dirs.get(_rel_join(info.rel, d)) for d in info.subdirs if d.lower() == "src"), None
    )
    if src is not None and any(os.path.splitext(f.lower())[1] in code_exts for f in src.files):
        markers.append("src/*")
    strong = any(not m.endswith("/") and m.lower() not in vcs for m in markers)
    return vcs_present, strong, markers


def _is_under(rel: str, claimed: list[str]) -> bool:
    return any(rel == c or rel.startswith(c + "/") for c in claimed)


def mods_root_is_loader_mods(mods_root: Path, loader_root: str | None) -> bool:
    """True when ``mods_root`` looks like a real loader Mods directory (gate for freezing)."""
    if loader_root:
        try:
            if (Path(loader_root) / "Mods").resolve() == mods_root.resolve():
                return True
        except OSError:
            pass
    return mods_root.name.lower() == "mods"


def audit_foreign_content(
    tree: ModsTree | None,
    rules: dict[str, Any],
    game_id: str,
    freeze_allowed: bool,
) -> dict[str, Any]:
    """Detect content that must never live inside a Mods root. Read-only."""
    findings: list[dict[str, Any]] = []
    if tree is None:
        return {"findings": [], "counts": {}, "truncated": False, "freeze_mod_writes": False}

    proxy = {n.lower() for n in rules["proxy_dll_names"]}
    zml_pats = [p.lower() for p in rules["zml_name_patterns"]]
    script_exts = {e.lower() for e in rules["script_extensions"]}
    proxy_freeze = bool(rules.get("proxy_dll_freeze_mod_writes", True)) and freeze_allowed
    game_up = game_id.upper()

    def add(
        category: str,
        code: str,
        severity: str,
        rel: str,
        reason: str,
        suggestion: str,
        freeze: bool,
    ) -> None:
        findings.append(
            {
                "category": category,
                "code": code,
                "severity": severity,
                "path": str(tree.root / rel) if rel else str(tree.root),
                "rel_path": rel or ".",
                "reason": reason,
                "suggestion": suggestion,
                "freeze_mod_writes": freeze,
            }
        )

    claimed: list[str] = []
    ordered = sorted((r for r in tree.dirs if r), key=lambda r: (r.count("/"), r))
    # 1. Directory-level: source repos, then tool folders (topmost only).
    for rel in ordered:
        if _is_under(rel, claimed):
            continue
        info = tree.dirs[rel]
        vcs_present, strong, markers = _is_source_repo(info, tree, rules)
        if strong or (vcs_present and not info.has_mod_ini_subtree):
            add(
                "source_repo",
                "MODS_SOURCE_REPO",
                "warning",
                rel,
                f"Uncompiled source repository markers in Mods: {', '.join(markers)}",
                "Move the source repository outside every Mods directory; install only the built mod/library folder.",
                False,
            )
            claimed.append(rel)
            continue
        if vcs_present:
            add(
                "source_repo",
                "MODS_VCS_CHECKOUT",
                "info",
                rel,
                f"Version-control checkout inside Mods ({', '.join(markers)}); INI files are present so it may be a git-installed mod.",
                "Prefer a plain exported copy of the mod; keep repositories outside Mods.",
                False,
            )
        parent = tree.dirs.get(_parent_rel(rel))
        if (
            not info.has_mod_ini_subtree
            and info.has_script_subtree
            and (parent is None or parent.rel == "" or not parent.has_mod_ini_direct)
        ):
            add(
                "tool_folder",
                "MODS_TOOL_FOLDER",
                "warning",
                rel,
                "Folder contains scripts/executables (.py/.bat/.ps1/.exe…) and no .ini: looks like a tool, not a mod.",
                "Move tool/script folders outside every Mods directory (e.g. next to the loader).",
                False,
            )
            claimed.append(rel)

    # 2. File-level.
    for rel in sorted(tree.dirs, key=lambda r: (r.count("/") + (1 if r else 0), r)):
        info = tree.dirs[rel]
        in_claim = _is_under(rel, claimed) if rel else False
        rel_low = rel.lower()
        for f in info.files:
            low = f.lower()
            ext = os.path.splitext(low)[1]
            f_rel = _rel_join(rel, f)
            if ext == ".dll":
                if low in proxy:
                    if info.has_mod_ini_direct:
                        add(
                            "custom_dll_in_mod",
                            "MODS_PROXY_DLL_INSIDE_MOD",
                            "warning",
                            f_rel,
                            "Graphics-proxy DLL shipped next to a mod .ini (custom-DLL mod; per-mod DRM gate applies).",
                            "Do not install loader/proxy DLLs into Mods; treat this mod as unsupported_drm_protected.",
                            False,
                        )
                    else:
                        add(
                            "proxy_dll",
                            "MODS_PROXY_DLL",
                            "error",
                            f_rel,
                            "Vulkan/DXGI/D3D proxy DLL inside Mods: a loader/ReShade/injector package was unpacked into Mods.",
                            "Move it (and the package it came with) outside Mods; injector DLLs belong only in the loader or game folder.",
                            proxy_freeze,
                        )
                    continue
                if any(p in low for p in zml_pats) or any(p in rel_low for p in zml_pats):
                    add(
                        "zml_plugin",
                        "MODS_ZML_PLUGIN_DLL",
                        "error",
                        f_rel,
                        f"ZML .dll plugin inside the {game_up} Mods tree.",
                        "Install ZML plugins in their own plugin folder outside Mods (never mix into EFMI/Mods).",
                        False,
                    )
                    continue
                if not in_claim and not info.has_mod_ini_direct:
                    add(
                        "foreign_dll",
                        "MODS_FOREIGN_DLL",
                        "warning",
                        f_rel,
                        "Native .dll in a Mods folder without any .ini.",
                        "Move native plugins/DLLs outside Mods unless the mod author documents otherwise.",
                        False,
                    )
            elif rel == "" and ext in script_exts:
                add(
                    "tool_folder",
                    "MODS_TOOL_FILE_IN_ROOT",
                    "warning",
                    f_rel,
                    "Script/executable directly in the Mods root.",
                    "Move tool/script files outside every Mods directory.",
                    False,
                )

    max_n = int(rules.get("max_findings", 200) or 200)
    truncated = len(findings) > max_n
    counts: dict[str, int] = {}
    for fnd in findings:
        counts[fnd["category"]] = counts.get(fnd["category"], 0) + 1
    freeze = any(f["freeze_mod_writes"] for f in findings)
    return {
        "findings": findings[:max_n],
        "counts": counts,
        "truncated": truncated,
        "freeze_mod_writes": freeze,
        "freeze_gate_active": freeze_allowed,
    }


# --------------------------------------------------------------------------------------
# d3dx.ini silent-logs check
# --------------------------------------------------------------------------------------


def _value_token(raw: str) -> str:
    v = raw.split(";", 1)[0].strip().lower()
    return v.split()[0] if v else ""


def d3dx_silent_log_warnings(
    flags: dict[str, Any], expected: dict[str, Any]
) -> list[dict[str, str]]:
    """Warn when d3dx.ini show_warnings / log_level are present and not silent."""
    out: list[dict[str, str]] = []
    if not flags.get("present"):
        return out
    for key in ("show_warnings", "log_level"):
        spec = expected.get(key) or {}
        raw = flags.get(key)
        if raw is None:
            continue
        tok = _value_token(str(raw))
        accepted = {str(a).lower() for a in spec.get("accepted", [spec.get("expected", "")])}
        if tok in accepted:
            continue
        out.append(
            {
                "code": str(spec.get("code", f"D3DX_{key.upper()}_NOT_SILENT")),
                "severity": "warning",
                "message": f"d3dx.ini `{key} = {raw}`; expected `{key} = {spec.get('expected')}` (silent logs).",
                "suggestion": str(spec.get("suggestion", "")),
            }
        )
    return out


# --------------------------------------------------------------------------------------
# Core compat checks (EFMI main.ini OutlineZero v1.0.2)
# --------------------------------------------------------------------------------------


def _squash(s: str) -> str:
    return "".join(s.split()).lower()


def _tree_has_trigger(tree: ModsTree | None, patterns: list[str]) -> list[str]:
    if tree is None:
        return []
    pats = [p.lower() for p in patterns]
    hits: list[str] = []
    for rel in sorted(tree.dirs):
        if rel and any(p in rel.rsplit("/", 1)[-1].lower() for p in pats):
            hits.append(rel)
    for f_rel in tree.ini_files:
        if any(p in f_rel.rsplit("/", 1)[-1].lower() for p in pats):
            hits.append(f_rel)
    return hits[:20]


def _core_text_has_fragments(path: Path, fragments: list[str]) -> bool:
    doc = parse_ini_cst(read_text_lenient(path))
    need = [_squash(f) for f in fragments]
    for ln in doc.get("lines", []):
        if ln.get("kind") in ("comment", "blank"):
            continue
        body = _squash(str(ln.get("raw", "")).split(";", 1)[0])
        if all(n in body for n in need):
            return True
    return False


def audit_core_compat(
    tree: ModsTree | None,
    checks: list[dict[str, Any]],
    game_id: str,
    mods_root: Path,
    loader_root: str | None,
) -> list[dict[str, Any]]:
    """Read-only Core-file compatibility checks triggered by installed mods."""
    results: list[dict[str, Any]] = []
    game_low = game_id.lower()
    for chk in checks:
        core_rel = str(chk.get("core_file", ""))
        candidates: list[Path] = []
        if loader_root:
            candidates.append(Path(loader_root) / core_rel)
        candidates.append(mods_root.parent / core_rel)
        core_path = next((c for c in candidates if c.is_file()), None)
        if not _game_matches(chk.get("games"), game_low) and core_path is None:
            continue
        triggers = _tree_has_trigger(tree, list(chk.get("trigger_name_patterns", [])))
        res: dict[str, Any] = {
            "id": chk.get("id"),
            "core_file": str(core_path or candidates[0]),
            "triggered_by": triggers,
        }
        if not triggers:
            res["status"] = "not_applicable"
        elif core_path is None:
            res["status"] = "unknown_core_file_missing"
        else:
            try:
                ok = _core_text_has_fragments(
                    core_path, list(chk.get("required_line_fragments", []))
                )
            except (OSError, ValueError) as exc:
                res["status"] = "unknown_read_error"
                res["error"] = str(exc)[:200]
                results.append(res)
                continue
            if ok:
                res["status"] = "ok"
            else:
                res.update(
                    {
                        "status": "missing",
                        "code": chk.get("code"),
                        "severity": chk.get("severity", "warning"),
                        "message": chk.get("message"),
                        "suggestion": chk.get("suggestion"),
                    }
                )
        results.append(res)
    return results

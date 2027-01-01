"""Mod folder structure audit (read-only).

Pure, side-effect-free helpers that look at a mod's own folder before anything is declared
"upstream missing / unfixable":

* ``find_missing_file_candidates`` / ``enrich_missing_file_diag`` — for an
  ``INI_MISSING_REFERENCED_FILE`` reference, search the mod root for case-insensitive path
  matches, same-basename files in other subfolders, same-stem files with another extension,
  paths that resolve when a misplaced INI is re-anchored one folder up, and sibling
  ``[Resource*]`` sections whose files do exist (dead ``ResourceMaterialH`` -> ``ResourceMaterial``).
* ``find_misplaced_duplicate_inis`` — an ``.ini`` inside a ``Buffer/``/``Texture/``-like
  subfolder that largely duplicates an INI higher up (``MISPLACED_DUPLICATE_INI``).
* ``audit_mod_folder_structure`` — ``NO_INI_FOUND`` (critical), ``MISSING_PREVIEW`` (warning)
  and ``MISPLACED_DUPLICATE_INI`` for one mod folder.
* ``lint_missing_namespace`` + ``plan_inject_namespace`` — ``MISSING_NAMESPACE`` lint and the
  lossless CST planner behind the ``inject_namespace`` patch op.
* ``detect_default_off_toggles`` — ``DEFAULT_OFF_TOGGLES`` info for "fake failure" mods whose
  persist toggles all default to 0 and that ship ``og_copy`` (vanilla) resources.
* ``classify_duplicate_section`` — severity hint for ``INI_DUPLICATE_SECTION``.

Nothing here writes to disk. The namespace planner only returns new text in the same
``(new_text, description | None)`` shape as ``tools.f5_patch._apply_cst_op``; the write still
goes through ``patch_plan_ini`` -> ``tx_apply_patch``.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .cst_engine import render_cst_raw_lines
from .native_bridge import parse_ini_cst
from .text_codec import read_text_lenient

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
ARCHIVE_EXTS = frozenset({".zip", ".7z", ".rar"})
# Sub-folder names that, in practice, only hold buffers/textures — not INIs.
BUFFER_TEXTURE_DIR_NAMES = frozenset(
    {"buffer", "buffers", "buf", "texture", "textures", "tex", "mesh", "meshes"}
)
PREVIEW_NAME_HINTS = ("preview", "cover", "thumb", "icon", "screenshot", "预览", "封面")
DEFAULT_IGNORED_MARKERS = (".JASM_", "nhd.json", "_emm_notes.json", "EFMI-MCP", "manager_group.ini")
_GAME_NAMESPACE_TAG = {
    "efmi": "endfield",
    "gimi": "genshin",
    "srmi": "starrail",
    "zzmi": "zzz",
    "wwmi": "wuwa",
}
# Section names so common that sharing them says nothing about two INIs being copies.
_GENERIC_SECTIONS = frozenset({"constants", "present"})
_MAX_INDEX_FILES = 50_000


# --------------------------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------------------------


def _is_disabled_rel(rel_parts: Iterable[str]) -> bool:
    return any(part.upper().startswith("DISABLED") for part in rel_parts)


def _is_marker_rel(rel: str, markers: Iterable[str]) -> bool:
    low = rel.lower()
    return any(m.lower() in low for m in markers)


def _diag(
    severity: str,
    rule_id: str,
    file: str,
    line: int | None,
    message: str,
    **extra: Any,
) -> dict[str, Any]:
    d: dict[str, Any] = {
        "severity": severity,
        "rule_id": rule_id,
        "file": file,
        "line": line,
        "message": message,
    }
    d.update(extra)
    return d


def _ref_style_sep(original: str) -> str:
    return "/" if ("/" in original and "\\" not in original) else "\\"


def _rel_for_ini(target: Path, ini_dir: Path, original: str) -> str:
    rel = os.path.relpath(target, ini_dir)
    return rel.replace(os.sep, _ref_style_sep(original)).replace("/", _ref_style_sep(original))


@dataclass
class FileIndex:
    """Lower-cased lookup of every file under a mod root (built once per lint call)."""

    mod_root: Path
    files: list[str] = field(default_factory=list)
    by_lower_path: dict[str, list[str]] = field(default_factory=dict)
    by_lower_name: dict[str, list[str]] = field(default_factory=dict)
    by_lower_stem: dict[str, list[str]] = field(default_factory=dict)
    truncated: bool = False

    @classmethod
    def build(cls, mod_root: str | Path, *, max_files: int = _MAX_INDEX_FILES) -> FileIndex:
        root = Path(mod_root)
        idx = cls(mod_root=root)
        if not root.is_dir():
            return idx
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            if len(idx.files) >= max_files:
                idx.truncated = True
                break
            rel = p.relative_to(root).as_posix()
            idx.files.append(rel)
            idx.by_lower_path.setdefault(rel.lower(), []).append(rel)
            idx.by_lower_name.setdefault(p.name.lower(), []).append(rel)
            idx.by_lower_stem.setdefault(p.stem.lower(), []).append(rel)
        return idx

    def archives(self) -> list[str]:
        return [f for f in self.files if Path(f).suffix.lower() in ARCHIVE_EXTS]


def _resolve_case_insensitive(base: Path, rel_ref: str) -> Path | None:
    """Walk `rel_ref` from `base`, matching each component case-insensitively on disk."""
    cur = base
    parts = [p for p in re.split(r"[\\/]+", rel_ref) if p]
    for i, part in enumerate(parts):
        if part == ".":
            continue
        if part == "..":
            cur = cur.parent
            continue
        try:
            entries = os.listdir(cur)
        except OSError:
            return None
        hit = next((e for e in entries if e == part), None) or next(
            (e for e in entries if e.lower() == part.lower()), None
        )
        if hit is None:
            return None
        cur = cur / hit
        if i < len(parts) - 1 and not cur.is_dir():
            return None
    return cur if cur.is_file() else None


# --------------------------------------------------------------------------------------------
# 1. Missing-file candidate finder
# --------------------------------------------------------------------------------------------


def find_missing_file_candidates(
    mod_root: str | Path,
    ini_dir: str | Path,
    filename: str,
    *,
    file_index: FileIndex | None = None,
    max_candidates: int = 5,
) -> dict[str, Any]:
    """Look inside the mod's own folder for where a missing `filename =` target really is.

    Returns ``{"candidates": [...], "hint": str, "archives_in_mod": [...]}``. Each candidate has
    ``path`` (relative to mod_root), ``suggested_filename`` (relative to the INI's folder, in the
    reference's own separator style) and ``match`` (``case_insensitive_path`` |
    ``ini_misplaced_parent_relative`` | ``same_basename`` | ``same_stem_other_ext``).
    """
    root = Path(mod_root).resolve()
    ini_d = Path(ini_dir).resolve()
    idx = file_index or FileIndex.build(root)
    ref = filename.strip()
    ref_posix = ref.replace("\\", "/")
    base_name = Path(ref_posix).name
    base_low = base_name.lower()
    stem_low = Path(base_name).stem.lower()

    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(target: Path, match: str, note: str) -> None:
        try:
            rel_root = target.resolve().relative_to(root).as_posix()
        except ValueError:
            return
        if rel_root in seen:
            return
        seen.add(rel_root)
        out.append(
            {
                "path": rel_root,
                "suggested_filename": _rel_for_ini(target.resolve(), ini_d, ref),
                "match": match,
                "disabled_path": _is_disabled_rel(Path(rel_root).parts),
                "note": note,
            }
        )

    ci = _resolve_case_insensitive(ini_d, ref)
    if ci is not None:
        add(
            ci,
            "case_insensitive_path",
            "Only the letter case differs; Windows/3DMigoto resolves this, but fix the case for portability.",
        )

    misplaced_parent = ini_d.name.lower() in BUFFER_TEXTURE_DIR_NAMES
    if misplaced_parent:
        up = _resolve_case_insensitive(ini_d.parent, ref)
        if up is not None:
            add(
                up,
                "ini_misplaced_parent_relative",
                f"The reference resolves against '{ini_d.parent.name}/', so this INI itself is likely a misplaced copy inside '{ini_d.name}/'.",
            )

    ini_rel_parts = ()
    try:
        ini_rel_parts = ini_d.relative_to(root).parts
    except ValueError:
        pass

    def _distance(rel: str) -> tuple[int, int, str]:
        parts = Path(rel).parent.parts
        common = 0
        for a, b in zip(parts, ini_rel_parts, strict=False):
            if a.lower() != b.lower():
                break
            common += 1
        return (len(parts) + len(ini_rel_parts) - 2 * common, len(parts), rel)

    for rel in sorted(idx.by_lower_name.get(base_low, []), key=_distance):
        add(root / rel, "same_basename", "Same file name found in another subfolder (moved between Buffer/ and Texture/?).")

    if stem_low:
        for rel in sorted(idx.by_lower_stem.get(stem_low, []), key=_distance):
            if Path(rel).name.lower() == base_low:
                continue
            add(root / rel, "same_stem_other_ext", "Same name with a different extension; check the format before re-pointing.")

    out = out[:max_candidates]
    archives = idx.archives()
    if out:
        hint = (
            f"'{ref}' is not at the referenced path but {len(out)} candidate(s) exist inside the mod folder; "
            "re-point `filename` (or move the file back) instead of treating it as upstream-missing."
        )
    elif archives:
        hint = (
            f"'{ref}' was not found anywhere in the mod folder, which still contains archive(s) "
            f"{archives[:3]}: the package may not have been fully extracted."
        )
    else:
        hint = (
            f"'{ref}' was not found anywhere in the mod folder (any case, any subfolder). Check whether the "
            "original archive was fully extracted before treating it as upstream-missing."
        )
    return {"candidates": out, "hint": hint, "archives_in_mod": archives[:10], "index_truncated": idx.truncated}


def suggest_sibling_resources(
    doc: dict[str, Any],
    ini_dir: str | Path,
    section: str | None,
    *,
    min_common_prefix: int = 11,
    max_candidates: int = 3,
) -> list[dict[str, Any]]:
    """Other [Resource*] sections in the same INI whose file exists and whose name shares a long
    prefix with the dead one (``ResourceMaterialH`` -> ``ResourceMaterial``). A hint only: pointing
    at a sibling texture changes the look, so it is never applied automatically."""
    if not section or not section.lower().startswith("resource"):
        return []
    ini_d = Path(ini_dir)
    dead_low = section.lower()
    res_files = doc.get("symbols", {}).get("resource_files", {})
    scored: list[tuple[int, dict[str, Any]]] = []
    for key, meta in res_files.items():
        if key == dead_low or not meta.get("filename"):
            continue
        fname = str(meta["filename"]).strip()
        if not (ini_d / fname.replace("\\", "/")).exists():
            continue
        common = len(os.path.commonprefix([key, dead_low]))
        if common < min_common_prefix:
            continue
        scored.append(
            (
                common,
                {
                    "section": meta.get("section", key),
                    "filename": fname,
                    "common_prefix_len": common,
                    "note": f"Sibling resource with an existing file; consider `{section}` -> reuse `{meta.get('section', key)}` (visual change, confirm).",
                },
            )
        )
    scored.sort(key=lambda t: (-t[0], t[1]["section"].lower()))
    return [c for _, c in scored[:max_candidates]]


def enrich_missing_file_diag(
    diag: dict[str, Any],
    *,
    mod_root: str | Path,
    ini_dir: str | Path,
    filename: str,
    doc: dict[str, Any] | None = None,
    section: str | None = None,
    file_index: FileIndex | None = None,
) -> dict[str, Any]:
    """Attach ``candidates``, ``sibling_resources`` and ``hint`` to an INI_MISSING_* diagnostic (in place)."""
    found = find_missing_file_candidates(mod_root, ini_dir, filename, file_index=file_index)
    diag["candidates"] = found["candidates"]
    if found["archives_in_mod"]:
        diag["archives_in_mod"] = found["archives_in_mod"]
    siblings = suggest_sibling_resources(doc, ini_dir, section) if doc is not None else []
    hint = found["hint"]
    if siblings and not found["candidates"]:
        hint += f" Sibling resource fallback available: [{siblings[0]['section']}] -> {siblings[0]['filename']}."
    if siblings:
        diag["sibling_resources"] = siblings
    diag["hint"] = hint
    return diag


# --------------------------------------------------------------------------------------------
# 2. Misplaced duplicate INI
# --------------------------------------------------------------------------------------------


def _ini_fingerprint(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_bytes()
        src = read_text_lenient(path)
    except OSError:
        return None
    doc = parse_ini_cst(src)
    syms = doc.get("symbols", {})
    sections = {
        s["name"].lower() for s in doc.get("sections", []) if s["name"].lower() not in _GENERIC_SECTIONS
    }
    hashes = {h["hash"].lower() for h in syms.get("hashes", [])}
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "items": {f"s:{s}" for s in sections} | {f"h:{h}" for h in hashes},
        "filename_refs": [f["filename"] for f in syms.get("filename_refs", [])],
    }


def _active_inis(root: Path, markers: Iterable[str]) -> list[str]:
    out: list[str] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() != ".ini":
            continue
        rel_parts = p.relative_to(root).parts
        rel = p.relative_to(root).as_posix()
        if _is_disabled_rel(rel_parts) or _is_marker_rel(rel, markers):
            continue
        out.append(rel)
    return out


def find_misplaced_duplicate_inis(
    mod_root: str | Path,
    *,
    markers: Iterable[str] | None = None,
    min_overlap: float = 0.6,
    min_common_items: int = 2,
    game_id: str = "<game_id>",
) -> list[dict[str, Any]]:
    """Flag INIs inside Buffer/Texture-like folders that largely copy an INI in an ancestor folder.

    3DMigoto loads every non-DISABLED INI, and resolves its relative `filename =` paths against
    its own folder — so a stray copy in ``Buffer/`` both double-binds hashes and produces a burst
    of missing-file errors. The fix is the existing non-destructive ``disable_conflicting_mod``
    rename (``DISABLED_<name>.ini``); this function only proposes it.
    """
    root = Path(mod_root).resolve()
    mk = list(markers) if markers is not None else list(DEFAULT_IGNORED_MARKERS)
    inis = _active_inis(root, mk)
    fps: dict[str, dict[str, Any]] = {}
    for rel in inis:
        fp = _ini_fingerprint(root / rel)
        if fp is not None:
            fps[rel] = fp

    diags: list[dict[str, Any]] = []
    for cand in inis:
        cand_parent = Path(cand).parent
        if not any(part.lower() in BUFFER_TEXTURE_DIR_NAMES for part in cand_parent.parts):
            continue
        cfp = fps.get(cand)
        if cfp is None:
            continue
        best: tuple[float, int, str] | None = None
        for other in inis:
            if other == cand:
                continue
            other_parent = Path(other).parent
            if any(part.lower() in BUFFER_TEXTURE_DIR_NAMES for part in other_parent.parts):
                continue
            # "Higher up": the other INI's folder must be an ancestor of the candidate's folder.
            if other_parent.parts != cand_parent.parts[: len(other_parent.parts)]:
                continue
            ofp = fps.get(other)
            if ofp is None:
                continue
            if cfp["sha256"] == ofp["sha256"]:
                score, common = 1.0, len(cfp["items"])
            else:
                common = len(cfp["items"] & ofp["items"])
                score = common / max(1, len(cfp["items"]))
            if best is None or (score, common) > (best[0], best[1]):
                best = (score, common, other)
        if best is None:
            continue
        score, common, original = best
        identical = cfp["sha256"] == fps[original]["sha256"]
        if not identical and (score < min_overlap or common < min_common_items):
            continue
        cand_dir = root / cand_parent
        orig_dir = root / Path(original).parent
        missing_here = [f for f in cfp["filename_refs"] if not (cand_dir / f.replace("\\", "/")).exists()]
        resolve_at_orig = [f for f in missing_here if (orig_dir / f.replace("\\", "/")).exists()]
        disabled_name = (cand_parent / f"DISABLED_{Path(cand).name}").as_posix()
        diags.append(
            _diag(
                "warning",
                "MISPLACED_DUPLICATE_INI",
                cand,
                None,
                (
                    f"'{cand}' sits in a buffer/texture subfolder and duplicates {round(score * 100)}% of the sections/hashes "
                    f"of '{original}'{' (byte-identical)' if identical else ''}; {len(missing_here)} of its file reference(s) "
                    f"are missing from its own folder ({len(resolve_at_orig)} resolve next to '{original}')."
                ),
                duplicate_of=original,
                overlap=round(score, 3),
                byte_identical=identical,
                missing_refs_here=len(missing_here),
                refs_resolving_at_original=len(resolve_at_orig),
                hint=(
                    "Likely an extraction/packaging leftover. Disable it (rename to DISABLED_*, never delete) rather than "
                    "fixing its paths; the missing-file errors it causes are not upstream-missing assets."
                ),
                suggested_plan={
                    "tool": "patch_plan_ini",
                    "args": {
                        "cst_handle": "<cst_handle of any INI parsed with this mod_root>",
                        "game_id": game_id,
                        "operations": ["disable_conflicting_mod"],
                        "disable_rel_path": cand,
                    },
                    "result_rename_to": disabled_name,
                },
            )
        )
    return diags


# --------------------------------------------------------------------------------------------
# 3. Folder-level audit: NO_INI_FOUND / MISSING_PREVIEW (+ misplaced duplicates)
# --------------------------------------------------------------------------------------------


def _looks_like_mods_root(root: Path) -> bool:
    """A Mods/ root (several child folders that each hold an INI) is not a single mod folder."""
    hits = 0
    try:
        children = sorted(root.iterdir())
    except OSError:
        return False
    for child in children:
        if child.is_dir() and any(p.suffix.lower() == ".ini" for p in child.iterdir() if p.is_file()):
            hits += 1
            if hits >= 2:
                return True
    return False


def find_preview_images(root: Path, idx: FileIndex, referenced: set[str]) -> list[str]:
    """Images that are a preview/cover: not used as a texture by any INI, and either at the mod root
    or named like a preview (any depth ≤ 2)."""
    out: list[str] = []
    for rel in idx.files:
        p = Path(rel)
        if p.suffix.lower() not in IMAGE_EXTS or _is_disabled_rel(p.parts):
            continue
        if rel.lower() in referenced:
            continue
        name_low = p.name.lower()
        if len(p.parts) == 1 or (
            len(p.parts) <= 3 and any(h in name_low or h in p.parent.as_posix().lower() for h in PREVIEW_NAME_HINTS)
        ):
            out.append(rel)
    return out


def audit_mod_folder_structure(
    mod_root: str | Path,
    *,
    markers: Iterable[str] | None = None,
    game_id: str | None = None,
    check_preview: bool = True,
) -> list[dict[str, Any]]:
    """Folder-level diagnostics for ONE mod folder (``mod_scan_workspace`` output hook)."""
    root = Path(mod_root).resolve()
    if not root.is_dir():
        return []
    mk = list(markers) if markers is not None else list(DEFAULT_IGNORED_MARKERS)
    idx = FileIndex.build(root)
    diags: list[dict[str, Any]] = []
    active = _active_inis(root, mk)
    disabled_inis = [
        f for f in idx.files if Path(f).suffix.lower() == ".ini" and _is_disabled_rel(Path(f).parts)
    ]

    referenced: set[str] = set()
    for rel in active:
        try:
            doc = parse_ini_cst(read_text_lenient(root / rel))
        except OSError:
            continue
        ini_dir = (root / rel).parent
        for fref in doc.get("symbols", {}).get("filename_refs", []):
            tgt = (ini_dir / fref["filename"].replace("\\", "/")).resolve()
            try:
                referenced.add(tgt.relative_to(root).as_posix().lower())
            except ValueError:
                continue

    if not active:
        archives = idx.archives()
        images = [f for f in idx.files if Path(f).suffix.lower() in IMAGE_EXTS]
        others = [f for f in idx.files if f not in images and f not in archives]
        reasons: list[str] = []
        if archives:
            reasons.append(f"contains unextracted archive(s) {archives[:3]}")
        if disabled_inis:
            reasons.append(f"only disabled INI(s) {disabled_inis[:3]}")
        if images and len(others) <= 2 and not archives:
            reasons.append("only a preview image and name/info file(s): looks like an empty-shell upstream package")
        hint = (
            "Check the original archive first (fully extracted? nested folder? wrong download?) before calling it unfixable."
        )
        diags.append(
            _diag(
                "critical",
                "NO_INI_FOUND",
                ".",
                None,
                f"No active .ini found in mod folder '{root.name}' ({len(idx.files)} file(s))"
                + (f": {'; '.join(reasons)}." if reasons else "."),
                files=idx.files[:20],
                archives_in_mod=archives[:10],
                disabled_inis=disabled_inis[:10],
                hint=hint,
            )
        )

    if check_preview and not _looks_like_mods_root(root):
        previews = find_preview_images(root, idx, referenced)
        if not previews:
            diags.append(
                _diag(
                    "warning",
                    "MISSING_PREVIEW",
                    ".",
                    None,
                    f"Mod folder '{root.name}' has no preview/cover image.",
                    hint="Restore the cover from the original archive (managers show it as the mod thumbnail); cosmetic only.",
                )
            )

    diags.extend(find_misplaced_duplicate_inis(root, markers=mk, game_id=game_id or "<game_id>"))
    return diags


# --------------------------------------------------------------------------------------------
# 4. MISSING_NAMESPACE lint + inject_namespace planner
# --------------------------------------------------------------------------------------------

_SLUG_BAD = re.compile(r"[^a-z0-9_]+")


def make_slug(name: str, *, max_len: int = 48) -> str:
    """ASCII ``[a-z0-9_]`` slug; names with non-ASCII text get a short stable hash suffix so two
    differently-named (e.g. Chinese) mods never collapse to the same namespace."""
    base = _SLUG_BAD.sub("_", name.lower()).strip("_")
    base = re.sub(r"_+", "_", base)[:max_len].strip("_")
    lossy = (not base) or any(ord(ch) > 127 for ch in name)
    if lossy:
        h = hashlib.sha1(name.encode("utf-8")).hexdigest()[:6]
        base = f"{base}_{h}" if base else f"mod_{h}"
    return base


def _sanitize_prefix(prefix: str) -> str:
    parts = [make_slug(p) for p in re.split(r"[\\/]+", prefix) if re.search(r"[A-Za-z0-9]", p)]
    return "\\".join(parts) or "batchfix"


def suggest_namespace(
    mod_name: str,
    *,
    game_id: str | None = None,
    ini_stem: str | None = None,
    prefix: str = "batchfix",
) -> str:
    """``batchfix\\endfield_<slug>`` style namespace (``<prefix>\\<game tag>_<slug>``)."""
    tag = _GAME_NAMESPACE_TAG.get((game_id or "").lower()) or make_slug(game_id or "mod")
    slug = make_slug(mod_name if not ini_stem else f"{mod_name}_{ini_stem}")
    return f"{_sanitize_prefix(prefix)}\\{tag}_{slug}"


def namespace_for_ini(
    mod_root: str | Path,
    rel_path: str,
    *,
    game_id: str | None = None,
    prefix: str = "batchfix",
    markers: Iterable[str] | None = None,
) -> str:
    """Deterministic namespace for one INI: the mod folder name, plus the INI's relative path when
    the mod has more than one active INI (namespaces must be unique across all loaded INIs)."""
    root = Path(mod_root)
    mk = list(markers) if markers is not None else list(DEFAULT_IGNORED_MARKERS)
    multi = len(_active_inis(root, mk)) > 1 if root.is_dir() else False
    stem = Path(rel_path).with_suffix("").as_posix().replace("/", "_") if multi else None
    return suggest_namespace(root.resolve().name, game_id=game_id, ini_stem=stem, prefix=prefix)


def _has_namespace(doc: dict[str, Any]) -> bool:
    if doc.get("namespaces"):
        return True
    return any(
        ln.get("kind") == "key_value" and str(ln.get("key", "")).strip().lower() == "namespace"
        for ln in doc.get("lines", [])
    )


def _persist_vars(doc: dict[str, Any]) -> list[str]:
    return list(doc.get("symbols", {}).get("variables_declared", {}).get("persist", []))


def lint_missing_namespace(
    doc: dict[str, Any],
    *,
    game_id: str,
    rel_path: str,
    mod_root: str | Path | None = None,
    markers: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """MISSING_NAMESPACE — only where an explicit namespace actually matters.

    Without ``namespace =`` 3DMigoto keys the INI by its file path. That matters when:
    * the game is EFMI (Endfield batches rename/move mod folders a lot; the user's batch fixed 61);
    * the INI declares ``persist`` variables (their saved state in d3dx_user.ini is keyed by the
      namespace/path, so a folder rename or DISABLED_ toggle silently resets the toggles);
    * the mod has more than one active INI (cross-INI ``Resource\\ns\\X`` references need a name).
    Otherwise no diagnostic is emitted. Severity: warning for EFMI, info elsewhere.
    """
    if _has_namespace(doc) or not doc.get("sections"):
        return []
    reasons: list[str] = []
    gid = (game_id or "").lower()
    if gid == "efmi":
        reasons.append("EFMI mod")
    persist = _persist_vars(doc)
    if persist:
        reasons.append(f"declares persist variable(s) {persist[:4]}")
    ns = None
    if mod_root is not None:
        root = Path(mod_root)
        mk = list(markers) if markers is not None else list(DEFAULT_IGNORED_MARKERS)
        if root.is_dir() and len(_active_inis(root, mk)) > 1:
            reasons.append("mod has more than one active INI")
        ns = namespace_for_ini(root, rel_path, game_id=gid or None, markers=mk)
    if not reasons:
        return []
    if ns is None:
        ns = suggest_namespace(Path(rel_path).stem, game_id=gid or None)
    first = doc["sections"][0]["start_line"]
    return [
        _diag(
            "warning" if gid == "efmi" else "info",
            "MISSING_NAMESPACE",
            rel_path,
            first,
            f"INI has no `namespace =` line ({'; '.join(reasons)}).",
            suggested_namespace=ns,
            suggested_operation="inject_namespace",
            hint=(
                "Inject a unique namespace before the first section. Note: saved persist values in d3dx_user.ini are "
                "keyed by namespace, so toggles reset once after injection."
            ),
        )
    ]


def _dominant_eol(doc: dict[str, Any]) -> str:
    counts: dict[str, int] = {}
    for ln in doc.get("lines", []):
        eol = ln.get("eol")
        if eol is None:
            raw = ln.get("raw", "")
            eol = "\r\n" if raw.endswith("\r\n") else ("\n" if raw.endswith("\n") else "")
        if eol:
            counts[eol] = counts.get(eol, 0) + 1
    if not counts:
        return "\n"
    return max(counts.items(), key=lambda kv: kv[1])[0]


_NAMESPACE_OK = re.compile(r"^[A-Za-z0-9_]+(?:\\[A-Za-z0-9_]+)*$")


def plan_inject_namespace(doc: dict[str, Any], namespace: str) -> tuple[str, str | None]:
    """Insert ``namespace = <ns>`` before the first section header (lossless CST, idempotent).

    Same contract as ``f5_patch._apply_cst_op``: returns ``(new_text, description | None)``; text
    is unchanged (and description None) when a namespace already exists or there is no section.
    BOM and the file's dominant line ending are preserved; every other raw line is untouched.
    """
    raw_out = [ln["raw"] for ln in doc.get("lines", [])]
    if _has_namespace(doc) or not doc.get("sections"):
        return render_cst_raw_lines(doc, raw_out), None
    if not _NAMESPACE_OK.match(namespace):
        raise ValueError(f"Refusing unsafe namespace value: {namespace!r}")
    eol = _dominant_eol(doc)
    first_idx = doc["sections"][0]["start_line"] - 1
    # Lines before a section header always end with an EOL (splitlines keepends), so a pure
    # insertion leaves every existing raw line byte-identical. Blank separator after the key.
    raw_out[first_idx:first_idx] = [f"namespace = {namespace}{eol}", eol]
    return render_cst_raw_lines(doc, raw_out), f"Injected `namespace = {namespace}` before [{doc['sections'][0]['name']}]"


# --------------------------------------------------------------------------------------------
# 5. DEFAULT_OFF_TOGGLES
# --------------------------------------------------------------------------------------------


def _var_pattern(var: str) -> re.Pattern[str]:
    return re.compile(re.escape(var.lower()) + r"(?![A-Za-z0-9_])")


def _num_is_zero(value: str) -> bool:
    v = value.split(";", 1)[0].strip()
    try:
        return float(v) == 0.0
    except ValueError:
        return False


def _num_or_none(value: str) -> float | None:
    v = value.split(";", 1)[0].strip()
    try:
        return float(v)
    except ValueError:
        return None


# Three-valued condition evaluation (True / False / None = unknown). Only the subset needed to
# decide what a mod renders out of the box: numbers, local `$var` (persist toggles at their
# declared default), ! && || ( ) and the six comparisons. Anything else (arithmetic, builtins such
# as `time`, `$\ns\var`, unknown/non-persist variables, syntax errors) is unknown, and an unknown
# anywhere makes the detector stay silent (conservative).
_COND_TOKEN = re.compile(r"\s*(?:(\$[A-Za-z_][A-Za-z0-9_]*)|(\d+(?:\.\d*)?|\.\d+)|(==|!=|<=|>=|&&|\|\||[<>!()]))")


class _CondUnknown(Exception):
    pass


def _tokenize_cond(expr: str) -> list[tuple[str, str]]:
    toks: list[tuple[str, str]] = []
    pos = 0
    expr = expr.rstrip()
    while pos < len(expr):
        m = _COND_TOKEN.match(expr, pos)
        if not m or m.end() == pos:
            raise _CondUnknown(expr[pos:])
        var, num, op = m.groups()
        if var is not None:
            if expr[m.end() : m.end() + 1] == "\\":  # `$\ns\var` / namespaced: not local
                raise _CondUnknown(var)
            toks.append(("var", var.lower()))
        elif num is not None:
            toks.append(("num", num))
        else:
            toks.append(("op", op))
        pos = m.end()
        while pos < len(expr) and expr[pos].isspace():
            pos += 1
    return toks


def _eval_cond(expr: str, env: dict[str, float]) -> bool | None:
    """Evaluate a 3DMigoto ``if`` condition with ``env`` (lower-case ``$var`` → value)."""
    try:
        toks = _tokenize_cond(expr)
        if not toks:
            return None
        pos = 0

        def peek() -> tuple[str, str] | None:
            return toks[pos] if pos < len(toks) else None

        def take() -> tuple[str, str]:
            nonlocal pos
            if pos >= len(toks):
                raise _CondUnknown("eof")
            pos += 1
            return toks[pos - 1]

        def primary() -> float | None:
            t = take()
            if t == ("op", "("):
                v = or_expr()
                if take() != ("op", ")"):
                    raise _CondUnknown(")")
                return v
            if t == ("op", "!"):
                v = primary()
                return None if v is None else float(v == 0.0)
            if t[0] == "num":
                return float(t[1])
            if t[0] == "var":
                if t[1] not in env:
                    raise _CondUnknown(t[1])
                return env[t[1]]
            raise _CondUnknown(t[1])

        def comparison() -> float | None:
            left = primary()
            nxt = peek()
            if nxt and nxt[0] == "op" and nxt[1] in ("==", "!=", "<", ">", "<=", ">="):
                op = take()[1]
                right = primary()
                if left is None or right is None:
                    return None
                res = {
                    "==": left == right,
                    "!=": left != right,
                    "<": left < right,
                    ">": left > right,
                    "<=": left <= right,
                    ">=": left >= right,
                }[op]
                return float(res)
            return left

        def and_expr() -> float | None:
            v = comparison()
            while peek() == ("op", "&&"):
                take()
                r = comparison()
                v = _and3(v, r)
            return v

        def or_expr() -> float | None:
            v = and_expr()
            while peek() == ("op", "||"):
                take()
                r = and_expr()
                v = _or3(v, r)
            return v

        val = or_expr()
        if pos != len(toks):
            raise _CondUnknown("trailing")
        return None if val is None else val != 0.0
    except _CondUnknown:
        return None


def _and3(a: float | None, b: float | None) -> float | None:
    if a == 0.0 or b == 0.0:
        return 0.0
    if a is None or b is None:
        return None
    return 1.0


def _or3(a: float | None, b: float | None) -> float | None:
    if (a is not None and a != 0.0) or (b is not None and b != 0.0):
        return 1.0
    if a is None or b is None:
        return None
    return 0.0


def _not3(a: bool | None) -> bool | None:
    return None if a is None else not a


def _band(a: bool | None, b: bool | None) -> bool | None:
    if a is False or b is False:
        return False
    if a is None or b is None:
        return None
    return True


def _bor(a: bool | None, b: bool | None) -> bool | None:
    if a is True or b is True:
        return True
    if a is None or b is None:
        return None
    return False


_CF_HEAD = re.compile(r"^\s*(else\s+if|elif|if|else|endif)\b(.*)$", re.IGNORECASE)


def _gated_lines_at_default(
    lines: list[dict[str, Any]], gating_vars: set[str], env: dict[str, float]
) -> list[tuple[dict[str, Any], bool | None]] | None:
    """For every content line inside a conditional chain that mentions a gating toggle, say
    whether it runs at the declared defaults (True/False/None=unknown). Returns None when the
    control flow itself cannot be followed (unbalanced if/endif, unknown directive)."""
    out: list[tuple[dict[str, Any], bool | None]] = []
    # frame: [active, taken, gated]
    stack: list[list[Any]] = []
    cur_section: str | None = None
    for ln in lines:
        if ln.get("section_kind") in ("constants", "key"):
            continue
        if ln.get("section") != cur_section:
            if stack:
                return None
            cur_section = ln.get("section")
        kind = ln.get("kind")
        if kind == "control_flow":
            m = _CF_HEAD.match(ln.get("raw", "").split(";", 1)[0])
            if not m:
                return None
            head = re.sub(r"\s+", " ", m.group(1).lower())
            rest = m.group(2)
            mentions = any(_var_pattern(v).search(rest.lower()) for v in gating_vars)
            if head == "if":
                c = _eval_cond(rest, env)
                stack.append([c, c, mentions])
            elif head in ("else if", "elif"):
                if not stack:
                    return None
                fr = stack[-1]
                c = _eval_cond(rest, env)
                fr[0] = _band(_not3(fr[1]), c)
                fr[1] = _bor(fr[1], c)
                fr[2] = fr[2] or mentions
            elif head == "else":
                if not stack:
                    return None
                fr = stack[-1]
                fr[0] = _not3(fr[1])
                fr[1] = True
            else:  # endif
                if not stack:
                    return None
                stack.pop()
            continue
        if kind != "key_value" or not stack or not any(fr[2] for fr in stack):
            continue
        if str(ln.get("key", "")).strip().startswith("$"):
            continue  # variable assignment, not a draw/resource binding
        active: bool | None = True
        for fr in stack:
            active = _band(active, fr[0])
        out.append((ln, active))
    if stack:
        return None
    return out


def detect_default_off_toggles(
    doc: dict[str, Any],
    *,
    rel_path: str,
    mod_root: str | Path | None = None,
    file_index: FileIndex | None = None,
) -> list[dict[str, Any]]:
    """DEFAULT_OFF_TOGGLES (info): with every persist toggle at its declared default, no gated
    replacement (non-og_copy) line runs and the mod ships ``og_copy`` (vanilla) resources, so out of
    the box it renders the vanilla look. That is a "looks broken but isn't" case: tell the user the
    toggle keys instead of deleting the mod.

    Conditions are evaluated (``== != < > <= >= ! && || ()``, ``$x`` truthiness, if/else if/elif/
    else/endif, nesting). Anything that cannot be evaluated (other variables, arithmetic, builtins,
    namespaced vars, unbalanced blocks) counts as unknown and suppresses the report."""
    lines = doc.get("lines", [])
    toggles: dict[str, dict[str, Any]] = {}
    for ln in lines:
        if ln.get("kind") != "key_value" or ln.get("section_kind") != "constants":
            continue
        tokens = str(ln.get("key", "")).split()
        low = [t.lower() for t in tokens]
        var = next((t for t in tokens if t.startswith("$")), None)
        if var and "persist" in low:
            toggles[var.lower()] = {
                "variable": var,
                "default": ln.get("value", "").split(";", 1)[0].strip(),
                "line": ln["line_no"],
                "is_zero": _num_is_zero(ln.get("value", "")),
            }
    if not toggles:
        return []

    cond_lines = [
        ln["raw"].lower()
        for ln in lines
        if ln.get("kind") == "control_flow" and ln.get("section_kind") not in ("constants", "key")
    ]
    gating = {v: t for v, t in toggles.items() if any(_var_pattern(v).search(c) for c in cond_lines)}
    if not gating:
        return []
    # Evaluate every gated branch with each persist toggle at its declared default. Report only
    # when we can prove that no replacement (non-og_copy) content runs out of the box; any
    # unknown condition / default / control flow → stay silent.
    env: dict[str, float] = {}
    for v, t in toggles.items():
        num = _num_or_none(t["default"])
        if num is not None:
            env[v] = num
    gated = _gated_lines_at_default(lines, set(gating), env)
    if not gated:
        return []
    # Resource sections whose own name or filename marks them as og_copy (vanilla) copies.
    vanilla_res: set[str] = set()
    for sec in doc.get("sections", []):
        body = " ".join(ln.get("raw", "") for ln in lines[sec["start_line"] - 1 : sec["end_line"]])
        if any(m in body.lower() for m in ("og_copy", "ogcopy")):
            vanilla_res.add(sec["name"].lower())
    for ln, runs in gated:
        raw_low = ln.get("raw", "").split(";", 1)[0].lower()
        is_vanilla = "og_copy" in raw_low or "ogcopy" in raw_low or any(
            tok in vanilla_res for tok in re.split(r"[\s,]+", str(ln.get("value", "")).split(";", 1)[0].lower())
        )
        if runs is None:
            return []
        if runs and not is_vanilla:
            return []

    og_evidence: list[str] = []
    for sec in doc.get("sections", []):
        if "og_copy" in sec["name"].lower() or "ogcopy" in sec["name"].lower():
            og_evidence.append(f"[{sec['name']}]")
    for fref in doc.get("symbols", {}).get("filename_refs", []):
        if "og_copy" in fref["filename"].lower():
            og_evidence.append(fref["filename"])
    if mod_root is not None:
        idx = file_index or FileIndex.build(mod_root)
        og_evidence.extend(f for f in idx.files if "og_copy" in f.lower())
    og_evidence = list(dict.fromkeys(og_evidence))
    if not og_evidence:
        return []

    # [Key*] bindings: section `key = ...` plus `$var = a,b` cycles.
    sections_by_start = {s["start_line"]: s for s in doc.get("sections", [])}
    key_bindings: dict[str, list[dict[str, Any]]] = {}
    for sec in sections_by_start.values():
        if sec.get("kind") != "key":
            continue
        kvs = [ln for ln in lines[sec["start_line"] - 1 : sec["end_line"]] if ln.get("kind") == "key_value"]
        keys = [ln["value"].split(";", 1)[0].strip() for ln in kvs if ln["key"].strip().lower() == "key"]
        ktype = next((ln["value"].strip() for ln in kvs if ln["key"].strip().lower() == "type"), None)
        for ln in kvs:
            k_low = ln["key"].strip().lower()
            if k_low in gating:
                key_bindings.setdefault(k_low, []).append(
                    {
                        "section": sec["name"],
                        "keys": keys,
                        "type": ktype,
                        "values": ln["value"].split(";", 1)[0].strip(),
                    }
                )

    listed = []
    for v, t in sorted(gating.items(), key=lambda kv: kv[1]["line"]):
        listed.append(
            {
                "variable": t["variable"],
                "default": t["default"],
                "line": t["line"],
                "key_bindings": key_bindings.get(v, []),
            }
        )
    key_summary = "; ".join(
        f"{t['variable']}: " + (", ".join("/".join(b["keys"]) or b["section"] for b in t["key_bindings"]) or "no key bound")
        for t in listed
    )
    return [
        _diag(
            "info",
            "DEFAULT_OFF_TOGGLES",
            rel_path,
            listed[0]["line"],
            (
                f"At their declared defaults the {len(listed)} persist toggle(s) gating the overrides select no "
                f"replacement draw and the mod ships og_copy (vanilla) resources, so it draws the vanilla look until "
                f"toggled — not a broken mod. Keys: {key_summary}."
            ),
            toggles=listed,
            og_copy_evidence=og_evidence[:10],
            hint=(
                "Tell the user which keys to press instead of deleting/rewriting the mod. A value already saved in "
                "d3dx_user.ini overrides these defaults."
            ),
        )
    ]


# --------------------------------------------------------------------------------------------
# DUP_SECTION severity hint
# --------------------------------------------------------------------------------------------


def _section_body(doc: dict[str, Any], start_line: int) -> list[str]:
    sec = next((s for s in doc.get("sections", []) if s["start_line"] == start_line), None)
    if sec is None:
        return []
    body = []
    for ln in doc["lines"][sec["start_line"] : sec["end_line"]]:
        if ln.get("kind") in ("blank", "comment"):
            continue
        body.append(" ".join(ln["raw"].split()).lower())
    return body


def classify_duplicate_section(doc: dict[str, Any], dup: dict[str, Any]) -> dict[str, Any]:
    """Severity hint for one ``symbols.duplicate_sections`` entry.

    * ``identical_body`` -> warning: every copy has the same non-comment content, so whichever copy
      the loader keeps, behaviour is the same.
    * ``template_shared_section`` -> warning: [Constants]/[Present]/[CommandList*]/[Key*] duplicates,
      which old CrossIB / Present export templates are known to emit (the user's Endfield batch left
      67 of them and the mods work). 3DMigoto itself only logs a WARNING for duplicate sections.
    * ``conflicting_override`` -> error (unchanged): differing [TextureOverride*]/[ShaderOverride*]/
      [Resource*] bodies, where a dropped copy changes what is drawn.
    Never suggests deleting a section.
    """
    name = dup["name"]
    low = name.lower()
    bodies = [tuple(_section_body(doc, ln)) for ln in dup.get("lines", [])]
    if bodies and all(b == bodies[0] for b in bodies):
        return {
            "pattern": "identical_body",
            "severity": "warning",
            "hint": f"All {len(bodies)} copies of [{name}] are identical; harmless redundancy, keep as is.",
        }
    if low in ("constants", "present") or low.startswith(("commandlist", "key")) or "crossib" in low:
        return {
            "pattern": "template_shared_section",
            "severity": "warning",
            "hint": (
                f"[{name}] duplicated with different bodies — typical of old CrossIB/Present export templates. "
                "The loader keeps one copy; verify in game before merging, do not force-delete."
            ),
        }
    return {
        "pattern": "conflicting_override",
        "severity": "error",
        "hint": f"[{name}] is defined more than once with different content; only one copy takes effect.",
    }

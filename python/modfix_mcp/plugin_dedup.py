"""Read-only detection of duplicate mod / plugin copies with version keep-best suggestions.

Three detectors, all pure reads (no file is written, renamed, moved or deleted):

1. **Exact content duplicates** – two mod folders (or a folder and a ``.zip`` of it) whose
   *content fingerprint* is identical. The fingerprint is the SHA-256 of the sorted list of
   ``(relative path, sha256)`` pairs of every counted file.

   Not counted (documented decision):

   * any path part starting with ``DISABLED`` (already disabled by the user / a manager,
     AGENTS.md invariant 5) and host-manager markers (``rules/managers/known_markers.json``);
   * preview images (``.png .jpg .jpeg .webp .gif .bmp``; *not* ``.dds`` which are game
     textures) because managers re-download / regenerate previews, so two copies of the same
     mod routinely differ only there;
   * OS junk (``Thumbs.db``, ``desktop.ini``, ``.DS_Store``);
   * a single wrapper directory (``Mod/Mod/...`` vs ``Mod/...``) is stripped so a
     double-extracted copy still matches.

   Paths are compared case-insensitively (Windows semantics). A cheap ``(path, size)``
   signature is computed first; file contents are only hashed for units whose size
   signature collides with another unit, so big Mods trees are not fully re-read.

2. **Same mod, different version** – units grouped by GameBanana id (``gamebanana.com/mods/<id>``
   in readme/txt/url/json text or INI *comment* lines, or ``gb<id>`` / ``GB <id>`` in the folder
   name) or, when no id is known, by a normalised name (version tokens, copy markers and
   punctuation removed). Versions (``v1.3``, ``1.4.9``, ``v0.3.2-beta``) are parsed into a
   comparable key; the highest/most stable becomes ``keep`` and the rest become
   ``archive_candidates``. Missing or tied versions → ``decision = "undecided"``.

3. **Nested duplicate INIs** – the same INI bytes appearing more than once inside one mod
   tree (typically parent/child folders after a double extraction). Every copy re-registers
   the same ``hash =`` overrides, which the loader reports as duplicate-hash conflicts.

All suggestions are *moves to an archive folder outside Mods* (never deletes). The only
write route in modfix-mcp stays ``patch_plan_ini(operations=["disable_conflicting_mod"],
disable_rel_path=...)`` → ``tx_apply_patch`` (rename to ``DISABLED_*``); each candidate
lists the INI paths such a plan would disable.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .native_bridge import parse_ini_cst
from .text_codec import decode_text_lenient

PREVIEW_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
JUNK_FILE_NAMES = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
ARCHIVE_EXTS = frozenset({".zip", ".7z", ".rar"})
_META_TEXT_EXTS = frozenset({".txt", ".md", ".url", ".json", ".ini"})
_META_MAX_BYTES = 256 * 1024
_META_MAX_DEPTH = 3
_DEFAULT_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024

_FALLBACK_MARKERS = (
    ".JASM_",
    "nhd.json",
    "_emm_notes.json",
    "EFMI-MCP",
    ".bak_panel",
    "nrmm_keypress.txt",
    "manager_group.ini",
    "skipped-mods.json",
)

_GB_URL_RE = re.compile(r"gamebanana\.com/(?:mods|tools|wips)/(?:[a-z]+/)?(\d{3,8})", re.IGNORECASE)
_GB_NAME_RE = re.compile(r"(?<![A-Za-z0-9])gb[\s_\-#]?(\d{3,8})(?![0-9])", re.IGNORECASE)
_STAB = r"(?:[\s._\-]?(alpha|beta|preview|pre|test|rc)\.?(\d*))?"
_VER_PREFIXED_RE = re.compile(
    r"(?<![A-Za-z0-9])v(?:er(?:sion)?)?[\s._\-]?(\d+(?:\.\d+){0,3})" + _STAB + r"(?![0-9])",
    re.IGNORECASE,
)
_VER_DOTTED_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+){1,3})" + _STAB + r"(?![\w.])", re.IGNORECASE)
_VER_FIELD_RE = re.compile(
    r"\bversion\b\s*[:=：]?\s*v?(\d+(?:\.\d+){0,3})" + _STAB + r"(?![0-9])", re.IGNORECASE
)
_STABILITY_RANK = {"alpha": 0, "beta": 1, "preview": 2, "pre": 2, "test": 2, "rc": 3, "": 4}
# Only real copy markers are stripped from names. Words such as fix/main/new/old/update/final
# and plain numbers stay: "Main Menu" vs "Menu", "Outfit 2" vs "Outfit 3" or ordinal prefixes
# like "01_" / "02_" (common in NRMM groups) name different mods, not versions of one.
_COPY_TOKENS = frozenset({"copy", "副本", "复制", "拷贝", "backup", "bak", "disabled"})
_CJK_COPY_SUFFIX_RE = re.compile(r"(?:副本|复制|拷贝)\s*(?:\(\s*\d+\s*\))?\s*$")
# Name-only groups whose shared core is shorter than this stay "undecided" (low confidence).
_MIN_DECIDABLE_NAME_CORE = 5
_TOKEN_SPLIT_RE = re.compile(r"[^0-9a-z\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]+")


# --------------------------------------------------------------------------- helpers


def load_ignored_markers(rules_root: str | Path | None) -> list[str]:
    """Manager markers from ``rules/managers/known_markers.json`` (fallback: built-in list)."""
    if rules_root is not None:
        p = Path(rules_root) / "managers" / "known_markers.json"
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                markers = [str(m) for m in data.get("ignored_markers", []) if m]
                if markers:
                    return markers
            except (OSError, ValueError):
                pass
    return list(_FALLBACK_MARKERS)


def _is_disabled(part: str) -> bool:
    return part.upper().startswith("DISABLED")


def _skip_rel(rel_parts: tuple[str, ...], markers_low: list[str], ignore_previews: bool) -> bool:
    """True when a file (given as relative path parts) is excluded from fingerprints."""
    if any(_is_disabled(p) for p in rel_parts):
        return True
    rel_low = "/".join(rel_parts).lower()
    if any(m in rel_low for m in markers_low):
        return True
    name_low = rel_parts[-1].lower()
    if name_low in JUNK_FILE_NAMES:
        return True
    if any(p.lower() == ".modfix" for p in rel_parts):
        return True
    return ignore_previews and PurePosixPath(name_low).suffix in PREVIEW_IMAGE_EXTS


def _strip_wrapper(rels: list[str]) -> str:
    """Return the shared single-directory wrapper prefix (``"Mod/"``) or ``""``."""
    prefix = ""
    cur = rels
    while cur and all("/" in r for r in cur):
        first = {r.split("/", 1)[0] for r in cur}
        if len(first) != 1:
            break
        top = next(iter(first))
        prefix += top + "/"
        cur = [r.split("/", 1)[1] for r in cur]
    return prefix


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _digest_lines(lines: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(lines)).encode("utf-8")).hexdigest()


@dataclass(frozen=True, order=True)
class VersionKey:
    """Comparable version: numeric parts (padded), then stability (stable > rc > beta > alpha)."""

    numbers: tuple[int, ...]
    stability: int
    pre_number: int
    text: str = field(compare=False)

    @property
    def is_prerelease(self) -> bool:
        return self.stability < _STABILITY_RANK[""]


def _mk_version(nums: str, stab: str | None, pre_num: str | None) -> VersionKey:
    parts = tuple(int(x) for x in nums.split("."))
    padded = parts + (0,) * (4 - len(parts))
    stab_low = (stab or "").lower()
    rank = _STABILITY_RANK.get(stab_low, _STABILITY_RANK[""])
    text = nums + (f"-{stab_low}{pre_num or ''}" if stab_low else "")
    return VersionKey(padded, rank, int(pre_num) if pre_num else 0, text)


def parse_version(text: str) -> VersionKey | None:
    """Parse the first version token of a folder / archive name (``v1.3``, ``1.4.9``...)."""
    m = _VER_PREFIXED_RE.search(text) or _VER_DOTTED_RE.search(text)
    if not m:
        return None
    return _mk_version(m.group(1), m.group(2), m.group(3))


def _versions_from_content(text: str) -> set[VersionKey]:
    return {_mk_version(m.group(1), m.group(2), m.group(3)) for m in _VER_FIELD_RE.finditer(text)}


def gamebanana_ids_in_name(name: str) -> set[str]:
    return set(_GB_URL_RE.findall(name)) | set(_GB_NAME_RE.findall(name))


def normalise_mod_name(name: str) -> str:
    """Name with DISABLED prefix, version tokens, GB ids, copy markers and punctuation removed.

    Conservative on purpose: only tokens that look like versions (``v1.3``, ``1.4.9``,
    ``ver2``) and copy markers (``(1)``, ``copy``, ``副本``, ``backup``) are dropped. Other
    numbers and words are kept, so ``Outfit 2`` / ``Outfit 3`` or ``01_X`` / ``02_X`` differ.
    """
    s = re.sub(r"^disabled[\s_\-]*", "", name.strip(), flags=re.IGNORECASE)
    stem = PurePosixPath(s).stem if PurePosixPath(s).suffix.lower() in ARCHIVE_EXTS else s
    stem = _GB_URL_RE.sub(" ", stem)
    stem = _GB_NAME_RE.sub(" ", stem)
    stem = _VER_PREFIXED_RE.sub(" ", stem)
    stem = _VER_DOTTED_RE.sub(" ", stem)
    stem = re.sub(r"\(\s*\d+\s*\)", " ", stem)
    stem = _CJK_COPY_SUFFIX_RE.sub(" ", stem)
    tokens = [t for t in _TOKEN_SPLIT_RE.split(stem.lower()) if t]
    kept: list[str] = []
    prev_copy = False
    for t in tokens:
        if t in _COPY_TOKENS:
            prev_copy = True
            continue
        if prev_copy and t.isdigit():  # "Copy 2" (copy counter, not part of the name)
            continue
        prev_copy = False
        kept.append(t)
    return "".join(kept)


# --------------------------------------------------------------------------- units


@dataclass
class _Unit:
    path: Path
    label: str  # "<root_tag>:<relative path>"
    root_tag: str  # "mods" or "extra[i]"
    kind: str  # "dir" | "zip" | "archive_opaque"
    name: str
    files: dict[str, tuple[int, str]] = field(default_factory=dict)  # rel_low -> (size, locator)
    disk_bytes: int = 0
    meta_texts: list[tuple[str, str]] = field(default_factory=list)  # (rel, text)
    ini_rels: list[str] = field(default_factory=list)  # entry INI paths (relative, real case)
    _fingerprint: str | None = None
    _size_sig: str | None = None

    @property
    def size_sig(self) -> str:
        if self._size_sig is None:
            if self.kind == "archive_opaque":
                self._size_sig = f"opaque:{self.disk_bytes}"
            else:
                self._size_sig = _digest_lines([f"{r}\0{s}" for r, (s, _) in self.files.items()])
        return self._size_sig

    def fingerprint(self) -> str:
        if self._fingerprint is None:
            if self.kind == "archive_opaque":
                self._fingerprint = "opaque:" + _sha256_file(self.path)
            elif self.kind == "zip":
                lines = []
                with zipfile.ZipFile(self.path) as zf:
                    for rel, (_size, member) in self.files.items():
                        h = hashlib.sha256()
                        with zf.open(member) as fh:
                            for chunk in iter(lambda fh=fh: fh.read(1 << 20), b""):
                                h.update(chunk)
                        lines.append(f"{rel}\0{h.hexdigest()}")
                self._fingerprint = _digest_lines(lines)
            else:
                self._fingerprint = _digest_lines(
                    [f"{r}\0{_sha256_file(Path(loc))}" for r, (_, loc) in self.files.items()]
                )
        return self._fingerprint

    def public(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "path": str(self.path),
            "location": "mods_root" if self.root_tag == "mods" else self.root_tag,
            "kind": self.kind,
            "file_count": len(self.files),
            "disk_bytes": self.disk_bytes,
        }


def _load_dir_unit(
    path: Path, label: str, root_tag: str, markers_low: list[str], ignore_previews: bool
) -> _Unit:
    unit = _Unit(path=path, label=label, root_tag=root_tag, kind="dir", name=path.name)
    raw: list[tuple[str, int, Path, tuple[str, ...]]] = []
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = sorted(d for d in dirnames if not _is_disabled(d))
        for fn in sorted(filenames):
            full = Path(dirpath) / fn
            try:
                size = full.stat().st_size
            except OSError:
                continue
            unit.disk_bytes += size
            parts = full.relative_to(path).parts
            if _skip_rel(parts, markers_low, ignore_previews):
                continue
            raw.append(("/".join(parts), size, full, parts))
    rels = [r.lower() for r, *_ in raw]
    prefix = _strip_wrapper(rels)
    for rel, size, full, parts in raw:
        unit.files[rel.lower()[len(prefix) :]] = (size, str(full))
        suffix = full.suffix.lower()
        if suffix == ".ini":
            unit.ini_rels.append(rel)
        if suffix in _META_TEXT_EXTS and len(parts) <= _META_MAX_DEPTH and size <= _META_MAX_BYTES:
            try:
                unit.meta_texts.append((rel, decode_text_lenient(full.read_bytes())[0]))
            except OSError:
                pass
    return unit


def _load_archive_unit(
    path: Path,
    label: str,
    root_tag: str,
    markers_low: list[str],
    ignore_previews: bool,
    max_archive_bytes: int,
) -> _Unit:
    disk = path.stat().st_size
    unit = _Unit(
        path=path,
        label=label,
        root_tag=root_tag,
        kind="archive_opaque",
        name=path.name,
        disk_bytes=disk,
    )
    if path.suffix.lower() != ".zip" or disk > max_archive_bytes:
        return unit
    try:
        with zipfile.ZipFile(path) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            if any(i.flag_bits & 0x1 for i in infos):
                return unit  # encrypted: content not readable, compare archive bytes only
            raw: list[tuple[str, zipfile.ZipInfo, tuple[str, ...]]] = []
            for info in infos:
                parts = tuple(p for p in info.filename.replace("\\", "/").split("/") if p)
                if not parts or ".." in parts or _skip_rel(parts, markers_low, ignore_previews):
                    continue
                raw.append(("/".join(parts), info, parts))
            prefix = _strip_wrapper([r.lower() for r, *_ in raw])
            for rel, info, parts in raw:
                unit.files[rel.lower()[len(prefix) :]] = (info.file_size, info.filename)
                suffix = PurePosixPath(rel).suffix.lower()
                if (
                    suffix in _META_TEXT_EXTS
                    and len(parts) <= _META_MAX_DEPTH
                    and info.file_size <= _META_MAX_BYTES
                ):
                    unit.meta_texts.append((rel, decode_text_lenient(zf.read(info))[0]))
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError):
        unit.files.clear()
        unit.meta_texts.clear()
        return unit
    unit.kind = "zip"
    return unit


def _discover_units(
    root: Path,
    root_tag: str,
    markers_low: list[str],
    ignore_previews: bool,
    max_archive_bytes: int,
) -> tuple[list[_Unit], int]:
    """Children of ``root`` (expanding NRMM ``_MANAGED_/<group>/<mod>``); skips DISABLED*."""
    units: list[_Unit] = []
    skipped_disabled = 0

    def visit(dir_: Path, depth_label: str) -> None:
        nonlocal skipped_disabled
        for child in sorted(dir_.iterdir()):
            name = child.name
            if name.startswith("."):
                continue
            if _is_disabled(name):
                skipped_disabled += 1
                continue
            if any(m in name.lower() for m in markers_low):
                continue
            label = f"{root_tag}:{depth_label}{name}"
            if child.is_dir():
                if name.upper() == "_MANAGED_" and not depth_label:
                    for group in sorted(child.iterdir()):
                        if group.is_dir() and not group.name.startswith("."):
                            if _is_disabled(group.name):
                                skipped_disabled += 1
                                continue
                            visit(group, f"{name}/{group.name}/")
                    continue
                unit = _load_dir_unit(child, label, root_tag, markers_low, ignore_previews)
                if unit.files:
                    units.append(unit)
            elif child.is_file() and child.suffix.lower() in ARCHIVE_EXTS:
                units.append(
                    _load_archive_unit(
                        child, label, root_tag, markers_low, ignore_previews, max_archive_bytes
                    )
                )

    visit(root, "")
    return units, skipped_disabled


# --------------------------------------------------------------------------- metadata


def _ini_comment_text(text: str) -> str:
    doc = parse_ini_cst(text)
    return "".join(ln["raw"] for ln in doc.get("lines", []) if ln.get("kind") == "comment")


def _unit_metadata(unit: _Unit) -> dict[str, Any]:
    name_ids = gamebanana_ids_in_name(unit.name)
    text_ids: set[str] = set()
    content_versions: set[VersionKey] = set()
    for rel, text in unit.meta_texts:
        scan = _ini_comment_text(text) if rel.lower().endswith(".ini") else text
        text_ids.update(_GB_URL_RE.findall(scan))
        content_versions |= _versions_from_content(scan)

    gb_id: str | None = None
    gb_source: str | None = None
    if len(name_ids) == 1:
        gb_id, gb_source = next(iter(name_ids)), "folder_name"
    elif not name_ids and len(text_ids) == 1:
        gb_id, gb_source = next(iter(text_ids)), "readme_or_ini_comment"
    ambiguous_ids = sorted(name_ids | text_ids) if gb_id is None and (name_ids or text_ids) else []

    version = parse_version(re.sub(r"^disabled[\s_\-]*", "", unit.name, flags=re.IGNORECASE))
    version_source = "folder_name" if version else None
    if version is None and len(content_versions) == 1:
        version, version_source = next(iter(content_versions)), "readme_or_ini_comment"
    return {
        "gamebanana_id": gb_id,
        "gamebanana_id_source": gb_source,
        "gamebanana_ids_ambiguous": ambiguous_ids,
        "version": version,
        "version_source": version_source,
        "content_versions_ambiguous": len(content_versions) > 1 and version_source is None,
        "normalised_name": normalise_mod_name(unit.name),
    }


# --------------------------------------------------------------------------- detectors


def _keep_rank(unit: _Unit) -> tuple[int, int, int, str]:
    """Lower sorts first = better keep: installed > extra, no copy marker, folder > zip, short."""
    low = unit.name.lower()
    copy_marked = bool(
        re.search(r"\(\s*\d+\s*\)|副本|复制|拷贝|(?<![a-z])(copy|old|backup|bak)(?![a-z])", low)
    )
    kind_rank = {"dir": 0, "zip": 1, "archive_opaque": 2}[unit.kind]
    return (0 if unit.root_tag == "mods" else 1, int(copy_marked), kind_rank, unit.label.lower())


def _candidate_entry(unit: _Unit, reason: str, archive_hint: str) -> dict[str, Any]:
    entry = unit.public()
    entry["reason"] = reason
    entry["suggested_action"] = "move_to_archive_outside_mods"
    entry["suggested_archive_dir"] = archive_hint
    if unit.kind == "dir" and unit.root_tag == "mods":
        # What a DISABLED_ rename plan (patch_plan_ini disable_conflicting_mod) would touch.
        entry["disable_ini_rel_paths"] = sorted(unit.ini_rels)
    return entry


def _exact_groups(
    units: list[_Unit], archive_hint: str
) -> tuple[list[dict[str, Any]], dict[int, int]]:
    """Exact duplicate groups + map id(unit) -> id(keep unit) for collapsing."""
    by_size: dict[str, list[_Unit]] = {}
    for u in units:
        by_size.setdefault(u.size_sig, []).append(u)
    by_fp: dict[str, list[_Unit]] = {}
    for bucket in by_size.values():
        if len(bucket) < 2:
            continue
        for u in bucket:
            by_fp.setdefault(u.fingerprint(), []).append(u)

    groups: list[dict[str, Any]] = []
    rep: dict[int, int] = {}
    for fp, members in by_fp.items():
        if len(members) < 2:
            continue
        ordered = sorted(members, key=_keep_rank)
        keep, rest = ordered[0], ordered[1:]
        for u in members:
            rep[id(u)] = id(keep)
        groups.append(
            {
                "kind": "exact_duplicate",
                "content_fingerprint": fp,
                "decision": "decided",
                "keep": keep.public(),
                "archive_candidates": [
                    _candidate_entry(u, "exact_duplicate_of_keep", archive_hint) for u in rest
                ],
                "reclaimable_bytes": sum(u.disk_bytes for u in rest),
            }
        )
    groups.sort(key=lambda g: (-g["reclaimable_bytes"], g["keep"]["label"]))
    return groups, rep


def _version_groups(
    units: list[_Unit], rep: dict[int, int], archive_hint: str
) -> list[dict[str, Any]]:
    meta = {id(u): _unit_metadata(u) for u in units}
    groups: dict[tuple[str, str], list[_Unit]] = {}
    for u in units:
        m = meta[id(u)]
        if m["gamebanana_id"]:
            groups.setdefault(("gamebanana_id", m["gamebanana_id"]), []).append(u)
        elif len(m["normalised_name"]) >= 3:
            groups.setdefault(("normalised_name", m["normalised_name"]), []).append(u)
    # Fold a name-only group into the single GameBanana group sharing that normalised name.
    for key in [k for k in groups if k[0] == "normalised_name"]:
        targets = {
            gk
            for gk, members in groups.items()
            if gk[0] == "gamebanana_id"
            and any(meta[id(m)]["normalised_name"] == key[1] for m in members)
        }
        if len(targets) == 1:
            groups[next(iter(targets))].extend(groups.pop(key))

    by_id = {id(u): u for u in units}
    out: list[dict[str, Any]] = []
    for (key_kind, key_val), members in groups.items():
        # Collapse exact duplicates to their keep representative (already reported).
        reps: list[_Unit] = []
        seen: set[int] = set()
        for u in members:
            r = by_id.get(rep.get(id(u), id(u)), u)
            if id(r) not in seen:
                seen.add(id(r))
                reps.append(r)
        if len(reps) < 2:
            continue
        # Different-content members can still share size signatures; compare content then.
        distinct: list[_Unit] = []
        fps: set[str] = set()
        size_count: dict[str, int] = {}
        for u in reps:
            size_count[u.size_sig] = size_count.get(u.size_sig, 0) + 1
        for u in sorted(reps, key=_keep_rank):
            fp = u.fingerprint() if size_count[u.size_sig] > 1 else f"size:{u.size_sig}"
            if fp not in fps:
                fps.add(fp)
                distinct.append(u)
        if len(distinct) < 2:
            continue

        def ver(u: _Unit) -> VersionKey | None:
            return meta[id(u)]["version"]

        member_info = []
        for u in distinct:
            entry = u.public()
            v = ver(u)
            entry["version"] = v.text if v else None
            entry["version_source"] = meta[id(u)]["version_source"]
            member_info.append(entry)

        group: dict[str, Any] = {
            "kind": "same_mod_different_version",
            "group_key": {"by": key_kind, "value": key_val},
            "confidence": "high" if key_kind == "gamebanana_id" else "medium",
            "members": member_info,
        }
        missing = [u.label for u in distinct if ver(u) is None]
        if key_kind == "normalised_name" and len(key_val) < _MIN_DECIDABLE_NAME_CORE:
            # Too little shared name to be sure these are versions of one mod.
            group.update(
                confidence="low",
                decision="undecided",
                undecided_reason="name_only_short_core",
            )
        elif missing:
            group.update(
                decision="undecided",
                undecided_reason="version_missing",
                versionless_members=missing,
            )
        else:
            ordered = sorted(distinct, key=ver)  # type: ignore[arg-type,return-value]
            best = ver(ordered[-1])
            tied = [u for u in ordered if ver(u) == best]
            if len(tied) > 1:
                group.update(
                    decision="undecided",
                    undecided_reason="version_tie_different_content",
                    tied_members=[u.label for u in tied],
                )
            else:
                keep = ordered[-1]
                cands = []
                for u in reversed(ordered[:-1]):
                    v = ver(u)
                    assert v is not None and best is not None
                    reason = (
                        "prerelease_of_same_version"
                        if v.numbers == best.numbers
                        else "older_version"
                    )
                    c = _candidate_entry(u, reason, archive_hint)
                    c["version"] = v.text
                    cands.append(c)
                keep_entry = keep.public()
                keep_entry["version"] = best.text if best else None
                group.update(
                    decision="decided",
                    keep=keep_entry,
                    archive_candidates=cands,
                    reclaimable_bytes=sum(c["disk_bytes"] for c in cands),
                )
                if best is not None and best.is_prerelease:
                    group["note"] = "highest version is a pre-release; confirm stability first"
        ambiguous = [u.label for u in distinct if meta[id(u)]["gamebanana_ids_ambiguous"]]
        if ambiguous:
            group["gamebanana_ids_ambiguous_members"] = ambiguous
        out.append(group)
    out.sort(key=lambda g: (g["decision"] != "decided", -g.get("reclaimable_bytes", 0)))
    return out


def _resolve_ref(ini_dir: Path, filename: str) -> bool:
    val = filename.split(";", 1)[0].strip().strip('"').strip("'").replace("\\", "/")
    if not val:
        return False
    return (ini_dir / val).is_file()


def find_nested_duplicate_inis(
    unit_root: str | Path, markers: list[str] | None = None
) -> list[dict[str, Any]]:
    """Same INI bytes appearing more than once inside one mod tree (DISABLED* ignored)."""
    root = Path(unit_root)
    markers_low = [m.lower() for m in (markers if markers is not None else _FALLBACK_MARKERS)]
    by_sha: dict[str, list[Path]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not _is_disabled(d))
        for fn in sorted(filenames):
            if not fn.lower().endswith(".ini"):
                continue
            full = Path(dirpath) / fn
            if _skip_rel(full.relative_to(root).parts, markers_low, False):
                continue
            by_sha.setdefault(_sha256_file(full), []).append(full)

    findings: list[dict[str, Any]] = []
    for sha, paths in by_sha.items():
        if len(paths) < 2:
            continue
        text = decode_text_lenient(paths[0].read_bytes())[0]
        symbols = parse_ini_cst(text).get("symbols", {})
        unique_hashes = sorted({h["hash"] for h in symbols.get("hashes", [])})
        refs = [r["filename"] for r in symbols.get("filename_refs", [])]
        dirs = [p.parent for p in paths]
        nested = any(a != b and a in b.parents for a in dirs for b in dirs)
        copies = []
        for p in paths:
            resolved = sum(1 for r in refs if _resolve_ref(p.parent, r))
            copies.append(
                {
                    "rel_path": p.relative_to(root).as_posix(),
                    "depth": len(p.relative_to(root).parts),
                    "resolved_filename_refs": resolved,
                }
            )
        ordered = sorted(copies, key=lambda c: (-c["resolved_filename_refs"], -c["depth"]))
        keep = ordered[0]
        strict = (
            len(ordered) > 1
            and keep["resolved_filename_refs"] > ordered[1]["resolved_filename_refs"]
        )
        findings.append(
            {
                "kind": "nested_duplicate_ini",
                "ini_sha256": sha,
                "relation": "nested_parent_child" if nested else "same_tree",
                "copy_count": len(paths),
                "unique_hash_count": len(unique_hashes),
                "estimated_duplicate_hash_conflicts": len(unique_hashes) * (len(paths) - 1),
                "filename_ref_count": len(refs),
                "copies": copies,
                "suggested_keep": keep["rel_path"],
                "keep_confidence": "high" if strict else "low",
                "keep_basis": "most filename= references resolve next to this copy"
                if strict
                else "tie on resolvable references; deepest copy picked, confirm manually",
                "suggested_disable": [
                    {"op": "disable_conflicting_mod", "disable_rel_path": c["rel_path"]}
                    for c in ordered[1:]
                ],
            }
        )
    findings.sort(key=lambda f: -f["estimated_duplicate_hash_conflicts"])
    return findings


# --------------------------------------------------------------------------- public API


def find_duplicate_copies(
    mods_root: str | Path,
    extra_roots: list[str | Path] | None = None,
    *,
    rules_root: str | Path | None = None,
    ignored_markers: list[str] | None = None,
    ignore_preview_images: bool = True,
    max_archive_bytes: int = _DEFAULT_MAX_ARCHIVE_BYTES,
) -> dict[str, Any]:
    """Read-only duplicate-copy report for ``mods_root`` (+ optional tool / download folders)."""
    mods_p = Path(mods_root).resolve()
    if not mods_p.is_dir():
        raise FileNotFoundError(f"mods_root does not exist: {mods_root}")
    markers = ignored_markers if ignored_markers is not None else load_ignored_markers(rules_root)
    markers_low = [m.lower() for m in markers]
    archive_hint = str(mods_p.parent / f"{mods_p.name}_archive" / "duplicates")

    units, skipped = _discover_units(
        mods_p, "mods", markers_low, ignore_preview_images, max_archive_bytes
    )
    for i, extra in enumerate(extra_roots or []):
        ep = Path(extra).resolve()
        if not ep.is_dir():
            continue
        extra_units, extra_skipped = _discover_units(
            ep, f"extra[{i}]", markers_low, ignore_preview_images, max_archive_bytes
        )
        units.extend(extra_units)
        skipped += extra_skipped

    exact, rep = _exact_groups(units, archive_hint)
    versions = _version_groups(units, rep, archive_hint)

    nested: list[dict[str, Any]] = []
    for u in units:
        if u.kind != "dir" or u.root_tag != "mods":
            continue
        for f in find_nested_duplicate_inis(u.path, markers):
            f["mod_label"] = u.label
            f["mod_root"] = str(u.path)
            nested.append(f)
    nested.sort(key=lambda f: -f["estimated_duplicate_hash_conflicts"])

    decided_versions = [g for g in versions if g["decision"] == "decided"]
    return {
        "mods_root": str(mods_p),
        "extra_roots": [str(Path(e).resolve()) for e in (extra_roots or [])],
        "read_only": True,
        "unit_count": len(units),
        "skipped_disabled_count": skipped,
        "fingerprint_policy": {
            "ignored_preview_image_exts": sorted(PREVIEW_IMAGE_EXTS)
            if ignore_preview_images
            else [],
            "ignored_junk_files": sorted(JUNK_FILE_NAMES),
            "ignores_disabled_and_manager_markers": True,
            "strips_single_wrapper_dir": True,
            "case_insensitive_paths": True,
        },
        "exact_duplicate_group_count": len(exact),
        "version_group_count": len(versions),
        "version_group_undecided_count": len(versions) - len(decided_versions),
        "nested_duplicate_ini_count": len(nested),
        "estimated_duplicate_hash_conflicts": sum(
            f["estimated_duplicate_hash_conflicts"] for f in nested
        ),
        "reclaimable_bytes": sum(g["reclaimable_bytes"] for g in exact)
        + sum(g["reclaimable_bytes"] for g in decided_versions),
        "suggested_archive_dir": archive_hint,
        "exact_duplicates": exact,
        "version_groups": versions,
        "nested_duplicate_inis": nested,
        "write_route": (
            "Suggestions only. Never delete. Move archive_candidates to suggested_archive_dir "
            "(outside Mods) by hand, or disable them through the existing tx path: per path in "
            "disable_ini_rel_paths / suggested_disable call patch_plan_ini(operations="
            "['disable_conflicting_mod'], disable_rel_path=<path>) on a cst_handle of that mod, "
            "then tx_apply_patch (rename to DISABLED_*, rollback-able)."
        ),
    }


def _compact_unit(entry: dict[str, Any]) -> dict[str, Any]:
    out = {"label": entry["label"]}
    if entry.get("version"):
        out["version"] = entry["version"]
    return out


def summarize_duplicate_copies(report: dict[str, Any], top: int = 5) -> dict[str, Any]:
    """Compact block for ``mod_batch_audit`` (counts + top groups, bounded size)."""
    top_groups: list[dict[str, Any]] = []
    for g in report["exact_duplicates"][:top]:
        top_groups.append(
            {
                "kind": g["kind"],
                "keep": g["keep"]["label"],
                "archive_candidates": [c["label"] for c in g["archive_candidates"][:top]],
                "reclaimable_bytes": g["reclaimable_bytes"],
            }
        )
    for g in report["version_groups"][:top]:
        item: dict[str, Any] = {
            "kind": g["kind"],
            "group_by": g["group_key"]["by"],
            "group_value": g["group_key"]["value"],
            "decision": g["decision"],
        }
        if g["decision"] == "decided":
            item["keep"] = _compact_unit(g["keep"])
            item["archive_candidates"] = [_compact_unit(c) for c in g["archive_candidates"][:top]]
        else:
            item["undecided_reason"] = g["undecided_reason"]
            item["members"] = [_compact_unit(m) for m in g["members"][:top]]
        top_groups.append(item)
    nested_top = [
        {
            "mod": f["mod_label"],
            "copies": f["copy_count"],
            "estimated_duplicate_hash_conflicts": f["estimated_duplicate_hash_conflicts"],
            "suggested_keep": f["suggested_keep"],
        }
        for f in report["nested_duplicate_inis"][:top]
    ]
    return {
        "read_only": True,
        "exact_duplicate_group_count": report["exact_duplicate_group_count"],
        "version_group_count": report["version_group_count"],
        "version_group_undecided_count": report["version_group_undecided_count"],
        "nested_duplicate_ini_count": report["nested_duplicate_ini_count"],
        "estimated_duplicate_hash_conflicts": report["estimated_duplicate_hash_conflicts"],
        "reclaimable_bytes": report["reclaimable_bytes"],
        "suggested_archive_dir": report["suggested_archive_dir"],
        "top_groups": top_groups,
        "top_nested_duplicate_inis": nested_top,
        "write_route": report["write_route"],
    }

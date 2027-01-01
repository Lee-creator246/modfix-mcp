"""Authoritative ShaderOverride ``filter_index`` registry, linker-style canonical remap and known hotfixes.

Background: two mods (or a plugin such as OutlineZero) that declare a ``[ShaderOverride*]`` for the
same shader hash with different ``filter_index`` values overwrite each other globally; whichever loads
last wins and every ``vs == N`` / ``ps != N`` check written against the other value silently stops
matching (invisible body parts). ``allow_duplicate_hash = overrule`` only suppresses 3DMigoto's
duplicate-hash warning popup: it does NOT stop the values from overwriting each other.

The real fix is a linker-style remap against an authoritative registry
(``rules/shader_registry/<game>.json``): rewrite the ``filter_index`` declaration AND every
``ps/vs/cs/gs/hs/ds ==|!= <fi>`` reference across all INIs of the mod.

Rules followed here:
* ``filter_index`` values stay exact strings (``1718.62``, ``2300.2``); they are only *compared*
  numerically, via :class:`decimal.Decimal`, never float-rounded.
* All edits are CST line-scoped (``cst_engine.rebuild_kv_line`` / raw line slices); nothing here
  writes to disk. Planners return text / ``PatchOperation``-shaped dicts for ``tx_apply_patch``.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .cst_engine import rebuild_kv_line, render_cst_raw_lines
from .native_bridge import parse_ini_cst
from .text_codec import decode_text_bytes

REGISTRY_DIRNAME = "shader_registry"
HOTFIX_OP = "apply_known_hotfix"
OVERRULE_NOTE = (
    "allow_duplicate_hash = overrule only suppresses the duplicate-hash warning; it does not stop "
    "filter_index values from overwriting each other, so it does not resolve this collision."
)

# Keys whose values are never shader-stage expressions.
_NON_EXPR_KEYS = frozenset({"hash", "filename", "filter_index", "allow_duplicate_hash", "namespace"})

_STAGE_REF_RE = re.compile(
    r"(?<![\w$.])(?P<stage>vs|ps|cs|gs|hs|ds)(?P<op>\s*(?:==|!=)\s*)"
    r"(?P<num>-?(?:\d+(?:\.\d*)?|\.\d+))(?![\w.])",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------------------------
# filter_index value helpers
# --------------------------------------------------------------------------------------------


def fi_key(value: Any) -> Decimal | None:
    """Numeric identity of a filter_index string (``"2300.20"`` == ``"2300.2"``), or None."""
    if value is None:
        return None
    s = str(value).split(";", 1)[0].strip()
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    return d.normalize()


def fi_equal(a: Any, b: Any) -> bool:
    ka, kb = fi_key(a), fi_key(b)
    if ka is None or kb is None:
        return str(a).strip() == str(b).strip()
    return ka == kb


# --------------------------------------------------------------------------------------------
# Registry model + loader
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Hijacker:
    filter_index: str
    label: str
    description: str = ""
    known_hijacked_hashes: tuple[str, ...] = ()
    required_main_ini_guard: str = ""


@dataclass(frozen=True)
class KnownHotfix:
    id: str
    description: str
    section: str
    keys: tuple[tuple[str, str], ...]
    required_if_referenced_fi: tuple[str, ...] = ()
    source: str = ""

    @property
    def shader_hash(self) -> str | None:
        for k, v in self.keys:
            if k.lower() == "hash":
                return v.lower()
        return None


@dataclass
class ShaderRegistry:
    game_id: str
    source: str
    canonical: dict[str, str] = field(default_factory=dict)  # hash(lower) -> exact fi string
    hijackers: list[Hijacker] = field(default_factory=list)
    hotfixes: dict[str, KnownHotfix] = field(default_factory=dict)

    def canonical_fi(self, shader_hash: str) -> str | None:
        return self.canonical.get(str(shader_hash).strip().lower())

    def hijacker_for(self, fi: Any) -> Hijacker | None:
        k = fi_key(fi)
        if k is None:
            return None
        for h in self.hijackers:
            if fi_key(h.filter_index) == k:
                return h
        return None

    def hashes_for_fi(self, fi: Any) -> list[str]:
        k = fi_key(fi)
        return sorted(h for h, v in self.canonical.items() if fi_key(v) == k)


class ShaderRegistryError(ValueError):
    pass


def registry_from_dict(data: dict[str, Any]) -> ShaderRegistry:
    """Build and validate a registry from its JSON form (canonical: fi -> [hashes])."""
    game_id = str(data.get("game_id") or "").lower()
    source = str(data.get("source") or "")
    canonical: dict[str, str] = {}
    for fi, hashes in (data.get("canonical") or {}).items():
        fi_s = str(fi).strip()
        if fi_key(fi_s) is None:
            raise ShaderRegistryError(f"non-numeric filter_index in registry: {fi!r}")
        for h in hashes:
            hl = str(h).strip().lower()
            if hl in canonical and not fi_equal(canonical[hl], fi_s):
                raise ShaderRegistryError(
                    f"hash {hl} mapped to two filter_index values: {canonical[hl]} and {fi_s}"
                )
            canonical[hl] = fi_s
    hijackers = [
        Hijacker(
            filter_index=str(hj["filter_index"]).strip(),
            label=str(hj.get("label") or "unknown"),
            description=str(hj.get("description") or ""),
            known_hijacked_hashes=tuple(str(x).lower() for x in hj.get("known_hijacked_hashes", [])),
            required_main_ini_guard=str(hj.get("required_main_ini_guard") or ""),
        )
        for hj in data.get("hijackers", [])
    ]
    for hj in hijackers:
        if any(fi_equal(hj.filter_index, v) for v in canonical.values()):
            raise ShaderRegistryError(f"hijacker value {hj.filter_index} is also a canonical value")
    hotfixes: dict[str, KnownHotfix] = {}
    for hf in data.get("known_hotfixes", []):
        when = hf.get("when") or {}
        req = when.get("required_if_referenced_fi") or []
        if isinstance(req, str):
            req = [req]
        keys = tuple((str(kv["key"]), str(kv["value"])) for kv in hf.get("keys", []))
        hotfix = KnownHotfix(
            id=str(hf["id"]),
            description=str(hf.get("description") or ""),
            section=str(hf["section"]),
            keys=keys,
            required_if_referenced_fi=tuple(str(x) for x in req),
            source=str(hf.get("source") or source),
        )
        if not hotfix.section.lower().startswith("shaderoverride") or hotfix.shader_hash is None:
            raise ShaderRegistryError(f"hotfix {hotfix.id} must define a ShaderOverride with a hash")
        hotfixes[hotfix.id] = hotfix
    return ShaderRegistry(
        game_id=game_id, source=source, canonical=canonical, hijackers=hijackers, hotfixes=hotfixes
    )


def load_shader_registry(rules_root: Path | str, game_id: str) -> ShaderRegistry | None:
    """Load ``rules/shader_registry/<game>.json``; None when the game has no registry."""
    p = Path(rules_root) / REGISTRY_DIRNAME / f"{str(game_id).lower()}.json"
    if not p.is_file():
        return None
    return registry_from_dict(json.loads(p.read_text(encoding="utf-8")))


def load_ignored_markers(rules_root: Path | str) -> list[str]:
    p = Path(rules_root) / "managers" / "known_markers.json"
    if not p.is_file():
        return []
    return list(json.loads(p.read_text(encoding="utf-8")).get("ignored_markers", []))


# --------------------------------------------------------------------------------------------
# CST extraction
# --------------------------------------------------------------------------------------------


def _value_code(value: str) -> str:
    return value.split(";", 1)[0].strip()


def collect_shader_overrides(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Every ``[ShaderOverride*]`` with its hashes, filter_index (exact string) and line indexes."""
    lines = doc["lines"]
    out: list[dict[str, Any]] = []
    for sec in doc["sections"]:
        if sec.get("is_raw_shader_regex") or sec.get("kind") != "shader_override":
            continue
        item: dict[str, Any] = {
            "section": sec["name"],
            "start_line": sec["start_line"],
            "hashes": [],
            "filter_index": None,
            "filter_index_idx": None,
            "allow_duplicate_hash": None,
            "allow_duplicate_hash_idx": None,
        }
        for i in range(sec["start_line"], sec["end_line"]):
            ln = lines[i]
            if ln["kind"] != "key_value":
                continue
            k = ln["key"].lower()
            v = _value_code(ln["value"])
            if k == "allow_duplicate_hash":
                # Track the line even when its value is empty so ensure_overrule rewrites it in
                # place instead of adding a second key.
                item["allow_duplicate_hash_idx"] = i
            if not v:
                continue
            if k == "hash":
                item["hashes"].append(v.lower())
            elif k == "filter_index":
                item["filter_index"] = v
                item["filter_index_idx"] = i
            elif k == "allow_duplicate_hash":
                item["allow_duplicate_hash"] = v.lower()
        out.append(item)
    return out


def _split_code_tail(raw: str, eol: str) -> tuple[str, str, str]:
    body = raw[: len(raw) - len(eol)] if eol and raw.endswith(eol) else raw
    semi = body.find(";")
    if semi < 0:
        return body, "", eol
    return body[:semi], body[semi:], eol


def _expr_line_indexes(doc: dict[str, Any]) -> list[int]:
    out: list[int] = []
    for idx, ln in enumerate(doc["lines"]):
        is_expr_kv = ln["kind"] == "key_value" and ln.get("key", "").lower() not in _NON_EXPR_KEYS
        if ln["kind"] == "control_flow" or is_expr_kv:
            out.append(idx)
    return out


def iter_stage_refs(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """All ``vs|ps|.. ==|!= <number>`` references in control flow / expression values."""
    refs: list[dict[str, Any]] = []
    for idx in _expr_line_indexes(doc):
        ln = doc["lines"][idx]
        code, _tail, _eol = _split_code_tail(ln["raw"], ln.get("eol", ""))
        if ln["kind"] == "key_value":
            # Only the RHS can hold an expression.
            eq = code.find("=")
            code = code[eq + 1 :] if eq >= 0 else ""
        for m in _STAGE_REF_RE.finditer(code):
            refs.append(
                {
                    "line": ln["line_no"],
                    "section": ln.get("section"),
                    "stage": m.group("stage").lower(),
                    "op": m.group("op").strip(),
                    "value": m.group("num"),
                }
            )
    return refs


def _rewrite_refs_in_code(code: str, transitions: dict[Decimal, str]) -> tuple[str, int]:
    """Single-pass substitution (so swaps A->B, B->A are safe), numeric match via Decimal."""
    count = 0

    def _sub(m: re.Match[str]) -> str:
        nonlocal count
        k = fi_key(m.group("num"))
        if k is None or k not in transitions:
            return m.group(0)
        count += 1
        return f"{m.group('stage')}{m.group('op')}{transitions[k]}"

    return _STAGE_REF_RE.sub(_sub, code), count


def _replace_value_token(value: str, new_token: str) -> str:
    code = _value_code(value)
    if not code:
        rest = value.strip()
        return f"{new_token} {rest}" if rest else new_token
    pos = value.find(code)
    return value[:pos] + new_token + value[pos + len(code) :]


# --------------------------------------------------------------------------------------------
# Diagnostics
# --------------------------------------------------------------------------------------------


def registry_diagnostics(
    doc: dict[str, Any],
    registry: ShaderRegistry | None,
    file_rel: str | None = None,
    *,
    include_dependency_info: bool = False,
) -> list[dict[str, Any]]:
    """Lint a CST doc against the registry. Same diag shape as ``ini_lint_static``.

    * ``SHADER_FI_NONCANONICAL`` (error): registry hash declared with another filter_index.
    * ``OUTLINEZERO_SHARED_SHADER_HIJACK`` (warning): a hijacker value (e.g. 100000) assigned to a
      registry hash.
    * ``SHADER_FI_EXTERNAL_DEPENDENCY`` (info, opt-in): the file checks a canonical value it does not
      declare itself, i.e. it depends on the global registry (breaks if anyone hijacks it).
    """
    if registry is None:
        return []
    diags: list[dict[str, Any]] = []

    def add(sev: str, rule: str, line: int | None, msg: str, **extra: Any) -> None:
        d = {"severity": sev, "rule_id": rule, "file": file_rel, "line": line, "message": msg}
        d.update(extra)
        diags.append(d)

    declared: set[Decimal] = set()
    for ov in collect_shader_overrides(doc):
        fi = ov["filter_index"]
        if fi is None:
            continue
        k = fi_key(fi)
        if k is not None:
            declared.add(k)
        line = (ov["filter_index_idx"] + 1) if ov["filter_index_idx"] is not None else ov["start_line"]
        overrule = ov["allow_duplicate_hash"] == "overrule"
        for h in ov["hashes"]:
            canon = registry.canonical_fi(h)
            if canon is None:
                continue
            hj = registry.hijacker_for(fi)
            if hj is not None:
                known = " (confirmed in repair history)" if h in hj.known_hijacked_hashes else ""
                guard = hj.required_main_ini_guard or f"$current_ps != {hj.filter_index} && $current_vs != {hj.filter_index}"
                add(
                    "warning",
                    "OUTLINEZERO_SHARED_SHADER_HIJACK",
                    line,
                    f"[{ov['section']}] assigns {hj.label} filter_index {fi} to shared registry shader "
                    f"{h}{known} (canonical {canon}); every mod checking vs/ps == {canon} stops matching "
                    f"(invisible parts). EFMI main.ini needs `{guard}` and this hijack should be "
                    f"stripped. {OVERRULE_NOTE}",
                    shader_hash=h,
                    declared_filter_index=fi,
                    canonical_filter_index=canon,
                    hijacker=hj.label,
                    overrule_present=overrule,
                )
            elif not fi_equal(fi, canon):
                add(
                    "error",
                    "SHADER_FI_NONCANONICAL",
                    line,
                    f"[{ov['section']}] shader {h} uses filter_index {fi} but the {registry.game_id} "
                    f"registry ({registry.source}) assigns {canon}; this globally overwrites {canon} for "
                    f"every mod. Remap with patch_plan_ini operation link_shader_filter_index (no "
                    f"filter_index_map = registry canonical). "
                    + (OVERRULE_NOTE if overrule else ""),
                    shader_hash=h,
                    declared_filter_index=fi,
                    canonical_filter_index=canon,
                    overrule_present=overrule,
                )

    if include_dependency_info:
        canon_keys = {fi_key(v): v for v in registry.canonical.values()}
        seen: set[Decimal] = set()
        for ref in iter_stage_refs(doc):
            k = fi_key(ref["value"])
            if k is None or k in declared or k in seen or k not in canon_keys:
                continue
            seen.add(k)
            add(
                "info",
                "SHADER_FI_EXTERNAL_DEPENDENCY",
                ref["line"],
                f"`{ref['stage']} {ref['op']} {ref['value']}` relies on filter_index "
                f"{canon_keys[k]} declared elsewhere (registry shaders: "
                f"{', '.join(registry.hashes_for_fi(k))}); if another mod or plugin reassigns those "
                f"shaders this branch stops matching.",
                filter_index=canon_keys[k],
            )
    return diags


def annotate_conflicts_with_registry(
    shader_fi_conflicts: dict[str, Any], registry: ShaderRegistry | None
) -> dict[str, Any]:
    """Enrich ``ini_audit_conflicts.shader_filter_index_conflicts`` in place with registry truth."""
    for sh, info in shader_fi_conflicts.items():
        canon = registry.canonical_fi(sh) if registry else None
        entries = info.get("entries", [])
        info["registry_canonical_filter_index"] = canon
        info["overrule_present"] = any(e.get("allow_duplicate_hash") == "overrule" for e in entries)
        info["overrule_resolves_conflict"] = False
        if canon is not None:
            info["noncanonical_files"] = sorted(
                {e["file"] for e in entries if not fi_equal(e.get("filter_index"), canon)}
            )
            hj = [e["file"] for e in entries if registry and registry.hijacker_for(e.get("filter_index"))]
            if hj:
                info["hijacker_files"] = sorted(set(hj))
        info["note"] = OVERRULE_NOTE
    return shader_fi_conflicts


def recommended_canonical_fi(
    shader_hash: str, distinct: list[str], registry: ShaderRegistry | None
) -> tuple[str | None, str]:
    """(fi, basis): registry value when known, else None ("needs_human_choice")."""
    canon = registry.canonical_fi(shader_hash) if registry else None
    if canon is not None:
        return canon, "registry"
    return None, "needs_human_choice"


# --------------------------------------------------------------------------------------------
# Canonical remap planner (link_shader_filter_index without a caller map)
# --------------------------------------------------------------------------------------------


def plan_canonical_remap(
    texts: dict[str, str],
    registry: ShaderRegistry,
    *,
    ensure_overrule: bool = False,
) -> dict[str, Any]:
    """Compute the old->new filter_index map for one mod (all its INIs) and the rewritten texts.

    ``texts`` maps rel_path -> decoded INI text. Returns::

        {"filter_index_map": {hash: canonical}, "fi_transitions": {old: new},
         "files": {rel: {"new_text", "changed", "decl_updates", "ref_updates"}},
         "ambiguous": [...], "hijacks": [...], "requires_human_confirm": bool}

    A transition old->new is applied only when unambiguous: every ShaderOverride of the mod that
    declares ``old`` is a registry hash whose canonical value is the same ``new``. Otherwise the
    references to ``old`` cannot be retargeted safely and nothing for that value is rewritten.
    Hijacker declarations (e.g. 100000) are reported, never remapped.
    """
    docs = {rel: parse_ini_cst(t) for rel, t in texts.items()}
    by_old: dict[Decimal, dict[str, Any]] = {}
    hijacks: list[dict[str, Any]] = []
    fi_map: dict[str, str] = {}
    declared_by_value: dict[Decimal, list[dict[str, Any]]] = {}

    for rel, doc in docs.items():
        for ov in collect_shader_overrides(doc):
            fi = ov["filter_index"]
            k = fi_key(fi)
            if k is None:
                continue
            rec = {"file": rel, "section": ov["section"], "hashes": ov["hashes"], "filter_index": fi}
            declared_by_value.setdefault(k, []).append(rec)
            targets: set[Decimal] = set()
            non_registry = False
            for h in ov["hashes"]:
                canon = registry.canonical_fi(h)
                if canon is None:
                    non_registry = True
                    continue
                fi_map[h] = canon
                ck = fi_key(canon)
                if ck is not None:
                    targets.add(ck)
            hj = registry.hijacker_for(fi)
            if hj is not None and not non_registry:
                hijacks.append({**rec, "hijacker": hj.label})
                continue
            slot = by_old.setdefault(k, {"old": fi, "targets": {}, "keepers": [], "movers": []})
            if non_registry or not targets:
                slot["keepers"].append(rec)
            elif len(targets) > 1:
                slot["keepers"].append({**rec, "reason": "section hashes disagree on canonical"})
            else:
                tgt_key = next(iter(targets))
                canon_str = next(registry.canonical_fi(h) for h in ov["hashes"] if registry.canonical_fi(h))
                if tgt_key == k:
                    slot["keepers"].append({**rec, "canonical": True})
                else:
                    slot["targets"][tgt_key] = canon_str
                    slot["movers"].append(rec)

    transitions: dict[Decimal, str] = {}
    ambiguous: list[dict[str, Any]] = []
    for k, slot in by_old.items():
        if not slot["targets"]:
            continue
        reasons: list[str] = []
        if len(slot["targets"]) > 1:
            reasons.append(f"maps to several canonical values {sorted(slot['targets'].values())}")
        if slot["keepers"]:
            reasons.append("value is also declared by override(s) that keep it")
        if reasons:
            ambiguous.append(
                {"old_filter_index": slot["old"], "reasons": reasons, "movers": slot["movers"], "keepers": slot["keepers"]}
            )
            continue
        transitions[k] = next(iter(slot["targets"].values()))

    # New value already used by a non-registry override of this mod -> refs would merge.
    target_merges: list[dict[str, Any]] = []
    for k_old, new in list(transitions.items()):
        k_new = fi_key(new)
        assert k_new is not None
        others = [
            r for r in declared_by_value.get(k_new, [])
            if any(registry.canonical_fi(h) is None for h in r["hashes"])
        ]
        if others:
            target_merges.append({"old_filter_index": by_old[k_old]["old"], "new_filter_index": new, "conflicting": others})
            del transitions[k_old]
            ambiguous.append(
                {"old_filter_index": by_old[k_old]["old"],
                 "reasons": [f"canonical {new} is already used by a non-registry override in this mod"],
                 "movers": by_old[k_old]["movers"], "keepers": others}
            )

    files: dict[str, Any] = {}
    for rel, doc in docs.items():
        lines = doc["lines"]
        raw_out = [ln["raw"] for ln in lines]
        decl = 0
        refs = 0
        for ov in collect_shader_overrides(doc):
            idx = ov["filter_index_idx"]
            k = fi_key(ov["filter_index"])
            if idx is None or k not in transitions:
                continue
            if not ov["hashes"] or any(registry.canonical_fi(h) is None for h in ov["hashes"]):
                continue
            raw_out[idx] = rebuild_kv_line(lines[idx], new_value=_replace_value_token(lines[idx]["value"], transitions[k]))
            decl += 1
            if ensure_overrule and ov["allow_duplicate_hash"] != "overrule":
                adh_idx = ov["allow_duplicate_hash_idx"]
                if adh_idx is not None:
                    # Existing key with another value (true/false/empty): rewrite it in place,
                    # keeping indent, separator, inline comment and EOL.
                    adh = lines[adh_idx]
                    raw_out[adh_idx] = rebuild_kv_line(
                        adh, new_value=_replace_value_token(adh["value"], "overrule")
                    )
                else:
                    ln = lines[idx]
                    eol = ln.get("eol") or "\n"
                    if not raw_out[idx].endswith(("\n", "\r\n")):
                        raw_out[idx] += eol
                    raw_out[idx] += f"{ln.get('indent', '')}allow_duplicate_hash{ln.get('sep') or ' = '}overrule{eol}"
        if transitions:
            for idx in _expr_line_indexes(doc):
                ln = lines[idx]
                if ln["kind"] == "key_value":
                    new_val, cnt = _rewrite_value_expr(ln["value"], transitions)
                    if cnt:
                        raw_out[idx] = rebuild_kv_line(ln, new_value=new_val)
                        refs += cnt
                else:
                    code, tail, eol = _split_code_tail(raw_out[idx], ln.get("eol", ""))
                    new_code, cnt = _rewrite_refs_in_code(code, transitions)
                    if cnt:
                        raw_out[idx] = f"{new_code}{tail}{eol}"
                        refs += cnt
        new_text = render_cst_raw_lines(doc, raw_out)
        files[rel] = {
            "new_text": new_text,
            "changed": new_text != texts[rel],
            "decl_updates": decl,
            "ref_updates": refs,
        }

    return {
        "registry_source": registry.source,
        "filter_index_map": fi_map,
        "fi_transitions": {by_old[k]["old"]: v for k, v in transitions.items()},
        "files": files,
        "ambiguous": ambiguous,
        "target_merges": target_merges,
        "hijacks": hijacks,
        "requires_human_confirm": bool(ambiguous or hijacks),
        "note": OVERRULE_NOTE,
    }


def _rewrite_value_expr(value: str, transitions: dict[Decimal, str]) -> tuple[str, int]:
    semi = value.find(";")
    code = value if semi < 0 else value[:semi]
    tail = "" if semi < 0 else value[semi:]
    new_code, cnt = _rewrite_refs_in_code(code, transitions)
    return new_code + tail, cnt


# --------------------------------------------------------------------------------------------
# Mod-level helpers for the patch_plan_ini hook
# --------------------------------------------------------------------------------------------


def _iter_mod_inis(mod_root: Path, markers: list[str]) -> list[Path]:
    out: list[Path] = []
    for p in sorted(mod_root.rglob("*.ini")):
        rel = p.relative_to(mod_root)
        if any(part.upper().startswith("DISABLED") for part in rel.parts):
            continue
        if any(m.lower() in rel.as_posix().lower() for m in markers):
            continue
        out.append(p)
    return out


def _read_siblings_checked(
    mod_root: Path, entry_rel: str, markers: list[str]
) -> tuple[dict[str, tuple[str, str, str]], list[dict[str, str]]]:
    """(rel -> (text, encoding, sha256 of raw bytes), unreadable [{file, reason}]).

    A sibling is unreadable when it cannot be read, no supported encoding round-trips it, it
    decodes only into text with NUL characters (BOM-less UTF-16 "decodes" as UTF-8 that way, so
    its ``vs == N`` references would be invisible) or the CST parser rejects it. Such files are
    never written, and the caller must not treat them as "no references".
    """
    entry_norm = Path(entry_rel).as_posix().lower()
    out: dict[str, tuple[str, str, str]] = {}
    bad: list[dict[str, str]] = []
    for p in _iter_mod_inis(mod_root, markers):
        rel = p.relative_to(mod_root).as_posix()
        if rel.lower() == entry_norm:
            continue
        try:
            raw = p.read_bytes()
        except OSError as exc:
            bad.append({"file": rel, "reason": f"read_error: {type(exc).__name__}"})
            continue
        try:
            text, enc = decode_text_bytes(raw)
        except (ValueError, UnicodeError):
            bad.append({"file": rel, "reason": "unsupported_text_encoding"})
            continue
        if "\x00" in text:
            bad.append({"file": rel, "reason": "nul_bytes_bomless_utf16_or_binary"})
            continue
        try:
            parse_ini_cst(text)
        except Exception as exc:  # noqa: BLE001 - any parser failure means "cannot inspect"
            bad.append({"file": rel, "reason": f"cst_parse_error: {type(exc).__name__}"})
            continue
        out[rel] = (text, enc, hashlib.sha256(raw).hexdigest())
    return out, bad


def _read_siblings(
    mod_root: Path, entry_rel: str, markers: list[str]
) -> dict[str, tuple[str, str, str]]:
    """Readable siblings only (see :func:`_read_siblings_checked`)."""
    return _read_siblings_checked(mod_root, entry_rel, markers)[0]


def _sibling_op(rel: str, old: str, new: str, enc: str, desc: str) -> dict[str, Any]:
    return {
        "op": "replace_cst_utf8",
        "rel_path": rel,
        "description": desc,
        "idempotent": True,
        "new_content_utf8": new,
        "text_encoding": enc,
        "unified_diff": "".join(
            difflib.unified_diff(
                old.splitlines(keepends=True), new.splitlines(keepends=True),
                fromfile=f"a/{rel}", tofile=f"b/{rel}",
            )
        ),
    }


def plan_canonical_remap_for_mod(
    mod_root: Path | str,
    entry_rel: str,
    entry_text: str,
    registry: ShaderRegistry,
    *,
    markers: list[str] | None = None,
    ensure_overrule: bool = False,
) -> dict[str, Any]:
    """Hook entry for ``link_shader_filter_index`` with no caller map.

    Returns ``entry_new_text`` / ``entry_desc`` for the plan's own INI plus ``sibling_operations``
    (``PatchOperation`` kwargs; pop ``unified_diff`` before constructing) and
    ``sibling_preconditions`` (rel -> sha256) for the other INIs of the same mod, ``notes``
    (human-readable, for the plan's ``unknowns``), ``unreadable_siblings`` and ``refused``.

    If any sibling INI cannot be read or parsed, it may reference (or even declare) the values
    being remapped, so a remap would leave its ``vs == old`` checks dangling and break the mod.
    The remap is then refused as a whole: no edits, ``requires_human_confirm`` and a note naming
    the files.
    """
    root = Path(mod_root)
    sibs, unreadable = _read_siblings_checked(root, entry_rel, markers or [])
    texts = {entry_rel: entry_text, **{r: t for r, (t, _e, _s) in sibs.items()}}
    rep = plan_canonical_remap(texts, registry, ensure_overrule=ensure_overrule)
    notes: list[str] = []
    bad_list = ", ".join(f"{u['file']} ({u['reason']})" for u in unreadable)
    would_edit = bool(rep["fi_transitions"]) or any(f["changed"] for f in rep["files"].values())
    if unreadable and would_edit:
        notes.append(
            "link_shader_filter_index registry remap refused: sibling INI(s) of this mod could not "
            f"be read/parsed: {bad_list}. They may reference filter_index "
            f"{sorted(rep['fi_transitions'])} and would keep the old value after a partial remap "
            "(breaking the mod). Re-save them as UTF-8 (or UTF-16 with BOM), or disable them, "
            "then plan again."
        )
        report = {k: v for k, v in rep.items() if k != "files"}
        report["planned_fi_transitions"] = report.pop("fi_transitions")
        report["fi_transitions"] = {}
        report["file_updates"] = {}
        report["unreadable_siblings"] = unreadable
        report["refused"] = True
        return {
            "entry_new_text": entry_text,
            "entry_desc": None,
            "sibling_operations": [],
            "sibling_preconditions": {},
            "requires_human_confirm": True,
            "refused": True,
            "unreadable_siblings": unreadable,
            "notes": notes,
            "report": report,
        }
    if unreadable:
        notes.append(
            "link_shader_filter_index: sibling INI(s) could not be read/parsed and were not "
            f"inspected: {bad_list}. No remap was needed for the readable files."
        )
    ent = rep["files"][entry_rel]
    entry_desc = None
    if ent["changed"]:
        entry_desc = (
            f"Registry remap ({registry.source}): {ent['decl_updates']} ShaderOverride filter_index "
            f"declaration(s) and {ent['ref_updates']} stage reference(s) -> canonical"
        )
    sib_ops: list[dict[str, Any]] = []
    sib_pre: dict[str, str] = {}
    for rel, (old, enc, sha) in sibs.items():
        f = rep["files"][rel]
        if not f["changed"]:
            continue
        sib_ops.append(
            _sibling_op(
                rel, old, f["new_text"], enc,
                f"Registry remap ({registry.source}): {f['decl_updates']} declaration(s), "
                f"{f['ref_updates']} stage reference(s) -> canonical",
            )
        )
        sib_pre[rel] = sha
    report = {k: v for k, v in rep.items() if k != "files"}
    report["file_updates"] = {
        r: {"decl_updates": f["decl_updates"], "ref_updates": f["ref_updates"]}
        for r, f in rep["files"].items() if f["changed"]
    }
    report["unreadable_siblings"] = unreadable
    report["refused"] = False
    return {
        "entry_new_text": ent["new_text"],
        "entry_desc": entry_desc,
        "sibling_operations": sib_ops,
        "sibling_preconditions": sib_pre,
        "requires_human_confirm": rep["requires_human_confirm"],
        "refused": False,
        "unreadable_siblings": unreadable,
        "notes": notes,
        "report": report,
    }


# --------------------------------------------------------------------------------------------
# Known hotfix replay ("Pass 5")
# --------------------------------------------------------------------------------------------


def parse_hotfix_op(op_name: str) -> tuple[bool, str | None]:
    """``apply_known_hotfix`` -> (True, None = all applicable); ``apply_known_hotfix:<id>`` -> (True, id)."""
    if op_name == HOTFIX_OP:
        return True, None
    if op_name.startswith(HOTFIX_OP + ":"):
        return True, op_name.split(":", 1)[1].strip() or None
    return False, None


def _mod_uses_fi(docs: list[dict[str, Any]], fis: tuple[str, ...]) -> bool:
    keys = {fi_key(f) for f in fis}
    for doc in docs:
        for ov in collect_shader_overrides(doc):
            if fi_key(ov["filter_index"]) in keys:
                return True
        for ref in iter_stage_refs(doc):
            if fi_key(ref["value"]) in keys:
                return True
    return False


def _mod_has_hotfix(docs: list[dict[str, Any]], hotfix: KnownHotfix) -> bool:
    target = hotfix.shader_hash
    for doc in docs:
        if any(s["name"].lower() == hotfix.section.lower() for s in doc["sections"]):
            return True
        for ov in collect_shader_overrides(doc):
            if target in ov["hashes"]:
                return True
    return False


def hotfix_applicability(texts: list[str], hotfix: KnownHotfix) -> tuple[bool, str]:
    """Declarative condition: mod uses any ``required_if_referenced_fi`` value and lacks the hotfix."""
    docs = [parse_ini_cst(t) for t in texts]
    if _mod_has_hotfix(docs, hotfix):
        return False, "already_present"
    if hotfix.required_if_referenced_fi and not _mod_uses_fi(docs, hotfix.required_if_referenced_fi):
        return False, "condition_not_met"
    return True, "applicable"


def _dominant_eol(doc: dict[str, Any]) -> str:
    crlf = sum(1 for ln in doc["lines"] if ln["raw"].endswith("\r\n"))
    lf = sum(1 for ln in doc["lines"] if ln["raw"].endswith("\n") and not ln["raw"].endswith("\r\n"))
    return "\r\n" if crlf > lf else "\n"


def append_hotfix_section(text: str, hotfix: KnownHotfix) -> str:
    """Append the hotfix section at end of file via CST raw slices (BOM / EOL preserved)."""
    doc = parse_ini_cst(text)
    eol = _dominant_eol(doc)
    raw_out = [ln["raw"] for ln in doc["lines"]]
    block: list[str] = []
    if raw_out:
        if not raw_out[-1].endswith(("\n", "\r\n")):
            raw_out[-1] += eol
        if raw_out[-1].strip():
            block.append(eol)
    block.append(f"; modfix known hotfix {hotfix.id} ({hotfix.source}){eol}")
    block.append(f"[{hotfix.section}]{eol}")
    block.extend(f"{k} = {v}{eol}" for k, v in hotfix.keys)
    new_text = render_cst_raw_lines(doc, raw_out + block)
    # Verify through the CST that the section now parses with its hash.
    chk = collect_shader_overrides(parse_ini_cst(new_text))
    if not any(hotfix.shader_hash in ov["hashes"] and ov["section"] == hotfix.section for ov in chk):
        raise ShaderRegistryError(f"hotfix {hotfix.id} did not round-trip through the CST")
    return new_text


def plan_known_hotfixes(
    entry_text: str,
    registry: ShaderRegistry,
    *,
    hotfix_id: str | None = None,
    sibling_texts: list[str] | None = None,
) -> tuple[str, list[str], list[dict[str, Any]]]:
    """Idempotently apply one (``hotfix_id``) or all applicable registry hotfixes to the entry INI.

    Condition and presence are evaluated over the entry INI plus ``sibling_texts`` (the rest of the
    mod), the section is inserted into the entry INI. Returns (new_text, descriptions, report rows).
    """
    if hotfix_id is not None and hotfix_id not in registry.hotfixes:
        raise KeyError(f"Unknown known hotfix id: {hotfix_id}")
    selected = [registry.hotfixes[hotfix_id]] if hotfix_id else list(registry.hotfixes.values())
    text = entry_text
    descs: list[str] = []
    rows: list[dict[str, Any]] = []
    for hf in selected:
        ok, reason = hotfix_applicability([text, *(sibling_texts or [])], hf)
        rows.append({"hotfix_id": hf.id, "status": "applied" if ok else reason, "section": hf.section})
        if not ok:
            continue
        text = append_hotfix_section(text, hf)
        descs.append(f"Applied known hotfix {hf.id}: added [{hf.section}] ({hf.description})")
    return text, descs, rows


def plan_known_hotfixes_for_mod(
    mod_root: Path | str,
    entry_rel: str,
    entry_text: str,
    registry: ShaderRegistry,
    *,
    hotfix_id: str | None = None,
    markers: list[str] | None = None,
) -> tuple[str, list[str], list[dict[str, Any]]]:
    sibs = _read_siblings(Path(mod_root), entry_rel, markers or [])
    return plan_known_hotfixes(
        entry_text, registry, hotfix_id=hotfix_id, sibling_texts=[t for t, _e, _s in sibs.values()]
    )


# --------------------------------------------------------------------------------------------
# Mods-root scan: who hijacks registry shaders globally
# --------------------------------------------------------------------------------------------


def scan_mods_for_registry_violations(
    mods_root: Path | str, registry: ShaderRegistry, markers: list[str] | None = None
) -> list[dict[str, Any]]:
    """Every INI under ``mods_root`` that reassigns a registry shader (hijack or non-canonical)."""
    root = Path(mods_root)
    out: list[dict[str, Any]] = []
    for p in _iter_mod_inis(root, markers or []):
        rel = p.relative_to(root).as_posix()
        try:
            text, _enc = decode_text_bytes(p.read_bytes())
        except (ValueError, UnicodeError):
            continue
        out.extend(registry_diagnostics(parse_ini_cst(text), registry, rel))
    return out

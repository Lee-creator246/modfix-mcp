"""Pass 8 — risk classification of cross-mod shared TextureOverride hashes.

``ini_audit_conflicts`` reports every hash that two active mods override on an
overlapping draw range. Not all of those are bugs:

* variants inside one NRMM ``_MANAGED_/<group>`` are mutually exclusive
  (only one is active), so a collision between them is harmless;
* two *different* characters' mods that hit the same hash + draw range only
  clash when both are fielded on screen at the same time (co-deploy risk);
* generic public component / material hashes are shared by many skins; the
  only risk is a skin that lacks namespace isolation or has missing files;
* an override whose replacement lines sit inside ``if $var`` with a persist
  default of 0 (e.g. a UI avatar mod's ``$useRound = 0``) is inactive by
  default, so the collision is low risk;
* entries whose explicit ``match_first_index`` / ``match_index_count`` differ never
  fire on the same draw (3DMigoto matches them exactly), so they never clash.

Everything here is read-only: pure functions over the collision records, plus
``collect_entry_context`` which reads INIs through ``read_text_lenient`` and the
lossless CST (``parse_ini_cst``) to learn namespaces and toggle gating. Nothing
writes to user files.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .native_bridge import parse_ini_cst
from .text_codec import read_text_lenient

RISK_CLASSES: tuple[str, ...] = (
    "co_deploy_risk",
    "same_mod_internal",
    "shared_component",
    "toggle_gated",
    "namespaced_safe",
    "range_disjoint",
    "same_group_exclusive",
)

SEVERITY_RANK: dict[str, int] = {"ignore": 0, "info": 1, "low": 2, "medium": 3, "high": 4}

_BASE_SEVERITY: dict[str, str] = {
    "co_deploy_risk": "medium",
    "same_mod_internal": "medium",
    "shared_component": "low",
    "toggle_gated": "low",
    "namespaced_safe": "info",
    "range_disjoint": "info",
    "same_group_exclusive": "ignore",
}

# Classes a batch verdict should still surface for human confirmation.
ACTIONABLE_CLASSES: frozenset[str] = frozenset({"co_deploy_risk", "same_mod_internal"})

DEFAULT_SHARED_THRESHOLD = 4
DEFAULT_TOP_N = 10

# Keys inside a TextureOverride that only describe *what* to match, not what to replace.
_MATCH_ONLY_KEYS = frozenset(
    {
        "hash",
        "match_first_index",
        "match_index_count",
        "match_priority",
        "filter_index",
        "allow_duplicate_hash",
        "match_type",
        "match_usage",
        "match_bind_flags",
        "match_cpu_access_flags",
        "match_misc_flags",
        "match_byte_width",
        "match_stride",
        "match_mips",
        "match_format",
        "match_width",
        "match_height",
        "match_depth",
        "match_array",
        "match_msaa",
        "match_msaa_quality",
        "match_first_vertex",
        "match_vertex_count",
        "match_first_instance",
        "match_instance_count",
    }
)


# ---------------------------------------------------------------------------
# Mod identity
# ---------------------------------------------------------------------------


def mod_unit_of(rel_file: str) -> dict[str, Any]:
    """Identify the mod unit an INI belongs to from its path relative to ``Mods/``.

    NRMM ``_MANAGED_/<group>/<mod>/...`` -> unit ``nrmm:<group>`` (variants of one
    group are one character slot), variant ``<mod>``. Otherwise the first path
    component (same rule as ``_discover_mod_dirs`` in the batch audit).
    """
    parts = [p for p in rel_file.replace("\\", "/").split("/") if p]
    low = [p.lower() for p in parts]
    for idx, part in enumerate(low):
        if part == "_managed_" and idx + 2 < len(low):
            return {
                "unit": f"nrmm:{low[idx + 1]}",
                "nrmm_group": low[idx + 1],
                "variant": low[idx + 2],
                "mod_prefix": "/".join(low[: idx + 3]),
            }
    if len(low) > 1:
        return {"unit": f"mod:{low[0]}", "nrmm_group": None, "variant": low[0], "mod_prefix": low[0]}
    name = low[0] if low else ""
    return {"unit": f"file:{name}", "nrmm_group": None, "variant": name, "mod_prefix": name}


def _meta_for(mod_meta: Mapping[str, Any] | None, unit: dict[str, Any], rel_file: str) -> dict[str, Any]:
    """Look up optional per-mod metadata by file, variant prefix or unit key."""
    if not mod_meta:
        return {}
    for key in (rel_file, rel_file.lower(), unit["mod_prefix"], unit["unit"], unit["variant"]):
        if key in mod_meta and isinstance(mod_meta[key], Mapping):
            return dict(mod_meta[key])
    return {}


# ---------------------------------------------------------------------------
# Ranges
# ---------------------------------------------------------------------------


def _to_int(val: Any) -> int | None:
    if val is None:
        return None
    if isinstance(val, int):
        return val
    txt = str(val).split(";", 1)[0].strip()
    try:
        return int(txt, 0)
    except ValueError:
        try:
            return int(float(txt))
        except ValueError:
            return None


def _filter_value(val: Any) -> int | str | None:
    """Normalise one draw filter value: ``None`` = unspecified, int when numeric, else raw text."""
    if val is None:
        return None
    n = _to_int(val)
    if n is not None:
        return n
    txt = str(val).split(";", 1)[0].strip().lower()
    return txt or None


def ranges_overlap(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """True when two hash entries can match the same draw call.

    3DMigoto treats ``match_first_index`` / ``match_index_count`` as *equality* filters
    on the draw's ``StartIndexLocation`` / ``IndexCount`` (not as an index interval), and
    an override without a filter matches every draw of its hash. So two entries can fire
    on one draw only when, for each of the two filters, the values are equal or at least
    one side leaves it unspecified — the same rule ``ini_audit_conflicts`` uses.
    """
    for key in ("match_first_index", "match_index_count"):
        va, vb = _filter_value(a.get(key)), _filter_value(b.get(key))
        if va is not None and vb is not None and va != vb:
            return False
    return True


def _range_label(e: Mapping[str, Any]) -> str:
    f = e.get("match_first_index")
    c = e.get("match_index_count")
    if f is None and c is None:
        return "unrestricted"
    parts = ([f"first={f}"] if f is not None else []) + ([f"count={c}"] if c is not None else [])
    return ",".join(parts)


# ---------------------------------------------------------------------------
# CST-derived entry context: namespaces and default-0 toggle gating
# ---------------------------------------------------------------------------

_VAR_RE = re.compile(r"\$[\\\w.]+")
_CMP_RE = re.compile(r"^\s*(!?)\s*(\$[\\\w.]+)\s*(?:(==|!=|>=|<=|>|<)\s*(-?[0-9.]+))?\s*$")


def _parse_number(txt: str) -> float | None:
    t = txt.split(";", 1)[0].strip()
    if t == "":
        return 0.0
    try:
        return float(t)
    except ValueError:
        return None


def _constants_defaults(doc: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """``$var`` -> {default, persist} from ``[Constants]`` declarations (undeclared value = 0)."""
    out: dict[str, dict[str, Any]] = {}
    for line in doc.get("lines", []):
        if line.get("kind") != "key_value" or line.get("section_kind") != "constants":
            continue
        key = str(line.get("key") or "")
        tokens = key.split()
        var = next((t for t in tokens if t.startswith("$")), None)
        if not var:
            continue
        default = _parse_number(str(line.get("value") or ""))
        out[var.lower()] = {
            "var": var,
            "default": default,
            "persist": "persist" in [t.lower() for t in tokens],
        }
    for raw_var in (doc.get("symbols", {}).get("variables_declared", {}) or {}).get("global", []):
        out.setdefault(raw_var.lower(), {"var": raw_var, "default": 0.0, "persist": False})
    return out


def _atom_default_false(atom: str, defaults: Mapping[str, Mapping[str, Any]]) -> tuple[bool, str | None]:
    """Evaluate one comparison under declared defaults. Returns (is_false_by_default, var)."""
    atom = atom.strip().strip("()").strip()
    m = _CMP_RE.match(atom)
    if not m:
        return False, None
    neg, var, op, num = m.group(1), m.group(2), m.group(3), m.group(4)
    info = defaults.get(var.lower())
    if info is None or info.get("default") is None:
        return False, None
    d = float(info["default"])
    if op is None:
        truth = d != 0.0
    else:
        try:
            n = float(num)
        except (TypeError, ValueError):
            return False, None
        truth = {
            "==": d == n,
            "!=": d != n,
            ">": d > n,
            ">=": d >= n,
            "<": d < n,
            "<=": d <= n,
        }[op]
    if neg:
        truth = not truth
    return (not truth), var


def condition_false_by_default(expr: str, defaults: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Return the vars that make ``expr`` false under defaults ([] = may be true / unknown).

    Supports ``$v``, ``!$v``, ``$v <op> N`` joined by ``&&`` / ``||`` (no nested parentheses
    mixing both). Anything it cannot evaluate is treated as possibly true (conservative).
    """
    if "(" in expr and "||" in expr:
        return []
    disjuncts = expr.split("||")
    gate_vars: list[str] = []
    for disj in disjuncts:
        conj_false = False
        for atom in disj.split("&&"):
            is_false, var = _atom_default_false(atom, defaults)
            if is_false and var:
                conj_false = True
                gate_vars.append(var)
                break
        if not conj_false:
            return []
    return gate_vars


def analyze_ini_overrides(text: str) -> dict[str, Any]:
    """Per-section namespace / toggle-gating context of one INI, read through the CST.

    Returns ``{"namespaced": bool, "namespaces": [...], "sections": {section_lower:
    {"gated": bool, "gated_by": [{var, default, persist}], "effective_lines": int}}}``.
    A TextureOverride is *gated* when every replacement line (ib/vb/ps-t*/run/...) is
    inside an ``if`` branch that is false under the declared defaults.
    """
    doc = parse_ini_cst(text)
    defaults = _constants_defaults(doc)
    namespaces = list(doc.get("namespaces") or [])
    sections: dict[str, dict[str, Any]] = {}

    stack: list[list[str]] = []  # per open if-block: vars gating the current branch ([] = maybe true)
    current: str | None = None
    for line in doc.get("lines", []):
        kind = line.get("kind")
        if kind == "section_header":
            stack = []
            sec = line.get("section")
            current = sec.lower() if sec and line.get("section_kind") == "texture_override" else None
            if current is not None:
                sections.setdefault(current, {"gated": False, "gated_by": [], "effective_lines": 0, "_open": 0})
            continue
        if current is None:
            continue
        rec = sections[current]
        if kind == "control_flow":
            raw = str(line.get("raw") or "").split(";", 1)[0].strip()
            low = raw.lower()
            if low.startswith("endif"):
                if stack:
                    stack.pop()
            elif low.startswith(("else if ", "elif ")):
                cond = raw.split(None, 2)[2] if low.startswith("else if ") else raw.split(None, 1)[1]
                if stack:
                    stack[-1] = condition_false_by_default(cond, defaults)
            elif low.startswith("else"):
                if stack:
                    stack[-1] = []  # else-branch of a default-false if is true by default
            elif low.startswith("if "):
                stack.append(condition_false_by_default(raw[3:], defaults))
            continue
        if kind != "key_value":
            continue
        key = str(line.get("key") or "").strip().lower()
        if key in _MATCH_ONLY_KEYS:
            continue
        rec["effective_lines"] += 1
        gating = [v for frame in stack for v in frame]
        if gating:
            for v in gating:
                info = defaults.get(v.lower(), {})
                item = {"var": info.get("var", v), "default": info.get("default"), "persist": info.get("persist", False)}
                if item not in rec["gated_by"]:
                    rec["gated_by"].append(item)
        else:
            rec["_open"] += 1

    for rec in sections.values():
        rec["gated"] = rec["effective_lines"] > 0 and rec.pop("_open") == 0
        if not rec["gated"]:
            rec["gated_by"] = []
    return {"namespaced": bool(namespaces), "namespaces": namespaces, "sections": sections}


def collect_entry_context(mods_root: str | Path, files: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Read-only: ``rel_file -> analyze_ini_overrides(...)`` for each colliding INI."""
    root = Path(mods_root)
    out: dict[str, dict[str, Any]] = {}
    for rel in sorted(set(files)):
        p = root / rel
        try:
            out[rel] = analyze_ini_overrides(read_text_lenient(p))
        except Exception as exc:  # noqa: BLE001 - context is best-effort; never break the audit
            out[rel] = {"namespaced": None, "namespaces": [], "sections": {}, "error": type(exc).__name__}
    return out


def _entry_ctx(entry_context: Mapping[str, Any] | None, e: Mapping[str, Any]) -> dict[str, Any]:
    if not entry_context:
        return {}
    fctx = entry_context.get(e.get("file", ""))
    if not fctx:
        return {}
    sec = fctx.get("sections", {}).get(str(e.get("section", "")).lower(), {})
    return {"namespaced": fctx.get("namespaced"), "gated": sec.get("gated", False), "gated_by": sec.get("gated_by", [])}


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _enrich(e: Mapping[str, Any], entry_context: Mapping[str, Any] | None, mod_meta: Mapping[str, Any] | None) -> dict[str, Any]:
    rel = str(e.get("file", ""))
    unit = mod_unit_of(rel)
    ctx = _entry_ctx(entry_context, e)
    meta = _meta_for(mod_meta, unit, rel)
    namespaced = e.get("namespaced", ctx.get("namespaced", meta.get("namespaced")))
    gated = bool(e.get("gated", ctx.get("gated", False)))
    gated_by = list(e.get("gated_by") or ctx.get("gated_by") or [])
    return {
        **{k: v for k, v in e.items() if k != "nrmm_group"},
        "_unit": unit,
        "_identity": str(meta.get("character") or unit["unit"]),
        "_namespaced": namespaced,
        "_gated": gated,
        "_gated_by": gated_by,
        "_missing_files": bool(meta.get("missing_files")),
    }


def _pair_class(a: Mapping[str, Any], b: Mapping[str, Any]) -> str:
    ua, ub = a["_unit"], b["_unit"]
    if ua["unit"] == ub["unit"]:
        if ua["nrmm_group"] is not None and ua["variant"] != ub["variant"]:
            return "same_group_exclusive"
        return "same_mod_internal"
    if ranges_overlap(a, b):
        if a["_gated"] or b["_gated"]:
            return "toggle_gated"
        return "co_deploy_risk"
    if a["_namespaced"] and b["_namespaced"]:
        return "namespaced_safe"
    return "range_disjoint"


def _advice(h: str, cls: str, entries: list[dict[str, Any]], identities: list[str], threshold: int) -> str:
    names = ", ".join(i.split(":", 1)[-1] for i in identities[:4]) + (" …" if len(identities) > 4 else "")
    ranges = sorted({_range_label(e) for e in entries})
    rtxt = "/".join(ranges[:3])
    if cls == "co_deploy_risk":
        return (
            f"Hash {h} is overridden by {len(identities)} different mods ({names}) on the same draw range ({rtxt}). "
            "Each works alone; this is not a file bug. Avoid fielding both on screen at the same time, "
            "or disable one of them."
        )
    if cls == "same_mod_internal":
        return (
            f"Hash {h} is overridden twice inside the same mod ({names}) by different INIs; "
            "check multi_active_ini_dirs and keep one INI active."
        )
    if cls == "shared_component":
        return (
            f"Hash {h} is a shared component/material used by {len(identities)} mods (≥{threshold}). "
            "Not a conflict by itself; it only bleeds into other characters on screen when one skin lacks "
            "namespace isolation or has missing resource files — fix that skin rather than the others."
        )
    if cls == "toggle_gated":
        vars_ = sorted({g["var"] for e in entries for g in e["_gated_by"]})
        return (
            f"Hash {h} collides only while toggle(s) {', '.join(vars_) or '?'} are switched on "
            "(declared default 0); safe at defaults. Avoid enabling the toggle while the other mod is on screen."
        )
    if cls == "namespaced_safe":
        return f"Hash {h} is shared by namespaced mods with different exact match filters ({rtxt}); no action."
    if cls == "range_disjoint":
        return (
            f"Hash {h} is shared with different exact match_first_index/match_index_count filters ({rtxt}); "
            "no draw matches both, no action."
        )
    return f"Hash {h} only collides between variants of one NRMM group (only one is active); ignore."


def classify_hash(
    h: str,
    entries: list[Mapping[str, Any]],
    *,
    entry_context: Mapping[str, Any] | None = None,
    mod_meta: Mapping[str, Any] | None = None,
    shared_threshold: int = DEFAULT_SHARED_THRESHOLD,
) -> dict[str, Any]:
    """Classify one hash from its entries. Returns risk_class/severity/advice + compact evidence."""
    rich = [_enrich(e, entry_context, mod_meta) for e in entries]
    identities = sorted({e["_identity"] for e in rich})
    pair_classes: set[str] = set()
    for i, a in enumerate(rich):
        for b in rich[i + 1 :]:
            if a.get("file") == b.get("file"):
                continue
            pair_classes.add(_pair_class(a, b))

    if len(identities) >= max(2, shared_threshold):
        cls = "shared_component"
    else:
        for cls in ("co_deploy_risk", "same_mod_internal", "toggle_gated", "namespaced_safe", "range_disjoint"):
            if cls in pair_classes:
                break
        else:
            cls = "same_group_exclusive"

    severity = _BASE_SEVERITY[cls]
    reasons: list[str] = []
    if cls == "shared_component":
        weak = sorted(
            {e["_identity"] for e in rich if e["_namespaced"] is False or e["_missing_files"]}
        )
        if weak:
            severity = "medium"
            reasons.append("unisolated_or_missing_files:" + ",".join(w.split(":", 1)[-1] for w in weak[:5]))
    if cls == "co_deploy_risk" and all(e.get("match_first_index") is None for e in rich):
        reasons.append("both_unrestricted")

    return {
        "risk_class": cls,
        "severity": severity,
        "advice": _advice(h, cls, rich, identities, shared_threshold),
        "mod_count": len(identities),
        "mods": [i.split(":", 1)[-1] for i in identities[:8]],
        "pair_classes": sorted(pair_classes),
        "reasons": reasons,
    }


def classify_hash_collisions(
    collisions: Mapping[str, Mapping[str, Any]],
    *,
    all_hash_entries: Mapping[str, list[Mapping[str, Any]]] | None = None,
    entry_context: Mapping[str, Any] | None = None,
    mod_meta: Mapping[str, Any] | None = None,
    shared_threshold: int = DEFAULT_SHARED_THRESHOLD,
    top_n: int = DEFAULT_TOP_N,
) -> dict[str, Any]:
    """Pure: classify every collision record (``ini_audit_conflicts.hash_collisions`` shape).

    ``all_hash_entries`` (optional, the audit's raw ``hash -> entries`` map) lets the
    classifier see every mod using a hash, including entries on disjoint ranges that
    the audit dropped, so shared components are counted correctly and extra shared
    hashes appear in the summary. Returns ``{"classified": {hash: risk}, "summary": ...}``.
    """
    classified: dict[str, dict[str, Any]] = {}
    for h, rec in collisions.items():
        entries = list(rec.get("entries") or [])
        if all_hash_entries and h in all_hash_entries:
            seen = {(e.get("file"), e.get("section"), e.get("line")) for e in entries}
            entries += [
                e for e in all_hash_entries[h] if (e.get("file"), e.get("section"), e.get("line")) not in seen
            ]
        classified[h] = classify_hash(
            h, entries, entry_context=entry_context, mod_meta=mod_meta, shared_threshold=shared_threshold
        )

    extra_shared: dict[str, dict[str, Any]] = {}
    if all_hash_entries:
        for h, entries in all_hash_entries.items():
            if h in classified:
                continue
            idents = {mod_unit_of(str(e.get("file", "")))["unit"] for e in entries}
            if len(idents) >= max(2, shared_threshold):
                extra_shared[h] = classify_hash(
                    h, list(entries), entry_context=entry_context, mod_meta=mod_meta, shared_threshold=shared_threshold
                )

    return {
        "classified": classified,
        "extra_shared": extra_shared,
        "summary": summarize_hash_risk(classified, extra_shared=extra_shared, top_n=top_n, shared_threshold=shared_threshold,
                                       gating_info_available=entry_context is not None),
    }


def summarize_hash_risk(
    classified: Mapping[str, Mapping[str, Any]],
    *,
    extra_shared: Mapping[str, Mapping[str, Any]] | None = None,
    top_n: int = DEFAULT_TOP_N,
    shared_threshold: int = DEFAULT_SHARED_THRESHOLD,
    gating_info_available: bool = False,
) -> dict[str, Any]:
    """Compact summary: counts per class / severity + top-N hashes by severity then mod count."""
    by_class = {c: 0 for c in RISK_CLASSES}
    by_sev: dict[str, int] = {}
    for r in classified.values():
        by_class[r["risk_class"]] = by_class.get(r["risk_class"], 0) + 1
        by_sev[r["severity"]] = by_sev.get(r["severity"], 0) + 1
    ranked = sorted(
        classified.items(),
        key=lambda kv: (-SEVERITY_RANK.get(kv[1]["severity"], 0), -kv[1]["mod_count"], kv[0]),
    )
    top = [
        {
            "hash": h,
            "risk_class": r["risk_class"],
            "severity": r["severity"],
            "mod_count": r["mod_count"],
            "advice": r["advice"],
        }
        for h, r in ranked[: max(0, top_n)]
        if r["severity"] != "ignore"
    ]
    extra = extra_shared or {}
    extra_top = sorted(extra.items(), key=lambda kv: (-kv[1]["mod_count"], kv[0]))[: max(0, top_n)]
    return {
        "pass": "hash_risk_v1",
        "collision_count": len(classified),
        "by_class": {k: v for k, v in by_class.items() if v},
        "by_severity": by_sev,
        "actionable_count": sum(1 for r in classified.values() if r["risk_class"] in ACTIONABLE_CLASSES),
        "top_hashes": top,
        "shared_component_hashes_outside_collisions": [
            {"hash": h, "mod_count": r["mod_count"], "severity": r["severity"]} for h, r in extra_top
        ],
        "shared_threshold": shared_threshold,
        "gating_info_available": gating_info_available,
    }


def attach_hash_risk(
    collisions: dict[str, dict[str, Any]],
    *,
    mods_root: str | Path | None = None,
    all_hash_entries: Mapping[str, list[Mapping[str, Any]]] | None = None,
    mod_meta: Mapping[str, Any] | None = None,
    shared_threshold: int = DEFAULT_SHARED_THRESHOLD,
    top_n: int = DEFAULT_TOP_N,
) -> dict[str, Any]:
    """Hook helper for ``ini_audit_conflicts``: annotate each collision in place with
    ``risk_class`` / ``severity`` / ``advice`` / ``mod_count`` and return ``hash_risk_summary``.

    When ``mods_root`` is given, the colliding INIs are re-read (read-only, CST) to learn
    namespaces and default-0 toggle gating.
    """
    entry_context = None
    if mods_root is not None:
        files: set[str] = set()
        for rec in collisions.values():
            files.update(str(e.get("file")) for e in rec.get("entries", []) if e.get("file"))
        if all_hash_entries:
            for h in collisions:
                files.update(str(e.get("file")) for e in all_hash_entries.get(h, []) if e.get("file"))
        entry_context = collect_entry_context(mods_root, files)
    res = classify_hash_collisions(
        collisions,
        all_hash_entries=all_hash_entries,
        entry_context=entry_context,
        mod_meta=mod_meta,
        shared_threshold=shared_threshold,
        top_n=top_n,
    )
    for h, risk in res["classified"].items():
        collisions[h].update(
            {
                "risk_class": risk["risk_class"],
                "severity": risk["severity"],
                "advice": risk["advice"],
                "mod_count": risk["mod_count"],
            }
        )
    return res["summary"]


def mod_collision_risk(collisions: Mapping[str, Mapping[str, Any]], colliding_hashes: Iterable[str]) -> dict[str, Any]:
    """Hook helper for ``mod_batch_audit``: split one mod's colliding hashes by risk class.

    Records without ``risk_class`` (pass 8 not run) count as actionable, preserving the
    old verdict behaviour.
    """
    by_class: dict[str, int] = {}
    actionable: list[str] = []
    for h in colliding_hashes:
        cls = collisions.get(h, {}).get("risk_class")
        by_class[cls or "unclassified"] = by_class.get(cls or "unclassified", 0) + 1
        if cls is None or cls in ACTIONABLE_CLASSES:
            actionable.append(h)
    return {"actionable_hashes": actionable, "risk_classes": by_class}

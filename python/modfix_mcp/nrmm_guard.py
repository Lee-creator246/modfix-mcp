"""NRMM managed-rewrite pollution guard (read-only analysis + dry-run planner).

NRMM rewrites the INIs it manages under ``Mods/_MANAGED_/group_N/<mod>/`` and keeps the
pre-rewrite text next to each one as ``<name>.ini_managed_backup``. Two kinds of damage
have been seen after a manage operation:

* ``allow_duplicate_hash = overrule`` downgraded to ``true`` (or dropped), which silently
  breaks cross-mod ShaderOverride ``filter_index`` linking;
* broken ``;-;`` "errored conditional" lines that comment out a line which was active in
  the backup.

This module only reads files. It compares the active INI with its backup through the
lossless CST (never regex), emits diagnostics for ``ini_lint_static`` and plans the
``restore_nrmm_overrule`` patch op as new text for ``replace_cst_utf8``. Writing stays with
``tx_apply_patch``; plans that touch ``_MANAGED_`` always require human confirmation because
NRMM owns that directory and can re-pollute it on its next manage run.
"""

from __future__ import annotations

import difflib
import hashlib
from pathlib import Path
from typing import Any

from .cst_engine import _split_eol, rebuild_kv_line, render_cst_raw_lines
from .native_bridge import parse_ini_cst
from .text_codec import decode_text_lenient

BACKUP_SUFFIX = "_managed_backup"
OP_NAME = "restore_nrmm_overrule"
RULE_OVERRULE_DOWNGRADE = "NRMM_OVERRULE_DOWNGRADE"
RULE_ERROR_MARKER_VS_BACKUP = "NRMM_ERROR_MARKER_VS_BACKUP"

_ERROR_MARKER = ";-;"
_NRMM_HEADER_HINT = "are errored conditional lines"
_ALLOW_KEY = "allow_duplicate_hash"

REPOLLUTE_NOTE = (
    "Target lives under NRMM `_MANAGED_`: NRMM may re-pollute it on its next manage "
    "operation. Apply only through tx_apply_patch with human confirmation, and re-run "
    "ini_lint_static / restore_nrmm_overrule after every NRMM manage."
)


# --------------------------------------------------------------------------- paths


def is_nrmm_managed_path(path: str | Path) -> bool:
    """True if any path component is NRMM's `_MANAGED_` directory (case-insensitive)."""
    return any(part.upper() == "_MANAGED_" for part in Path(path).parts)


def find_managed_backup(ini_path: str | Path) -> Path | None:
    """Return the `<name>.ini_managed_backup` sibling of `ini_path` (case-insensitive) or None."""
    p = Path(ini_path)
    parent = p.parent
    if not parent.is_dir():
        return None
    wanted = (p.name + BACKUP_SUFFIX).lower()
    for child in sorted(parent.iterdir()):
        if child.is_file() and child.name.lower() == wanted:
            return child
    return None


# --------------------------------------------------------------------------- CST helpers


def _is_error_marker_line(ln: dict[str, Any]) -> bool:
    if ln.get("kind") != "comment":
        return False
    s = ln["raw"].strip()
    return s.startswith(_ERROR_MARKER) and _NRMM_HEADER_HINT not in s.lower()


def _value_nocomment(value: str) -> str:
    return value.split(";", 1)[0].strip()


def _section_keys(doc: dict[str, Any]) -> list[tuple[str, int] | None]:
    """Map each line index to a `(section_name_lower, occurrence)` key (None before first header)."""
    keys: list[tuple[str, int] | None] = []
    occ: dict[str, int] = {}
    cur: tuple[str, int] | None = None
    starts = {s["start_line"]: s["name"] for s in doc.get("sections", [])}
    for ln in doc["lines"]:
        if ln["kind"] == "section_header" and ln["line_no"] in starts:
            name = starts[ln["line_no"]].lower()
            occ[name] = occ.get(name, 0) + 1
            cur = (name, occ[name])
        keys.append(cur)
    return keys


def _section_display(doc: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    out: dict[tuple[str, int], dict[str, Any]] = {}
    occ: dict[str, int] = {}
    for s in doc.get("sections", []):
        name = s["name"].lower()
        occ[name] = occ.get(name, 0) + 1
        out[(name, occ[name])] = s
    return out


def _kv_by_section(
    doc: dict[str, Any], keys: list[tuple[str, int] | None]
) -> dict[tuple[str, int] | None, list[tuple[int, dict[str, Any]]]]:
    out: dict[tuple[str, int] | None, list[tuple[int, dict[str, Any]]]] = {}
    for idx, ln in enumerate(doc["lines"]):
        if ln["kind"] == "key_value":
            out.setdefault(keys[idx], []).append((idx, ln))
    return out


# --------------------------------------------------------------------------- diff


def _overrule_downgrades(
    act: dict[str, Any],
    bak: dict[str, Any],
    act_keys: list[tuple[str, int] | None],
    bak_keys: list[tuple[str, int] | None],
) -> list[dict[str, Any]]:
    act_kv = _kv_by_section(act, act_keys)
    bak_kv = _kv_by_section(bak, bak_keys)
    act_secs = _section_display(act)
    bak_secs = _section_display(bak)
    found: list[dict[str, Any]] = []
    for sec_key, bak_lines in bak_kv.items():
        if sec_key is None:
            continue
        bak_allow = [(i, ln) for i, ln in bak_lines if ln["key"].lower() == _ALLOW_KEY]
        if not any(_value_nocomment(ln["value"]).lower() == "overrule" for _, ln in bak_allow):
            continue
        b_idx, b_ln = next(
            (i, ln) for i, ln in bak_allow if _value_nocomment(ln["value"]).lower() == "overrule"
        )
        sec_name = bak_secs[sec_key]["name"]
        if sec_key not in act_secs:
            found.append(
                {
                    "section": sec_name,
                    "kind": "section_missing",
                    "active_line": None,
                    "active_value": None,
                    "backup_line": b_ln["line_no"],
                    "backup_value": "overrule",
                    "restorable": False,
                }
            )
            continue
        act_allow = [
            (i, ln) for i, ln in act_kv.get(sec_key, []) if ln["key"].lower() == _ALLOW_KEY
        ]
        if not act_allow:
            found.append(
                {
                    "section": act_secs[sec_key]["name"],
                    "kind": "key_missing",
                    "active_line": None,
                    "active_value": None,
                    "backup_line": b_ln["line_no"],
                    "backup_value": "overrule",
                    "restorable": True,
                    "_insert_after_line": _insert_anchor(act, act_secs[sec_key]),
                    "_backup_idx": b_idx,
                    "_sec_key": sec_key,
                }
            )
            continue
        for a_idx, a_ln in act_allow:
            a_val = _value_nocomment(a_ln["value"]).lower()
            if a_val == "overrule":
                continue
            found.append(
                {
                    "section": act_secs[sec_key]["name"],
                    "kind": "value_changed",
                    "active_line": a_ln["line_no"],
                    "active_value": a_val,
                    "backup_line": b_ln["line_no"],
                    "backup_value": "overrule",
                    "restorable": True,
                    "_active_idx": a_idx,
                }
            )
    return found


def _insert_anchor(doc: dict[str, Any], sec: dict[str, Any]) -> int:
    """Line number after which a missing `allow_duplicate_hash` is inserted: the section's
    `hash` line if any, else its header."""
    anchor = sec["start_line"]
    for ln in doc["lines"][sec["start_line"] - 1 : sec["end_line"]]:
        if ln["kind"] == "key_value" and ln["key"].lower() == "hash":
            anchor = ln["line_no"]
            break
    return anchor


def _marker_alignment(
    act: dict[str, Any],
    bak: dict[str, Any],
    act_keys: list[tuple[str, int] | None],
    bak_keys: list[tuple[str, int] | None],
) -> list[dict[str, Any]]:
    a_lines = act["lines"]
    b_lines = bak["lines"]
    a_norm = [ln["raw"].strip() for ln in a_lines]
    b_norm = [ln["raw"].strip() for ln in b_lines]
    sm = difflib.SequenceMatcher(None, a_norm, b_norm, autojunk=False)
    opcodes = sm.get_opcodes()
    # Backup lines that still exist verbatim in the active INI: a `;-;` copy of one of them
    # must not be "restored" (that would duplicate a live line).
    still_active = {j for tag, _i1, _i2, j1, j2 in opcodes if tag == "equal" for j in range(j1, j2)}
    found: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue  # marker already present in the backup -> not NRMM's new damage
        for i in range(i1, i2):
            ln = a_lines[i]
            if not _is_error_marker_line(ln):
                continue
            payload = a_norm[i][len(_ERROR_MARKER) :].strip()
            sec_key = act_keys[i]
            aligned: int | None = None
            method: str | None = None
            # 1) content match: the payload equals exactly one non-comment backup line
            #    of the same section.
            all_cands = [
                j
                for j, b_ln in enumerate(b_lines)
                if bak_keys[j] == sec_key
                and b_ln["kind"] not in ("comment", "blank")
                and payload
                and b_norm[j] == payload
            ]
            cands = [j for j in all_cands if j not in still_active]
            if all_cands and not cands:
                method = "already_active"
            elif len(cands) == 1:
                aligned, method = cands[0], "content_match"
            elif not all_cands and tag == "replace" and (i2 - i1) == (j2 - j1):
                # 2) positional: a same-size replaced block maps line-for-line.
                j = j1 + (i - i1)
                b_ln = b_lines[j]
                if (
                    bak_keys[j] == sec_key
                    and b_ln["kind"] not in ("comment", "blank")
                    and not _is_error_marker_line(b_ln)
                    and j not in still_active
                ):
                    aligned, method = j, "positional"
            found.append(
                {
                    "line": ln["line_no"],
                    "section": ln.get("section"),
                    "active_raw": a_norm[i],
                    "backup_line": b_lines[aligned]["line_no"] if aligned is not None else None,
                    "backup_raw": b_norm[aligned] if aligned is not None else None,
                    "alignment": method or ("ambiguous" if len(cands) > 1 else "none"),
                    "restorable": aligned is not None,
                    "_active_idx": i,
                    "_backup_idx": aligned,
                }
            )
    return found


def _other_key_changes(
    act: dict[str, Any],
    bak: dict[str, Any],
    act_keys: list[tuple[str, int] | None],
    bak_keys: list[tuple[str, int] | None],
) -> dict[str, int]:
    def bag(doc: dict[str, Any], keys: list[tuple[str, int] | None]) -> dict[tuple[Any, str], list[str]]:
        out: dict[tuple[Any, str], list[str]] = {}
        for idx, ln in enumerate(doc["lines"]):
            if ln["kind"] == "key_value" and ln["key"].lower() != _ALLOW_KEY:
                out.setdefault((keys[idx], ln["key"].lower()), []).append(ln["value"].strip())
        return out

    a_bag = bag(act, act_keys)
    b_bag = bag(bak, bak_keys)
    added = removed = changed = 0
    for k in set(a_bag) | set(b_bag):
        av = a_bag.get(k, [])
        bv = b_bag.get(k, [])
        common = min(len(av), len(bv))
        changed += sum(1 for x, y in zip(av[:common], bv[:common], strict=False) if x != y)
        added += max(0, len(av) - len(bv))
        removed += max(0, len(bv) - len(av))
    a_secs = set(_section_display(act))
    b_secs = set(_section_display(bak))
    return {
        "keys_changed": changed,
        "keys_added": added,
        "keys_removed": removed,
        "sections_added": len(a_secs - b_secs),
        "sections_removed": len(b_secs - a_secs),
        "total": changed + added + removed,
    }


def _public(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in it.items() if not k.startswith("_")} for it in items]


def _allow_marker_payload(ln: dict[str, Any]) -> dict[str, Any] | None:
    """If `ln` is a `;-;` line commenting out an `allow_duplicate_hash = ...` assignment,
    return the payload parsed as a CST `key_value` line (no EOL), else None."""
    if not _is_error_marker_line(ln):
        return None
    body, _ = _split_eol(ln["raw"])
    payload = body.strip()[len(_ERROR_MARKER) :].strip()
    if "=" not in payload:
        return None
    parsed = parse_ini_cst("[x]\n" + payload)["lines"]
    if len(parsed) != 2 or parsed[1]["kind"] != "key_value":
        return None
    kv = parsed[1]
    return kv if kv["key"].lower() == _ALLOW_KEY else None


def _merge_commented_allow(
    act: dict[str, Any],
    bak: dict[str, Any],
    act_keys: list[tuple[str, int] | None],
    bak_keys: list[tuple[str, int] | None],
    downgrades: list[dict[str, Any]],
    markers: list[dict[str, Any]],
) -> None:
    """Hand `;-; allow_duplicate_hash = ...` markers to the overrule logic (in place).

    Only for sections whose backup has `allow_duplicate_hash = overrule`:
    * no active key there (``key_missing``): the first such marker becomes a
      ``commented_out`` downgrade, un-commented in place by the planner, instead of a new
      key being inserted next to a restored marker line (that produced the key twice); the
      marker is then not reported a second time;
    * any further such marker, or one in a section that still has an active key, is
      ``superseded_by_active_key``: left as a comment, since restoring it would duplicate
      the key.
    Elsewhere the marker keeps the generic backup-line alignment.
    """
    bak_overrule = {
        bak_keys[i]
        for i, ln in enumerate(bak["lines"])
        if ln["kind"] == "key_value"
        and ln["key"].lower() == _ALLOW_KEY
        and _value_nocomment(ln["value"]).lower() == "overrule"
        and bak_keys[i] is not None
    }
    missing = {d["_sec_key"]: d for d in downgrades if d["kind"] == "key_missing"}
    kept: list[dict[str, Any]] = []
    for m in markers:
        a_idx = m["_active_idx"]
        sec_key = act_keys[a_idx]
        kv = _allow_marker_payload(act["lines"][a_idx])
        if kv is None or sec_key not in bak_overrule:
            kept.append(m)
            continue
        d = missing.pop(sec_key, None)
        if d is not None:
            d.pop("_insert_after_line", None)
            d.update(
                {
                    "kind": "commented_out",
                    "active_line": m["line"],
                    "active_value": _value_nocomment(kv["value"]).lower(),
                    "_active_idx": a_idx,
                    "_payload": kv,
                }
            )
            continue
        m.update(
            {
                "alignment": "superseded_by_active_key",
                "restorable": False,
                "backup_line": None,
                "backup_raw": None,
                "_backup_idx": None,
            }
        )
        kept.append(m)
    markers[:] = kept


def _diff_docs(act: dict[str, Any], bak: dict[str, Any]) -> dict[str, Any]:
    act_keys = _section_keys(act)
    bak_keys = _section_keys(bak)
    downgrades = _overrule_downgrades(act, bak, act_keys, bak_keys)
    markers = _marker_alignment(act, bak, act_keys, bak_keys)
    _merge_commented_allow(act, bak, act_keys, bak_keys, downgrades, markers)
    return {
        "downgrades": downgrades,
        "markers": markers,
        "other_key_changes": _other_key_changes(act, bak, act_keys, bak_keys),
    }


def diff_against_backup(active_text: str, backup_text: str) -> dict[str, Any]:
    """Semantic CST diff of an NRMM-managed INI against its `.ini_managed_backup` text."""
    raw = _diff_docs(parse_ini_cst(active_text), parse_ini_cst(backup_text))
    return {
        "overrule_downgrades": _public(raw["downgrades"]),
        "error_markers": _public(raw["markers"]),
        "other_key_changes": raw["other_key_changes"],
        "polluted": bool(raw["downgrades"] or raw["markers"]),
    }


def _read(path: Path) -> str:
    return decode_text_lenient(path.read_bytes())[0]


def inspect_managed_ini(ini_path: str | Path, active_text: str | None = None) -> dict[str, Any]:
    """Locate the backup sibling and diff it; read-only."""
    p = Path(ini_path)
    backup = find_managed_backup(p)
    result: dict[str, Any] = {
        "ini_path": str(p),
        "nrmm_managed": is_nrmm_managed_path(p),
        "backup_path": str(backup) if backup else None,
        "backup_found": backup is not None,
    }
    if backup is None:
        result.update(
            {"overrule_downgrades": [], "error_markers": [], "other_key_changes": {}, "polluted": False}
        )
        return result
    text = active_text if active_text is not None else _read(p)
    result.update(diff_against_backup(text, _read(backup)))
    return result


# --------------------------------------------------------------------------- lint hook


def lint_against_managed_backup(
    ini_path: str | Path, file_rel: str, active_text: str | None = None
) -> list[dict[str, Any]]:
    """Diagnostics for `ini_lint_static`; empty when no `.ini_managed_backup` sibling exists."""
    info = inspect_managed_ini(ini_path, active_text)
    if not info["backup_found"]:
        return []
    backup_name = Path(info["backup_path"]).name
    diags: list[dict[str, Any]] = []
    for d in info["overrule_downgrades"]:
        if d["kind"] == "value_changed":
            msg = (
                f"[{d['section']}] allow_duplicate_hash = {d['active_value']} but {backup_name} "
                f"line {d['backup_line']} has `overrule` (NRMM rewrite downgrade)."
            )
        elif d["kind"] == "commented_out":
            msg = (
                f"[{d['section']}] `allow_duplicate_hash` is commented out by NRMM `;-;` on line "
                f"{d['active_line']} but {backup_name} line {d['backup_line']} has `overrule`."
            )
        elif d["kind"] == "key_missing":
            msg = (
                f"[{d['section']}] lost `allow_duplicate_hash = overrule` present in {backup_name} "
                f"line {d['backup_line']} (NRMM rewrite)."
            )
        else:
            msg = (
                f"Section [{d['section']}] with `allow_duplicate_hash = overrule` in {backup_name} "
                "is missing from the active INI; not auto-restorable."
            )
        diags.append(
            {
                "severity": "error",
                "rule_id": RULE_OVERRULE_DOWNGRADE,
                "file": file_rel,
                "line": d["active_line"],
                "message": msg + " Plan op `restore_nrmm_overrule`.",
            }
        )
    for m in info["error_markers"]:
        if m["alignment"] == "superseded_by_active_key":
            diags.append(
                {
                    "severity": "info",
                    "rule_id": RULE_ERROR_MARKER_VS_BACKUP,
                    "file": file_rel,
                    "line": m["line"],
                    "message": (
                        f"`;-;` line {m['line']} comments out a duplicate `allow_duplicate_hash`; "
                        "the section already has one, so it is left as a comment."
                    ),
                }
            )
            continue
        if m["restorable"]:
            msg = (
                f"`;-;` line {m['line']} replaces `{m['backup_raw']}` from {backup_name} "
                f"line {m['backup_line']} ({m['alignment']}); plan op `restore_nrmm_overrule`."
            )
            sev = "error"
        else:
            msg = (
                f"`;-;` line {m['line']} is not in {backup_name} and cannot be aligned "
                f"unambiguously ({m['alignment']}); review manually."
            )
            sev = "warning"
        diags.append(
            {
                "severity": sev,
                "rule_id": RULE_ERROR_MARKER_VS_BACKUP,
                "file": file_rel,
                "line": m["line"],
                "message": msg,
            }
        )
    return diags


# --------------------------------------------------------------------------- planner


def _restore_overrule_value(value: str) -> str:
    """Swap the value before any inline `;` comment for `overrule`, keeping the comment."""
    idx = value.find(";")
    if idx < 0:
        return "overrule"
    before = value[:idx]
    ws = before[len(before.rstrip(" \t")) :] or " "
    return "overrule" + ws + value[idx:]


def plan_restore_nrmm_overrule(
    active_text: str,
    ini_path: str | Path,
    *,
    backup_text: str | None = None,
    mod_root: str | Path | None = None,
) -> dict[str, Any]:
    """Dry-run planner for patch op `restore_nrmm_overrule`.

    Returns ``new_text`` (lossless CST line edits on ``active_text``), ``description``
    (None when nothing changes), ``requires_human_confirm`` (True for `_MANAGED_` paths),
    ``notes`` (for PatchPlan.unknowns), ``extra_preconditions`` (backup sha relative to
    ``mod_root`` so tx rejects a plan whose backup changed) and a ``report``.
    Re-running on its own output is a no-op.
    """
    p = Path(ini_path)
    managed = is_nrmm_managed_path(p)
    backup_path = find_managed_backup(p) if backup_text is None else None
    out: dict[str, Any] = {
        "new_text": active_text,
        "description": None,
        "changed": False,
        "requires_human_confirm": managed,
        "notes": [REPOLLUTE_NOTE] if managed else [],
        "extra_preconditions": {},
        "report": {},
    }
    if backup_text is None:
        if backup_path is None:
            out["notes"].append(f"No `{p.name}{BACKUP_SUFFIX}` sibling found; nothing to restore from.")
            return out
        backup_bytes = backup_path.read_bytes()
        backup_text = decode_text_lenient(backup_bytes)[0]
        if mod_root is not None:
            try:
                rel = backup_path.resolve().relative_to(Path(mod_root).resolve()).as_posix()
                out["extra_preconditions"][rel] = hashlib.sha256(backup_bytes).hexdigest()
            except ValueError:
                pass

    act = parse_ini_cst(active_text)
    bak = parse_ini_cst(backup_text)
    raw = _diff_docs(act, bak)
    lines = act["lines"]
    raw_out = [ln["raw"] for ln in lines]
    restored_values = inserted_keys = uncommented_keys = restored_markers = 0

    for d in raw["downgrades"]:
        if d["kind"] == "value_changed":
            ln = lines[d["_active_idx"]]
            raw_out[d["_active_idx"]] = rebuild_kv_line(
                ln, new_value=_restore_overrule_value(ln["value"])
            )
            restored_values += 1
        elif d["kind"] == "key_missing":
            a_idx = d["_insert_after_line"] - 1
            anchor = lines[a_idx]
            b_ln = bak["lines"][d["_backup_idx"]]
            eol = anchor.get("eol") or _split_eol(raw_out[a_idx])[1] or "\n"
            if not raw_out[a_idx].endswith(("\n", "\r")):
                raw_out[a_idx] += eol
            indent = anchor.get("indent", "") if anchor["kind"] == "key_value" else b_ln.get("indent", "")
            sep = b_ln.get("sep") or " = "
            raw_out[a_idx] += f"{indent}{_ALLOW_KEY}{sep}overrule{eol}"
            inserted_keys += 1
        elif d["kind"] == "commented_out":
            # un-comment the `;-;` line in place: keep its leading whitespace, the payload's
            # own key/separator/inline comment, and the line's EOL; only the value changes.
            a_idx = d["_active_idx"]
            body, a_eol = _split_eol(lines[a_idx]["raw"])
            lead = body[: len(body) - len(body.lstrip(" \t"))]
            kv = d["_payload"]
            raw_out[a_idx] = lead + rebuild_kv_line(
                kv, new_value=_restore_overrule_value(kv["value"])
            ) + a_eol
            uncommented_keys += 1

    for m in raw["markers"]:
        if m["_backup_idx"] is None:
            continue
        a_idx = m["_active_idx"]
        b_body, _ = _split_eol(bak["lines"][m["_backup_idx"]]["raw"])
        _, a_eol = _split_eol(lines[a_idx]["raw"])
        raw_out[a_idx] = b_body + a_eol
        restored_markers += 1

    new_text = render_cst_raw_lines(act, raw_out)
    if new_text != active_text:
        parts = []
        if restored_values:
            parts.append(f"restored {restored_values} allow_duplicate_hash value(s) to overrule")
        if inserted_keys:
            parts.append(f"re-inserted {inserted_keys} missing allow_duplicate_hash = overrule")
        if uncommented_keys:
            parts.append(f"un-commented {uncommented_keys} `;-;` allow_duplicate_hash line(s) as overrule")
        if restored_markers:
            parts.append(f"replaced {restored_markers} `;-;` line(s) with the backup line")
        out["new_text"] = new_text
        out["changed"] = True
        out["description"] = "NRMM pollution restore from managed backup: " + "; ".join(parts)
    skipped_markers = [m for m in raw["markers"] if m["_backup_idx"] is None]
    if skipped_markers:
        out["notes"].append(
            f"{len(skipped_markers)} `;-;` line(s) left untouched: no unambiguous backup alignment."
        )
    if any(d["kind"] == "section_missing" for d in raw["downgrades"]):
        out["notes"].append("Some overrule sections from the backup are missing entirely; not restored.")
    out["report"] = {
        "restored_overrule_values": restored_values,
        "inserted_overrule_keys": inserted_keys,
        "uncommented_overrule_keys": uncommented_keys,
        "restored_marker_lines": restored_markers,
        "skipped_marker_lines": len(skipped_markers),
        "overrule_downgrades": _public(raw["downgrades"]),
        "error_markers": _public(raw["markers"]),
        "other_key_changes": raw["other_key_changes"],
    }
    return out


def nrmm_idempotency_suffix(
    operations: list[str], active_sha256: str, ini_path: str | Path | None = None
) -> str:
    """Extra idempotency-key part for plans containing `restore_nrmm_overrule`.

    NRMM can re-pollute the same INI after a later manage operation, often to the very same
    bytes, so the pre-patch sha alone would make the tx ledger reject the second, legitimate
    restore as `already_applied`. The active file's mtime (changed by every NRMM rewrite) is
    folded in as well. A replay of an already applied plan is still stopped by its
    precondition sha.
    """
    if OP_NAME not in operations:
        return ""
    stamp = ""
    if ini_path is not None:
        try:
            stamp = f".{Path(ini_path).stat().st_mtime_ns}"
        except OSError:
            stamp = ""
    return f":nrmm{active_sha256[:12]}{stamp}"

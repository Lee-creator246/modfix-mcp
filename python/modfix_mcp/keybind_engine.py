"""Pure-MIT 3DMigoto/XXMI/NRMM Keybind Audit & Lossless CST Adaptation Engine."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .cst_engine import rebuild_kv_line, render_cst_raw_lines
from .native_bridge import parse_ini_cst
from .text_codec import read_text_lenient

# Raw punctuation tokens that break NRMM / 3DMigoto locale handling -> canonical VK_* names
PUNCT_TO_VK: dict[str, str] = {
    ";": "VK_OEM_1",
    "/": "VK_OEM_2",
    "`": "VK_OEM_3",
    "[": "VK_OEM_4",
    "\\": "VK_OEM_5",
    "]": "VK_OEM_6",
    "'": "VK_OEM_7",
    ",": "VK_OEM_COMMA",
    ".": "VK_OEM_PERIOD",
    "-": "VK_OEM_MINUS",
    "=": "VK_OEM_PLUS",
}

_NUMPAD_SINGLE_RE = re.compile(r"^(?:numpad|num|np)([0-9])$", re.IGNORECASE)

_MOD_CANONICAL: dict[str, str] = {
    "CTRL": "CTRL",
    "LCTRL": "CTRL",
    "RCTRL": "CTRL",
    "CONTROL": "CTRL",
    "VK_CONTROL": "CTRL",
    "VK_LCONTROL": "CTRL",
    "VK_RCONTROL": "CTRL",
    "ALT": "ALT",
    "LALT": "ALT",
    "RALT": "ALT",
    "MENU": "ALT",
    "VK_MENU": "ALT",
    "VK_LMENU": "ALT",
    "VK_RMENU": "ALT",
    "SHIFT": "SHIFT",
    "LSHIFT": "SHIFT",
    "RSHIFT": "SHIFT",
    "VK_SHIFT": "SHIFT",
    "VK_LSHIFT": "SHIFT",
    "VK_RSHIFT": "SHIFT",
    "WIN": "WIN",
    "LWIN": "WIN",
    "RWIN": "WIN",
    "VK_LWIN": "WIN",
    "VK_RWIN": "WIN",
}

_NEG_GUARDS: set[str] = {
    "NO_CTRL",
    "NO_ALT",
    "NO_SHIFT",
    "NO_WIN",
    "NO_MODIFIERS",
}

_KEY_ALIAS_TO_CANON: dict[str, str] = {
    "VK_SPACE": "SPACE",
    "SPACE": "SPACE",
    "VK_HOME": "HOME",
    "HOME": "HOME",
    "VK_END": "END",
    "END": "END",
    "VK_PRIOR": "PRIOR",
    "PRIOR": "PRIOR",
    "PGUP": "PRIOR",
    "PAGEUP": "PRIOR",
    "VK_NEXT": "NEXT",
    "NEXT": "NEXT",
    "PGDN": "NEXT",
    "PAGEDOWN": "NEXT",
    "VK_DELETE": "DELETE",
    "DELETE": "DELETE",
    "DEL": "DELETE",
    "VK_INSERT": "INSERT",
    "INSERT": "INSERT",
    "INS": "INSERT",
    "VK_ESCAPE": "ESCAPE",
    "ESCAPE": "ESCAPE",
    "ESC": "ESCAPE",
    "VK_RETURN": "RETURN",
    "RETURN": "RETURN",
    "ENTER": "RETURN",
    "VK_BACK": "BACK",
    "BACK": "BACK",
    "BACKSPACE": "BACK",
    "VK_TAB": "TAB",
    "TAB": "TAB",
    "VK_UP": "UP",
    "UP": "UP",
    "VK_DOWN": "DOWN",
    "DOWN": "DOWN",
    "VK_LEFT": "LEFT",
    "LEFT": "LEFT",
    "VK_RIGHT": "RIGHT",
    "RIGHT": "RIGHT",
    "VK_OEM_1": "VK_OEM_1",
    "VK_OEM_2": "VK_OEM_2",
    "VK_OEM_3": "VK_OEM_3",
    "VK_OEM_4": "VK_OEM_4",
    "VK_OEM_5": "VK_OEM_5",
    "VK_OEM_6": "VK_OEM_6",
    "VK_OEM_7": "VK_OEM_7",
    "VK_OEM_COMMA": "VK_OEM_COMMA",
    "VK_OEM_PERIOD": "VK_OEM_PERIOD",
    "VK_OEM_MINUS": "VK_OEM_MINUS",
    "VK_OEM_PLUS": "VK_OEM_PLUS",
}

_MOUSE_KEYS: set[str] = {
    "LBUTTON",
    "RBUTTON",
    "MBUTTON",
    "XBUTTON1",
    "XBUTTON2",
    "VK_LBUTTON",
    "VK_RBUTTON",
    "VK_MBUTTON",
    "VK_XBUTTON1",
    "VK_XBUTTON2",
}

_MOD_ORDER: tuple[str, ...] = ("CTRL", "ALT", "SHIFT", "WIN")


def _split_value_and_comment(raw_val: str) -> tuple[str, str]:
    """Split value into (binding_part, trailing_inline_comment) preserving `;` if it is the key itself."""
    stripped = raw_val.strip()
    if not stripped:
        return "", ""
    # Careful: `key = ;` or `key = no_modifiers ;` uses `;` as the semicolon key, not a comment!
    if stripped == ";" or stripped.endswith((" ;", "\t;")):
        return stripped, ""
    # If there is a `;` followed by text (space or comment words) AFTER a key token, split comment.
    tokens = stripped.split()
    out_tokens: list[str] = []
    for idx, tok in enumerate(tokens):
        if tok.startswith(";") and len(tok) > 1:
            # Inline comment like `; toggle hat`
            pos = raw_val.find(tok)
            return raw_val[:pos].rstrip(), raw_val[pos:]
        if tok == ";" and idx > 0 and idx < len(tokens) - 1:
            # `;` followed by more words -> comment (e.g. `k ; toggle hat`)
            pos = raw_val.find(";", sum(len(t) for t in out_tokens))
            return raw_val[:pos].rstrip(), raw_val[pos:]
        out_tokens.append(tok)
    return stripped, ""


def parse_key_binding(raw_val: str) -> dict[str, Any]:
    """Parse a 3DMigoto key/back value into canonical chord + VK-normalized representation."""
    binding_part, trailing_comment = _split_value_and_comment(raw_val)
    if not binding_part:
        return {
            "raw_binding": "",
            "trailing_comment": trailing_comment,
            "canonical": "",
            "modifiers": [],
            "neg_guards": [],
            "main_key": "",
            "needs_vk_norm": False,
            "normalized_value": raw_val.strip(),
            "is_mouse_or_gamepad": False,
        }

    # Expand `CTRL+0` style tokens (only when `+` joins non-empty parts)
    raw_tokens: list[str] = []
    for piece in binding_part.split():
        if "+" in piece and len(piece) > 1 and not piece.startswith("+") and not piece.endswith("+"):
            raw_tokens.extend(p for p in piece.split("+") if p)
        else:
            raw_tokens.append(piece)

    # Collapse two-token `Num 0`..`Num 9` -> `VK_NUMPAD0`..`VK_NUMPAD9`
    norm_tokens: list[str] = []
    needs_vk_norm = False
    i = 0
    while i < len(raw_tokens):
        tok = raw_tokens[i]
        tok_up = tok.upper()
        if tok_up in ("NUM", "NUMPAD") and i + 1 < len(raw_tokens) and raw_tokens[i + 1].isdigit() and len(raw_tokens[i + 1]) == 1:
            norm_tokens.append(f"VK_NUMPAD{raw_tokens[i + 1]}")
            needs_vk_norm = True
            i += 2
            continue
        m_np = _NUMPAD_SINGLE_RE.match(tok)
        if m_np:
            norm_tokens.append(f"VK_NUMPAD{m_np.group(1)}")
            needs_vk_norm = True
            i += 1
            continue
        if tok in PUNCT_TO_VK:
            norm_tokens.append(PUNCT_TO_VK[tok])
            needs_vk_norm = True
            i += 1
            continue
        norm_tokens.append(tok)
        i += 1

    mods: list[str] = []
    neg_guards: list[str] = []
    main_keys: list[str] = []

    for tok in norm_tokens:
        up = tok.upper()
        if up in _NEG_GUARDS:
            neg_guards.append(up)
        elif up in _MOD_CANONICAL:
            cmod = _MOD_CANONICAL[up]
            if cmod not in mods:
                mods.append(cmod)
        else:
            main_keys.append(tok)

    main_raw = main_keys[-1] if main_keys else ""
    main_up = main_raw.upper()
    if main_up in _KEY_ALIAS_TO_CANON:
        main_canon = _KEY_ALIAS_TO_CANON[main_up]
    elif main_up.startswith("VK_F") and main_up[4:].isdigit():
        main_canon = main_up[3:]
    elif main_up.startswith("VK_NUMPAD") and main_up[9:].isdigit():
        main_canon = main_up
    elif len(main_up) == 1 and main_up in PUNCT_TO_VK:
        main_canon = PUNCT_TO_VK[main_up]
    else:
        main_canon = main_up

    ordered_mods = [m for m in _MOD_ORDER if m in mods]
    canonical = "+".join([*ordered_mods, main_canon]) if main_canon else "+".join(ordered_mods)
    is_mouse_or_gamepad = main_canon in _MOUSE_KEYS or main_canon.startswith("XB_")

    norm_binding = " ".join(norm_tokens)
    normalized_value = f"{norm_binding} {trailing_comment}".rstrip() if trailing_comment else norm_binding

    return {
        "raw_binding": binding_part,
        "trailing_comment": trailing_comment,
        "canonical": canonical,
        "modifiers": ordered_mods,
        "neg_guards": neg_guards,
        "main_key": main_canon,
        "needs_vk_norm": needs_vk_norm,
        "normalized_value": normalized_value,
        "is_mouse_or_gamepad": is_mouse_or_gamepad,
    }


def format_canonical_to_ini_key(canonical: str) -> str:
    """Convert canonical chord like `ALT+7` or `CTRL+ALT+VK_OEM_6` to clean 3DMigoto key syntax."""
    parts = [p.strip().upper() for p in canonical.split("+") if p.strip()]
    if not parts:
        return ""
    mods = [p for p in parts[:-1] if p in _MOD_ORDER]
    key = parts[-1]
    tokens: list[str] = []
    if not mods:
        tokens.append("no_modifiers")
    else:
        for m in ("CTRL", "ALT", "SHIFT"):
            if m not in mods:
                tokens.append(f"no_{m.lower()}")
        for m in _MOD_ORDER:
            if m in mods:
                tokens.append(m.lower())
    tokens.append(key)
    return " ".join(tokens)


def load_reserved_keybinds(
    rules_root: Path,
    game_id: str,
    custom_profile_path: str | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Load merged (reserved_chord_to_reason, safe_replacement_pool) from declarative JSON."""
    reserved: dict[str, str] = {}
    safe_pool: list[str] = []

    def _ingest(p: Path) -> None:
        data = json.loads(p.read_text(encoding="utf-8"))
        for k, reason in (data.get("common") or {}).items():
            canon = parse_key_binding(str(k))["canonical"]
            if canon:
                reserved[canon] = str(reason)
        game_map = (data.get("games") or {}).get(game_id.lower()) or {}
        for k, reason in game_map.items():
            canon = parse_key_binding(str(k))["canonical"]
            if canon:
                reserved[canon] = str(reason)
        if isinstance(data.get("safe_replacement_pool"), list) and data["safe_replacement_pool"]:
            safe_pool.clear()
            for item in data["safe_replacement_pool"]:
                c = parse_key_binding(str(item))["canonical"]
                if c:
                    safe_pool.append(c)

    default_p = rules_root / "keybinds" / "default_reserved.json"
    if default_p.exists():
        _ingest(default_p)

    if custom_profile_path:
        cp = Path(custom_profile_path)
        if not cp.exists():
            raise FileNotFoundError(f"Reserved keybind profile not found: {custom_profile_path}")
        _ingest(cp)

    if not safe_pool:
        safe_pool = [f"ALT+{d}" for d in ("6", "7", "8", "9", "0")] + [
            f"CTRL+ALT+{d}" for d in ("6", "7", "8", "9", "0")
        ]
    return reserved, safe_pool


def _normalize_condition(cond: str | None) -> str:
    if not cond:
        return ""
    nc = cond.split(";", 1)[0].strip().lower()
    return re.sub(r"\s+", " ", nc)


def suggest_safe_chord(
    preferred_main_key: str,
    used_chords: set[str],
    reserved_map: dict[str, str],
    safe_pool: list[str],
) -> tuple[str, str]:
    """Return (canonical_chord, ini_key_string) avoiding both reserved global hotkeys and already-used chords."""
    candidates: list[str] = []
    mk = preferred_main_key.upper()
    if mk and mk not in _MOUSE_KEYS and not mk.startswith("XB_") and mk not in ("W", "A", "S", "D"):
        candidates.extend([f"ALT+{mk}", f"CTRL+ALT+{mk}"])
    candidates.extend(safe_pool)
    for cand in candidates:
        if cand not in reserved_map and cand not in used_chords:
            used_chords.add(cand)
            return cand, format_canonical_to_ini_key(cand)
    # Guaranteed fallback
    for n in range(1, 13):
        cand = f"CTRL+ALT+F{n}"
        if cand not in reserved_map and cand not in used_chords:
            used_chords.add(cand)
            return cand, format_canonical_to_ini_key(cand)
    return "CTRL+ALT+F12", format_canonical_to_ini_key("CTRL+ALT+F12")


def _extract_doc_key_sections(doc: dict[str, Any], rel_file: str) -> list[dict[str, Any]]:
    lines = doc.get("lines", [])
    sections_out: list[dict[str, Any]] = []
    for sec in doc.get("sections", []):
        if sec.get("is_raw_shader_regex") or sec.get("kind") != "key":
            continue
        s_idx = sec["start_line"] - 1
        e_idx = sec["end_line"]
        bindings: list[dict[str, Any]] = []
        key_type: str | None = None
        condition_raw: str | None = None
        vars_changed: list[str] = []
        runs: list[str] = []

        for ln in lines[s_idx:e_idx]:
            if ln["kind"] != "key_value":
                continue
            k = ln["key"]
            k_low = k.lower()
            v = ln["value"]
            if k_low in ("key", "back"):
                parsed = parse_key_binding(v)
                bindings.append(
                    {
                        "field": k_low,
                        "line": ln["line_no"],
                        "raw_value": v,
                        **parsed,
                    }
                )
            elif k_low == "type":
                key_type = v.split(";", 1)[0].strip().lower()
            elif k_low == "condition":
                condition_raw = v.strip()
            elif k_low in ("run", "post run", "pre run"):
                runs.append(v.split(";", 1)[0].strip())
            elif k.startswith("$") and k not in vars_changed:
                vars_changed.append(k)

        cond_norm = _normalize_condition(condition_raw)
        is_mouse_or_gp = bool(bindings) and all(b["is_mouse_or_gamepad"] for b in bindings)
        sections_out.append(
            {
                "file": rel_file,
                "section": sec["name"],
                "line": sec["start_line"],
                "type": key_type,
                "condition": condition_raw,
                "condition_norm": cond_norm,
                "has_active_guard": ("$active" in cond_norm or "$managed_slot_id" in cond_norm),
                "bindings": bindings,
                "vars": vars_changed,
                "runs": runs,
                "is_mouse_or_gamepad": is_mouse_or_gp,
            }
        )
    return sections_out


def audit_key_sections(
    key_sections: list[dict[str, Any]],
    game_id: str,
    rules_root: Path,
    *,
    reserved_profile_path: str | None = None,
) -> dict[str, Any]:
    """Audit extracted [Key*] sections for VK punctuation/numpad, global collisions, in-mod duplicates, and missing keys."""
    reserved_map, safe_pool = load_reserved_keybinds(
        rules_root, game_id, custom_profile_path=reserved_profile_path
    )
    used_chords: set[str] = {
        b["canonical"]
        for ks in key_sections
        for b in ks["bindings"]
        if b["canonical"]
    }

    diags: list[dict[str, Any]] = []
    # Map (canonical) -> list of (section_name, file, condition_norm, line)
    seen_chords: dict[str, list[tuple[str, str, str, int]]] = {}

    for ks in key_sections:
        sec_name = ks["section"]
        rel_file = ks["file"]
        cond_norm = ks["condition_norm"]

        if not ks["bindings"] and (ks["type"] or ks["vars"] or ks["runs"]):
            diags.append(
                {
                    "severity": "warning",
                    "rule_id": "KEY_MISSING_BINDING",
                    "file": rel_file,
                    "section": sec_name,
                    "line": ks["line"],
                    "message": f"Section [{sec_name}] declares key action (type={ks['type']}, vars={ks['vars']}) without any `key =` or `back =` binding.",
                }
            )
            continue

        for b in ks["bindings"]:
            canon = b["canonical"]
            if b["needs_vk_norm"]:
                diags.append(
                    {
                        "severity": "warning",
                        "rule_id": "KEY_PUNCT_OR_NUMPAD_VK",
                        "file": rel_file,
                        "section": sec_name,
                        "field": b["field"],
                        "line": b["line"],
                        "current_value": b["raw_value"].strip(),
                        "normalized_value": b["normalized_value"],
                        "message": (
                            f"[{sec_name}] {b['field']} `{b['raw_value'].strip()}` uses raw punctuation/numpad syntax; "
                            f"normalize to `{b['normalized_value']}` for NRMM/locale compatibility."
                        ),
                    }
                )

            if not canon or b["is_mouse_or_gamepad"]:
                continue

            if canon in reserved_map:
                sug_canon, sug_ini = suggest_safe_chord(
                    b["main_key"], used_chords, reserved_map, safe_pool
                )
                diags.append(
                    {
                        "severity": "warning",
                        "rule_id": "KEY_GLOBAL_CONFLICT",
                        "file": rel_file,
                        "section": sec_name,
                        "field": b["field"],
                        "line": b["line"],
                        "canonical_chord": canon,
                        "reserved_reason": reserved_map[canon],
                        "suggested_canonical": sug_canon,
                        "suggested_key": sug_ini,
                        "message": (
                            f"[{sec_name}] {b['field']} `{canon}` conflicts with reserved global hotkey "
                            f"({reserved_map[canon]}); suggest remapping to `{sug_ini}` ({sug_canon})."
                        ),
                    }
                )

            prev_list = seen_chords.setdefault(canon, [])
            dup_hit = next(
                (
                    p
                    for p in prev_list
                    if p[0] != sec_name
                    and (not cond_norm or not p[2] or cond_norm == p[2])
                ),
                None,
            )
            if dup_hit is not None:
                sug_canon, sug_ini = suggest_safe_chord(
                    b["main_key"], used_chords, reserved_map, safe_pool
                )
                diags.append(
                    {
                        "severity": "warning",
                        "rule_id": "KEY_DUP_IN_MOD",
                        "file": rel_file,
                        "section": sec_name,
                        "field": b["field"],
                        "line": b["line"],
                        "canonical_chord": canon,
                        "conflicts_with_section": dup_hit[0],
                        "conflicts_with_file": dup_hit[1],
                        "suggested_canonical": sug_canon,
                        "suggested_key": sug_ini,
                        "message": (
                            f"[{sec_name}] {b['field']} `{canon}` duplicates [{dup_hit[0]}] "
                            f"under overlapping condition; suggest remapping to `{sug_ini}` ({sug_canon})."
                        ),
                    }
                )
            prev_list.append((sec_name, rel_file, cond_norm, b["line"]))

    return {
        "game_id": game_id,
        "keybind_count": len(key_sections),
        "diagnostic_count": len(diags),
        "keybinds": key_sections,
        "diagnostics": diags,
    }


def audit_doc_keybinds(
    doc: dict[str, Any],
    rel_file: str,
    game_id: str,
    rules_root: Path,
    *,
    reserved_profile_path: str | None = None,
) -> dict[str, Any]:
    return audit_key_sections(
        _extract_doc_key_sections(doc, rel_file),
        game_id=game_id,
        rules_root=rules_root,
        reserved_profile_path=reserved_profile_path,
    )


def audit_mod_keybinds(
    mod_root: Path,
    game_id: str,
    rules_root: Path,
    ignored_markers: list[str],
    *,
    reserved_profile_path: str | None = None,
) -> dict[str, Any]:
    all_sections: list[dict[str, Any]] = []
    for p in sorted(mod_root.rglob("*.ini")):
        rel_parts = p.relative_to(mod_root).parts
        rel_posix = p.relative_to(mod_root).as_posix()
        if any(part.upper().startswith("DISABLED") for part in rel_parts):
            continue
        if any(m.lower() in rel_posix.lower() for m in ignored_markers):
            continue
        try:
            txt = read_text_lenient(p)
        except OSError:
            continue
        doc = parse_ini_cst(txt)
        all_sections.extend(_extract_doc_key_sections(doc, rel_posix))
    res = audit_key_sections(
        all_sections,
        game_id=game_id,
        rules_root=rules_root,
        reserved_profile_path=reserved_profile_path,
    )
    res["mod_root"] = str(mod_root.resolve())
    return res


def rewrite_doc_normalize_keybinds_vk(doc: dict[str, Any]) -> tuple[str, str | None]:
    """Lossless CST rewrite: convert raw punctuation/numpad key/back values inside [Key*] sections to VK_*."""
    lines = doc["lines"]
    raw_out = [ln["raw"] for ln in lines]
    fixed = 0
    for sec in doc.get("sections", []):
        if sec.get("is_raw_shader_regex") or sec.get("kind") != "key":
            continue
        for i in range(sec["start_line"] - 1, sec["end_line"]):
            ln = lines[i]
            if ln["kind"] != "key_value":
                continue
            if ln["key"].lower() not in ("key", "back"):
                continue
            parsed = parse_key_binding(ln["value"])
            if parsed["needs_vk_norm"] and parsed["normalized_value"] != ln["value"].strip():
                raw_out[i] = rebuild_kv_line(ln, new_value=parsed["normalized_value"])
                fixed += 1
    new_text = render_cst_raw_lines(doc, raw_out)
    desc = f"Normalized {fixed} punctuation/numpad keybind(s) to VK_* via lossless CST" if fixed else None
    return new_text, desc


def rewrite_doc_remap_keybinds(
    doc: dict[str, Any],
    *,
    game_id: str,
    rules_root: Path,
    keybind_map: dict[str, str] | None = None,
    reserved_profile_path: str | None = None,
) -> tuple[str, str | None]:
    """Lossless CST rewrite: apply explicit keybind_map or auto-remap global/in-mod keybind conflicts."""
    lines = doc["lines"]
    raw_out = [ln["raw"] for ln in lines]
    remapped = 0

    if keybind_map:
        norm_map = {k.strip().lower(): v.strip() for k, v in keybind_map.items() if k.strip() and v.strip()}
        for sec in doc.get("sections", []):
            if sec.get("is_raw_shader_regex") or sec.get("kind") != "key":
                continue
            sec_low = sec["name"].lower()
            if sec_low not in norm_map:
                continue
            target_raw = norm_map[sec_low]
            # Convert canonical chord like `ALT+7` if `+` syntax was passed; keep raw 3DMigoto syntax verbatim
            if "+" in target_raw and " " not in target_raw:
                target_val = format_canonical_to_ini_key(parse_key_binding(target_raw)["canonical"])
            else:
                parsed_t = parse_key_binding(target_raw)
                target_val = parsed_t["normalized_value"] if parsed_t["needs_vk_norm"] else target_raw
            for i in range(sec["start_line"] - 1, sec["end_line"]):
                ln = lines[i]
                if ln["kind"] == "key_value" and ln["key"].lower() == "key":
                    if ln["value"].strip() != target_val:
                        raw_out[i] = rebuild_kv_line(ln, new_value=target_val)
                        remapped += 1
                    break
    else:
        audit = audit_doc_keybinds(
            doc,
            rel_file="",
            game_id=game_id,
            rules_root=rules_root,
            reserved_profile_path=reserved_profile_path,
        )
        # Map line_no -> suggested_key (first suggestion wins per line)
        line_remap: dict[int, str] = {}
        for d in audit["diagnostics"]:
            if d["rule_id"] in ("KEY_GLOBAL_CONFLICT", "KEY_DUP_IN_MOD") and d.get("suggested_key"):
                line_remap.setdefault(int(d["line"]), str(d["suggested_key"]))
        for line_no, new_key_val in line_remap.items():
            idx = line_no - 1
            if 0 <= idx < len(lines) and lines[idx]["kind"] == "key_value":
                _, comment = _split_value_and_comment(lines[idx]["value"])
                final_val = f"{new_key_val} {comment}".rstrip() if comment else new_key_val
                if lines[idx]["value"].strip() != final_val:
                    raw_out[idx] = rebuild_kv_line(lines[idx], new_value=final_val)
                    remapped += 1

    new_text = render_cst_raw_lines(doc, raw_out)
    desc = f"Remapped {remapped} conflicting/requested keybind(s) via lossless CST" if remapped else None
    return new_text, desc

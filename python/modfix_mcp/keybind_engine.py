"""Pure-MIT 3DMigoto/XXMI/NRMM Keybind Audit & Lossless CST Adaptation Engine."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from typing import Any

from .cst_engine import rebuild_kv_line, render_cst_raw_lines
from .keybind_policy import (
    REMAPPABLE_RULE_IDS,
    UNVERIFIED_REMAP_REASON,
    KeybindPolicy,
    base_key,
    category_hint_key,
    classify_redlines,
    is_mouse_key,
    load_keybind_policy,
    suggest_from_policy,
)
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


def _replace_binding_keep_comment(old_value: str, new_binding: str) -> str:
    """Swap the binding part of a key/back value, keeping its trailing inline comment and the gap before it."""
    _, comment = _split_value_and_comment(old_value)
    if not comment:
        return new_binding
    head = old_value[: len(old_value) - len(comment)] if old_value.endswith(comment) else old_value
    gap = head[len(head.rstrip()) :] or " "
    return f"{new_binding}{gap}{comment}"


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
            "normalized_binding": "",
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
        # `VK_A` / `vk_5` are the same physical key as `A` / `5`: fold them so reserved
        # matching, in-mod duplicates and pool occupancy compare like with like.
        main_canon = base_key(main_up)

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
        "normalized_binding": norm_binding,
        "normalized_value": normalized_value,
        "is_mouse_or_gamepad": is_mouse_or_gamepad,
    }


_CANON_TO_INI_KEY: dict[str, str] = {
    "UP": "VK_UP",
    "DOWN": "VK_DOWN",
    "LEFT": "VK_LEFT",
    "RIGHT": "VK_RIGHT",
    "SPACE": "VK_SPACE",
    "HOME": "VK_HOME",
    "END": "VK_END",
    "PRIOR": "VK_PRIOR",
    "NEXT": "VK_NEXT",
    "DELETE": "VK_DELETE",
    "INSERT": "VK_INSERT",
    "ESCAPE": "VK_ESCAPE",
    "RETURN": "VK_RETURN",
    "BACK": "VK_BACK",
    "TAB": "VK_TAB",
}


def format_canonical_to_ini_key(canonical: str) -> str:
    """Convert a canonical chord to explicit 3DMigoto syntax.

    ``UP`` -> ``no_modifiers VK_UP``; ``CTRL+VK_OEM_4`` -> ``ctrl no_alt no_shift VK_OEM_4``.
    Held modifiers come first, then a ``no_*`` guard for every modifier that is not held, so
    the binding cannot fire while Alt (cursor unlock) or Shift (IME) is held.
    """
    parts = [p.strip().upper() for p in canonical.split("+") if p.strip()]
    if not parts:
        return ""
    mods = [p for p in parts[:-1] if p in _MOD_ORDER]
    key = parts[-1]
    if key.startswith("F") and key[1:].isdigit():
        key_tok = f"VK_{key}"
    else:
        key_tok = _CANON_TO_INI_KEY.get(key, key)
    tokens: list[str] = []
    if not mods:
        tokens.append("no_modifiers")
    else:
        tokens.extend(m.lower() for m in _MOD_ORDER if m in mods)
        tokens.extend(f"no_{m.lower()}" for m in ("CTRL", "ALT", "SHIFT") if m not in mods)
    tokens.append(key_tok)
    return " ".join(tokens)


def _canonical_of(s: str) -> str:
    return str(parse_key_binding(s)["canonical"])


def load_policy(
    rules_root: Path,
    game_id: str,
    custom_profile_path: str | None = None,
) -> KeybindPolicy:
    """Load the merged red-line policy, reserved chords and four-layer pool."""
    return load_keybind_policy(
        rules_root, game_id, custom_profile_path, canonicalize=_canonical_of
    )


def load_reserved_keybinds(
    rules_root: Path,
    game_id: str,
    custom_profile_path: str | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Load merged (reserved_chord_to_reason, safe_replacement_pool) from declarative JSON.

    The pool never contains red-line chords (Alt, Ctrl+Alt, Shift, F-keys, game keys,
    gamepad), even when a legacy/custom profile lists them.
    """
    pol = load_policy(rules_root, game_id, custom_profile_path)
    return dict(pol.reserved), list(pol.pool)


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
    *,
    policy: KeybindPolicy | None = None,
    hint_key: str = "",
    mod_key_count: int = 0,
) -> tuple[str, str]:
    """Return (canonical_chord, ini_key_string) that is red-line free, unreserved and unused.

    Returns ``("", "")`` when no safe chord is left; the binding then needs manual review.
    """
    if policy is None:
        # Legacy call shape: build a policy from the built-in red lines + given reserved/pool.
        policy = load_keybind_policy(Path("/nonexistent"), "generic", canonicalize=_canonical_of)
        policy.reserved = dict(reserved_map)
        policy.pool = [
            c for c in safe_pool if c and c not in reserved_map and not classify_redlines(c, policy)
        ] or policy.pool
    elif reserved_map is not policy.reserved or safe_pool is not policy.pool:
        merged = {**policy.reserved, **reserved_map}
        policy = replace(
            policy,
            reserved=merged,
            pool=[c for c in safe_pool if c and not classify_redlines(c, policy)] or policy.pool,
        )
    cand = suggest_from_policy(
        preferred_main_key,
        used_chords,
        policy,
        hint_key=hint_key,
        mod_key_count=mod_key_count,
    )
    if not cand:
        return "", ""
    return cand, format_canonical_to_ini_key(cand)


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


def _binding_suggester(
    key_sections: list[dict[str, Any]],
    policy: KeybindPolicy,
) -> tuple[Any, set[str]]:
    used_chords: set[str] = {
        b["canonical"] for ks in key_sections for b in ks["bindings"] if b["canonical"]
    }
    mod_key_count = sum(1 for ks in key_sections if ks["bindings"])
    cache: dict[tuple[str, int, str], tuple[str, str, str]] = {}

    def suggest(ks: dict[str, Any], b: dict[str, Any]) -> tuple[str, str, str]:
        ck = (ks["file"], int(b["line"]), b["field"])
        if ck not in cache:
            hint = category_hint_key(ks["section"], ks.get("vars"), policy)
            sug_canon, sug_ini = suggest_safe_chord(
                b["main_key"],
                used_chords,
                policy.reserved,
                policy.pool,
                policy=policy,
                hint_key=hint,
                mod_key_count=mod_key_count,
            )
            cache[ck] = (sug_canon, sug_ini, hint)
        return cache[ck]

    return suggest, used_chords


def _suggestion_fields(sug: tuple[str, str, str]) -> dict[str, Any]:
    sug_canon, sug_ini, hint = sug
    out: dict[str, Any] = {"suggested_canonical": sug_canon, "suggested_key": sug_ini}
    if hint:
        out["category_hint_key"] = hint
    if not sug_canon:
        out["manual_review"] = "no red-line-free chord left in the four-layer pool"
    return out


def _sugg_text(sug: tuple[str, str, str]) -> str:
    return f"suggest remapping to `{sug[1]}` ({sug[0]})" if sug[0] else "no safe chord left; remap manually"


def audit_key_sections(
    key_sections: list[dict[str, Any]],
    game_id: str,
    rules_root: Path,
    *,
    reserved_profile_path: str | None = None,
) -> dict[str, Any]:
    """Audit extracted [Key*] sections.

    Flags raw punctuation/numpad syntax, red-line chords (any Alt, Ctrl+Alt, Shift+Alt,
    Shift without Ctrl, F1-F12, movement/skill keys, gamepad ``XB_*``), mouse VKs NRMM cannot
    simulate, reserved global hotkeys, condition-aware in-mod duplicates and missing keys.
    Every remappable finding carries a four-layer suggestion (``no_modifiers`` for layers 1-3,
    ``ctrl no_alt no_shift`` for layer 4).
    """
    policy = load_policy(rules_root, game_id, custom_profile_path=reserved_profile_path)
    reserved_map = policy.reserved
    suggest, _used = _binding_suggester(key_sections, policy)

    diags: list[dict[str, Any]] = []
    advisories: list[dict[str, Any]] = []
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
            base = {
                "file": rel_file,
                "section": sec_name,
                "field": b["field"],
                "line": b["line"],
            }
            if b["needs_vk_norm"]:
                semicolon = b["raw_binding"].split()[-1:] == [";"] if b["raw_binding"] else False
                diags.append(
                    {
                        "severity": "warning",
                        "rule_id": "KEY_PUNCT_OR_NUMPAD_VK",
                        **base,
                        "current_value": b["raw_value"].strip(),
                        "normalized_value": b["normalized_value"],
                        "message": (
                            f"[{sec_name}] {b['field']} `{b['raw_value'].strip()}` uses raw punctuation/numpad syntax; "
                            f"normalize to `{b['normalized_value']}` for NRMM/locale compatibility"
                            + (" (NRMM needs the semicolon written as VK_OEM_1)." if semicolon else ".")
                        ),
                    }
                )

            if not canon:
                continue

            if is_mouse_key(b["main_key"], policy):
                diags.append(
                    {
                        "severity": "info",
                        "rule_id": "KEY_MOUSE_VK_NRMM",
                        **base,
                        "canonical_chord": canon,
                        "message": (
                            f"[{sec_name}] {b['field']} `{canon}` is a mouse button; NRMM cannot simulate mouse "
                            "buttons, so this toggle is unreachable from the NRMM hotkey panel (left as is)."
                        ),
                    }
                )
                continue

            hits = classify_redlines(canon, policy)
            if hits and hits[0]["rule_id"] == "KEY_REDLINE_GAMEPAD":
                diags.append(
                    {
                        "severity": "warning",
                        "rule_id": "KEY_REDLINE_GAMEPAD",
                        **base,
                        "canonical_chord": canon,
                        "red_line": True,
                        "redline_hits": hits,
                        "message": (
                            f"[{sec_name}] {b['field']} `{canon}` is a gamepad key ({hits[0]['reason']}); "
                            "not auto-remapped — add or keep a keyboard binding manually."
                        ),
                    }
                )
                continue

            flagged = False
            if hits:
                sug = suggest(ks, b)
                primary = hits[0]
                diag: dict[str, Any] = {
                    "severity": "warning",
                    "rule_id": primary["rule_id"],
                    **base,
                    "canonical_chord": canon,
                    "red_line": True,
                    "redline": primary["redline"],
                    "redline_reason": primary["reason"],
                    "redline_hits": hits,
                    **_suggestion_fields(sug),
                    "message": (
                        f"[{sec_name}] {b['field']} `{canon}` violates key red line {primary['redline']} "
                        f"({primary['reason']}); {_sugg_text(sug)}."
                    ),
                }
                if canon in reserved_map:
                    diag["reserved_reason"] = reserved_map[canon]
                diags.append(diag)
                flagged = True
            elif canon in reserved_map:
                sug = suggest(ks, b)
                diags.append(
                    {
                        "severity": "warning",
                        "rule_id": "KEY_GLOBAL_CONFLICT",
                        **base,
                        "canonical_chord": canon,
                        "reserved_reason": reserved_map[canon],
                        **_suggestion_fields(sug),
                        "message": (
                            f"[{sec_name}] {b['field']} `{canon}` conflicts with reserved global hotkey "
                            f"({reserved_map[canon]}); {_sugg_text(sug)}."
                        ),
                    }
                )
                flagged = True

            if not flagged and not b["modifiers"] and not b["neg_guards"]:
                advisories.append(
                    {
                        "severity": "info",
                        "rule_id": "KEY_UNGUARDED_MODIFIERS",
                        **base,
                        "canonical_chord": canon,
                        "message": (
                            f"[{sec_name}] {b['field']} `{b['raw_binding']}` has no modifier guard and also fires "
                            f"with Alt/Ctrl/Shift held; prefer `{format_canonical_to_ini_key(canon)}`."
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
                sug = suggest(ks, b)
                diags.append(
                    {
                        "severity": "warning",
                        "rule_id": "KEY_DUP_IN_MOD",
                        **base,
                        "canonical_chord": canon,
                        "conflicts_with_section": dup_hit[0],
                        "conflicts_with_file": dup_hit[1],
                        **_suggestion_fields(sug),
                        "message": (
                            f"[{sec_name}] {b['field']} `{canon}` duplicates [{dup_hit[0]}] "
                            f"under overlapping condition; {_sugg_text(sug)}."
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
        "advisories": advisories[:50],
        "advisory_count": len(advisories),
        "policy": policy.summary(),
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
            if not parsed["needs_vk_norm"]:
                continue
            new_val = _replace_binding_keep_comment(ln["value"], parsed["normalized_binding"])
            if new_val != ln["value"]:
                raw_out[i] = rebuild_kv_line(ln, new_value=new_val)
                fixed += 1
    new_text = render_cst_raw_lines(doc, raw_out)
    desc = f"Normalized {fixed} punctuation/numpad keybind(s) to VK_* via lossless CST" if fixed else None
    return new_text, desc


def _explicit_target_value(target_raw: str) -> tuple[str, str]:
    """Return (canonical, ini_value) for an explicit keybind_map target."""
    if "+" in target_raw and " " not in target_raw:
        canon = parse_key_binding(target_raw)["canonical"]
        return canon, format_canonical_to_ini_key(canon)
    parsed_t = parse_key_binding(target_raw)
    val = parsed_t["normalized_value"] if parsed_t["needs_vk_norm"] else target_raw
    return parsed_t["canonical"], val


def rewrite_doc_remap_keybinds(
    doc: dict[str, Any],
    *,
    game_id: str,
    rules_root: Path,
    keybind_map: dict[str, str] | None = None,
    reserved_profile_path: str | None = None,
    mod_verified: bool = False,
    report: dict[str, Any] | None = None,
) -> tuple[str, str | None]:
    """Lossless CST rewrite: apply explicit keybind_map or auto-remap conflicting / red-line keybinds.

    New-mod guard: unless ``mod_verified`` is true nothing is rewritten (the author's keys stay
    until repair, config and key tests are done); ``report["keybind_remap"]`` then explains why
    and lists the pending suggestions. Explicit targets that hit a red line or a reserved
    global hotkey are always refused.
    """
    lines = doc["lines"]
    raw_out = [ln["raw"] for ln in lines]
    remapped: list[dict[str, Any]] = []
    refused_targets: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    rep: dict[str, Any] = {"mod_verified": bool(mod_verified)}

    if keybind_map:
        policy = load_policy(rules_root, game_id, custom_profile_path=reserved_profile_path)
        norm_map = {k.strip().lower(): v.strip() for k, v in keybind_map.items() if k.strip() and v.strip()}
        for sec in doc.get("sections", []):
            if sec.get("is_raw_shader_regex") or sec.get("kind") != "key":
                continue
            sec_low = sec["name"].lower()
            if sec_low not in norm_map:
                continue
            target_canon, target_val = _explicit_target_value(norm_map[sec_low])
            hits = classify_redlines(target_canon, policy)
            if hits or target_canon in policy.reserved or is_mouse_key(target_canon.split("+")[-1], policy):
                reason = (
                    f"red line {hits[0]['redline']}: {hits[0]['reason']}"
                    if hits
                    else (
                        f"reserved: {policy.reserved[target_canon]}"
                        if target_canon in policy.reserved
                        else "mouse buttons cannot be simulated by NRMM"
                    )
                )
                refused_targets.append({"section": sec["name"], "target": norm_map[sec_low], "reason": reason})
                continue
            for i in range(sec["start_line"] - 1, sec["end_line"]):
                ln = lines[i]
                if ln["kind"] == "key_value" and ln["key"].lower() == "key":
                    final_val = _replace_binding_keep_comment(ln["value"], target_val)
                    if ln["value"].strip() != final_val.strip():
                        pending.append(
                            {"section": sec["name"], "line": ln["line_no"], "from": ln["value"].strip(), "to": final_val}
                        )
                    break
    else:
        audit = audit_doc_keybinds(
            doc,
            rel_file="",
            game_id=game_id,
            rules_root=rules_root,
            reserved_profile_path=reserved_profile_path,
        )
        seen_lines: set[int] = set()
        for d in audit["diagnostics"]:
            if d["rule_id"] not in REMAPPABLE_RULE_IDS or not d.get("suggested_key"):
                continue
            line_no = int(d["line"])
            if line_no in seen_lines:
                continue  # first suggestion wins per line
            seen_lines.add(line_no)
            idx = line_no - 1
            if 0 <= idx < len(lines) and lines[idx]["kind"] == "key_value":
                final_val = _replace_binding_keep_comment(lines[idx]["value"], str(d["suggested_key"]))
                if lines[idx]["value"].strip() != final_val.strip():
                    pending.append(
                        {
                            "section": d["section"],
                            "line": line_no,
                            "rule_id": d["rule_id"],
                            "from": lines[idx]["value"].strip(),
                            "to": final_val,
                        }
                    )

    if pending and not mod_verified:
        rep.update({"status": "refused_unverified", "reason": UNVERIFIED_REMAP_REASON, "pending": pending})
    else:
        for item in pending:
            idx = int(item["line"]) - 1
            raw_out[idx] = rebuild_kv_line(lines[idx], new_value=str(item["to"]))
            remapped.append(item)
        rep["status"] = "applied" if remapped else "no_op"
        rep["remapped"] = remapped
    if refused_targets:
        rep["refused_targets"] = refused_targets
    if report is not None:
        report["keybind_remap"] = rep

    new_text = render_cst_raw_lines(doc, raw_out)
    desc = (
        f"Remapped {len(remapped)} conflicting/red-line/requested keybind(s) via lossless CST"
        if remapped
        else None
    )
    return new_text, desc


def remap_report_unknowns(op_report: dict[str, Any]) -> list[str]:
    """Human-readable plan ``unknowns`` lines for a ``remap_keybinds`` op report (hook helper)."""
    rep = op_report.get("keybind_remap") or {}
    out: list[str] = []
    if rep.get("status") == "refused_unverified":
        out.append(f"{rep.get('reason')} ({len(rep.get('pending', []))} binding(s) pending)")
    for t in rep.get("refused_targets", []):
        out.append(f"remap_keybinds refused target `{t['target']}` for [{t['section']}]: {t['reason']}")
    return out

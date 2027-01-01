"""Declarative keybind red-line policy and four-layer safe replacement pool.

Pure functions over the canonical chord produced by ``keybind_engine.parse_key_binding``
(``CTRL+ALT+K``, ``UP``, ``VK_OEM_4`` ...). The policy itself lives in
``rules/keybinds/default_reserved.json`` (schema 2.0); the constants below are only the
fallback used when a rules root has no such file, so behaviour stays safe without it.

Red lines (never bound, never suggested):
* any Alt chord (cursor unlock in ZZZ / Endfield / HSR), Ctrl+Alt (system), Shift+Alt and
  Shift without Ctrl (input-method switch);
* F1-F12 with any modifier; gamepad ``XB_*`` keys;
* movement / interaction / skill keys (W A S D, Space, F, M, C, Esc, Tab, ~, 1-5,
  Q E R T B J G V P I) unless Ctrl is held.

Suggestions come from four layers: arrows, digits 6-0 and safe symbols written with
``no_modifiers``, then ``ctrl no_alt no_shift <key>`` for large mods.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# --- fallback policy (mirrors rules/keybinds/default_reserved.json schema 2.0) -------------

_FALLBACK_FORBIDDEN_MAIN: dict[str, str] = {
    **{k: "Movement" for k in ("W", "A", "S", "D")},
    "SPACE": "Jump / dodge",
    "SHIFT": "Sprint / IME switch",
    "F": "Interact",
    "M": "Map",
    "C": "Character / camera",
    "ESCAPE": "Game menu",
    "TAB": "Game menu / map",
    "VK_OEM_3": "Console / game menu (~)",
    **{d: "Character / skill slot" for d in ("1", "2", "3", "4", "5")},
    **{k: "Skill / game menu" for k in ("Q", "E", "R", "T", "B", "J", "G", "V", "P", "I")},
}
_FALLBACK_ANY_MOD: dict[str, str] = {
    f"F{n}": "Function key (Endfield binds all F1-F12; XXMI F10 reload)" for n in range(1, 13)
}
_FALLBACK_PREFIXES: dict[str, str] = {"XB_": "Gamepad key (NRMM cannot simulate gamepad buttons)"}
_FALLBACK_MOD_RULES: list[dict[str, Any]] = [
    {"id": "CTRL_ALT", "requires": ["CTRL", "ALT"], "reason": "Ctrl+Alt is used by system-wide hotkeys"},
    {"id": "SHIFT_ALT", "requires": ["SHIFT", "ALT"], "reason": "Shift+Alt switches the input method"},
    {"id": "ANY_ALT", "requires": ["ALT"], "reason": "Alt unlocks the mouse cursor in-game"},
    {
        "id": "BARE_SHIFT",
        "requires": ["SHIFT"],
        "forbids": ["CTRL"],
        "reason": "Shift (without Ctrl) switches the input method and is the sprint key",
    },
]
_FALLBACK_MOUSE: set[str] = {
    "LBUTTON", "RBUTTON", "MBUTTON", "XBUTTON1", "XBUTTON2",
    "VK_LBUTTON", "VK_RBUTTON", "VK_MBUTTON", "VK_XBUTTON1", "VK_XBUTTON2",
}
_FALLBACK_L1 = ["UP", "LEFT", "RIGHT", "DOWN"]
_FALLBACK_L2 = ["6", "7", "8", "9", "0"]
_FALLBACK_L3 = [
    "VK_OEM_4", "VK_OEM_6", "VK_OEM_MINUS", "VK_OEM_PLUS",
    "VK_OEM_1", "VK_OEM_7", "VK_OEM_COMMA", "VK_OEM_PERIOD",
]
_FALLBACK_L4 = [
    "UP", "LEFT", "RIGHT", "DOWN", "6", "8", "9",
    "VK_OEM_4", "VK_OEM_6", "VK_OEM_MINUS", "VK_OEM_PLUS", "VK_OEM_1", "VK_OEM_7", "VK_OEM_PERIOD",
]
_FALLBACK_HINTS: list[tuple[str, tuple[str, ...]]] = [
    ("UP", ("head", "hair", "hat", "helmet", "face", "expression", "eye", "eyes", "mask", "horn")),
    ("LEFT", ("original", "outfit", "set", "main", "costume", "fullbody")),
    ("8", ("underwear", "bra", "panties", "panty", "lingerie")),
    ("RIGHT", ("top", "tops", "coat", "jacket", "dress", "swimsuit", "shirt", "upper")),
    ("DOWN", ("bottom", "bottoms", "skirt", "pants", "shorts", "trousers", "lower")),
    ("6", ("stocking", "stockings", "sock", "socks", "shoe", "shoes", "boot", "boots", "tights")),
    ("7", ("accessory", "accessories", "acc", "tail", "wing", "wings", "glove", "gloves")),
    ("9", ("color", "colour", "texture", "material", "skin", "tint", "hue")),
    ("0", ("body", "physics", "weapon", "effect", "effects", "fx", "glow")),
]

#: Diagnostic rule ids whose suggestion ``remap_keybinds`` may apply (gamepad/mouse never).
REMAPPABLE_RULE_IDS: frozenset[str] = frozenset(
    {
        "KEY_GLOBAL_CONFLICT",
        "KEY_DUP_IN_MOD",
        "KEY_REDLINE_MODIFIER",
        "KEY_REDLINE_FKEY",
        "KEY_REDLINE_GAME_KEY",
    }
)

UNVERIFIED_REMAP_REASON = (
    "remap_keybinds refused: the mod is not marked as verified. New or untested mods keep the "
    "author's keys until repair, config and key tests are done; re-plan with mod_verified=true "
    "to apply the suggested chords."
)

_VK_LETTER_DIGIT_RE = re.compile(r"^VK_([A-Z0-9])$")


@dataclass
class KeybindPolicy:
    reserved: dict[str, str] = field(default_factory=dict)
    forbidden_main_keys: dict[str, str] = field(default_factory=dict)
    main_key_exempt_modifiers: list[str] = field(default_factory=lambda: ["CTRL"])
    forbidden_any_modifier_keys: dict[str, str] = field(default_factory=dict)
    forbidden_prefixes: dict[str, str] = field(default_factory=dict)
    modifier_rules: list[dict[str, Any]] = field(default_factory=list)
    mouse_keys: set[str] = field(default_factory=set)
    layers: dict[str, list[str]] = field(default_factory=dict)
    large_mod_threshold: int = 18
    category_hints: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    pool: list[str] = field(default_factory=list)
    rejected_pool: list[dict[str, str]] = field(default_factory=list)
    schema_versions: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "schema_versions": self.schema_versions,
            "pool_size": len(self.pool),
            "rejected_pool_entries": self.rejected_pool,
            "large_mod_threshold": self.large_mod_threshold,
        }


def base_key(key: str) -> str:
    """Fold ``VK_A``/``VK_1`` spellings to ``A``/``1`` for policy checks."""
    up = key.upper()
    m = _VK_LETTER_DIGIT_RE.match(up)
    return m.group(1) if m else up


def split_canonical(canonical: str) -> tuple[list[str], str]:
    """Return (modifiers, main_key) of a canonical chord; a bare modifier is its own main key."""
    parts = [p for p in canonical.upper().split("+") if p]
    if not parts:
        return [], ""
    mods = [p for p in parts if p in ("CTRL", "ALT", "SHIFT", "WIN")]
    rest = [p for p in parts if p not in ("CTRL", "ALT", "SHIFT", "WIN")]
    if rest:
        return mods, base_key(rest[-1])
    # Pure modifier binding such as `key = VK_SHIFT`
    return mods, mods[-1]


def classify_redlines(canonical: str, policy: KeybindPolicy) -> list[dict[str, str]]:
    """Return red-line hits for a canonical chord (empty list = allowed)."""
    if not canonical:
        return []
    mods, main = split_canonical(canonical)
    held = set(mods)
    hits: list[dict[str, str]] = []

    for prefix, reason in policy.forbidden_prefixes.items():
        if main.startswith(prefix.upper()):
            hits.append({"rule_id": "KEY_REDLINE_GAMEPAD", "redline": f"PREFIX_{prefix.upper()}", "reason": reason})
            return hits

    for rule in policy.modifier_rules:
        req = {str(m).upper() for m in rule.get("requires", [])}
        forb = {str(m).upper() for m in rule.get("forbids", [])}
        # A bare modifier key (`key = VK_MENU`) counts as holding it.
        effective = held | ({main} if main in ("CTRL", "ALT", "SHIFT") else set())
        if req and req <= effective and not (forb & effective):
            hits.append(
                {"rule_id": "KEY_REDLINE_MODIFIER", "redline": str(rule.get("id", "MODIFIER")), "reason": str(rule.get("reason", ""))}
            )
            break  # most specific rule first in the list

    if main in policy.forbidden_any_modifier_keys:
        hits.append(
            {"rule_id": "KEY_REDLINE_FKEY", "redline": f"KEY_{main}", "reason": policy.forbidden_any_modifier_keys[main]}
        )

    if main in policy.forbidden_main_keys and not (held & set(policy.main_key_exempt_modifiers)):
        hits.append(
            {"rule_id": "KEY_REDLINE_GAME_KEY", "redline": f"KEY_{main}", "reason": policy.forbidden_main_keys[main]}
        )
    return hits


def is_mouse_key(main_key: str, policy: KeybindPolicy) -> bool:
    return main_key.upper() in policy.mouse_keys


def _layer_pool(layers: dict[str, list[str]]) -> list[str]:
    out: list[str] = []
    for name in ("layer1", "layer2", "layer3"):
        out.extend(layers.get(name, []))
    out.extend(f"CTRL+{k}" for k in layers.get("layer4", []))
    return out


def _canon_key(raw: str) -> str:
    """Canonicalise a pool key token (``VK_UP`` -> ``UP``, ``vk_oem_4`` -> ``VK_OEM_4``)."""
    up = raw.strip().upper()
    if up.startswith("VK_") and up[3:] in ("UP", "DOWN", "LEFT", "RIGHT"):
        return up[3:]
    return base_key(up)


def load_keybind_policy(
    rules_root: Path,
    game_id: str,
    custom_profile_path: str | None = None,
    *,
    canonicalize: Any = None,
) -> KeybindPolicy:
    """Merge default + custom keybind profiles into a :class:`KeybindPolicy`.

    ``canonicalize`` maps a chord string to its canonical form (``parse_key_binding``'s
    ``canonical``); it is injected to avoid a circular import with ``keybind_engine``.
    """

    def canon(s: str) -> str:
        if canonicalize is None:
            return s.strip().upper()
        return str(canonicalize(str(s)))

    pol = KeybindPolicy(
        forbidden_main_keys=dict(_FALLBACK_FORBIDDEN_MAIN),
        forbidden_any_modifier_keys=dict(_FALLBACK_ANY_MOD),
        forbidden_prefixes=dict(_FALLBACK_PREFIXES),
        modifier_rules=[dict(r) for r in _FALLBACK_MOD_RULES],
        mouse_keys=set(_FALLBACK_MOUSE),
        layers={"layer1": list(_FALLBACK_L1), "layer2": list(_FALLBACK_L2), "layer3": list(_FALLBACK_L3), "layer4": list(_FALLBACK_L4)},
        category_hints=list(_FALLBACK_HINTS),
    )
    raw_pool: list[str] | None = None
    pool_from_layers = True

    def ingest(p: Path, *, is_default: bool) -> None:
        nonlocal raw_pool, pool_from_layers
        data = json.loads(p.read_text(encoding="utf-8"))
        pol.schema_versions.append(str(data.get("schema_version", "1.0")))
        for k, reason in (data.get("common") or {}).items():
            c = canon(k)
            if c:
                pol.reserved[c] = str(reason)
        for k, reason in ((data.get("games") or {}).get(game_id.lower()) or {}).items():
            c = canon(k)
            if c:
                pol.reserved[c] = str(reason)

        red = data.get("red_lines") or {}
        fmk = red.get("forbidden_main_keys") or {}
        if fmk.get("keys"):
            if is_default:
                pol.forbidden_main_keys = {}
            pol.forbidden_main_keys.update({_canon_key(k): str(v) for k, v in fmk["keys"].items()})
        if fmk.get("applies_unless_modifier") and is_default:
            pol.main_key_exempt_modifiers = [str(m).upper() for m in fmk["applies_unless_modifier"]]
        fam = red.get("forbidden_any_modifier_keys") or {}
        if fam.get("keys"):
            if is_default:
                pol.forbidden_any_modifier_keys = {}
            pol.forbidden_any_modifier_keys.update({_canon_key(k): str(v) for k, v in fam["keys"].items()})
        if red.get("forbidden_key_prefixes"):
            pol.forbidden_prefixes.update({str(k).upper(): str(v) for k, v in red["forbidden_key_prefixes"].items()})
        if red.get("forbidden_modifier_rules"):
            if is_default:
                pol.modifier_rules = [dict(r) for r in red["forbidden_modifier_rules"]]
            else:
                # Custom profiles may only add rules; keep them ahead of the generic ones.
                pol.modifier_rules = [dict(r) for r in red["forbidden_modifier_rules"]] + pol.modifier_rules
        if red.get("mouse_keys"):
            pol.mouse_keys.update(str(k).upper() for k in red["mouse_keys"])

        flp = data.get("four_layer_pool") or {}
        if flp:
            mapping = {
                "layer1": flp.get("layer1_arrows"),
                "layer2": flp.get("layer2_digits"),
                "layer3": flp.get("layer3_symbols"),
                "layer4": flp.get("layer4_ctrl_keys"),
            }
            for name, val in mapping.items():
                if val:
                    keys = list(val.keys()) if isinstance(val, dict) else list(val)
                    pol.layers[name] = [_canon_key(k) for k in keys]
            if flp.get("large_mod_key_threshold"):
                pol.large_mod_threshold = int(flp["large_mod_key_threshold"])
            pool_from_layers = True
            raw_pool = None
        legacy_pool = data.get("safe_replacement_pool")
        if isinstance(legacy_pool, list) and legacy_pool and not (is_default and flp):
            # Legacy (schema 1.0) or custom explicit pool overrides the layer order.
            raw_pool = [str(x) for x in legacy_pool]
            pool_from_layers = False

        hints = data.get("category_hints")
        if isinstance(hints, list) and hints:
            parsed_hints = [
                (_canon_key(str(h["key"])), tuple(str(w).lower() for w in h.get("keywords", [])))
                for h in hints
                if isinstance(h, dict) and h.get("key")
            ]
            pol.category_hints = parsed_hints if is_default else parsed_hints + pol.category_hints

    default_p = rules_root / "keybinds" / "default_reserved.json"
    if default_p.exists():
        ingest(default_p, is_default=True)
    if custom_profile_path:
        cp = Path(custom_profile_path)
        if not cp.exists():
            raise FileNotFoundError(f"Reserved keybind profile not found: {custom_profile_path}")
        ingest(cp, is_default=False)

    candidates = _layer_pool(pol.layers) if (pool_from_layers or raw_pool is None) else [canon(x) for x in raw_pool]
    seen: set[str] = set()
    for c in candidates:
        if not c or c in seen:
            continue
        seen.add(c)
        hits = classify_redlines(c, pol)
        if hits:
            pol.rejected_pool.append({"chord": c, "reason": f"red line {hits[0]['redline']}: {hits[0]['reason']}"})
            continue
        if c in pol.reserved:
            pol.rejected_pool.append({"chord": c, "reason": f"reserved: {pol.reserved[c]}"})
            continue
        if c.endswith("VK_OEM_2"):
            pol.rejected_pool.append({"chord": c, "reason": "`/` is reserved for graphics-menu mods"})
            continue
        pol.pool.append(c)
    if not pol.pool:
        # A custom pool that is entirely red-lined falls back to the four-layer pool.
        for c in _layer_pool(pol.layers):
            if c not in pol.reserved and not classify_redlines(c, pol) and c not in pol.pool:
                pol.pool.append(c)
    return pol


_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")
_CAMEL_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")


def name_tokens(*names: str) -> list[str]:
    out: list[str] = []
    for n in names:
        for chunk in _TOKEN_SPLIT_RE.split(n or ""):
            out.extend(t.lower() for t in _CAMEL_RE.findall(chunk))
    return out


def category_hint_key(section: str, var_names: list[str] | None, policy: KeybindPolicy) -> str:
    """Deterministic preferred layer key from section/variable names (``KeyHair`` -> ``UP``)."""
    tokens = name_tokens(section, *(var_names or []))
    tokens = [t for t in tokens if t not in ("key", "toggle", "cycle", "swap", "switch")]
    for tok in tokens:
        for key, words in policy.category_hints:
            if tok in words:
                return key
    return ""


def suggest_from_policy(
    preferred_main_key: str,
    used_chords: set[str],
    policy: KeybindPolicy,
    *,
    hint_key: str = "",
    mod_key_count: int = 0,
) -> str:
    """Pick the first allowed chord: hint (bare), original key (bare), layers 1-3, hint (ctrl), layer 4.

    Returns "" when nothing safe is left (caller must leave the binding for manual review).
    Layer 4 is listed in the pool last; mods below ``large_mod_threshold`` keys only reach it
    once layers 1-3 are exhausted.
    """
    pool = policy.pool
    bare_pool = [c for c in pool if "+" not in c]
    ctrl_pool = [c for c in pool if "+" in c]
    candidates: list[str] = []
    if hint_key and hint_key in bare_pool:
        candidates.append(hint_key)
    pk = base_key(preferred_main_key) if preferred_main_key else ""
    if pk in ("VK_UP", "VK_DOWN", "VK_LEFT", "VK_RIGHT"):
        pk = pk[3:]
    if pk and pk in bare_pool:
        candidates.append(pk)
    if mod_key_count >= policy.large_mod_threshold and hint_key and f"CTRL+{hint_key}" in ctrl_pool:
        candidates.append(f"CTRL+{hint_key}")
    candidates.extend(bare_pool)
    if hint_key and f"CTRL+{hint_key}" in ctrl_pool:
        candidates.append(f"CTRL+{hint_key}")
    candidates.extend(ctrl_pool)
    for cand in candidates:
        if cand in used_chords or cand in policy.reserved or classify_redlines(cand, policy):
            continue
        used_chords.add(cand)
        return cand
    return ""

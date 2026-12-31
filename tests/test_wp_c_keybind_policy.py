"""WP-C: keybind red lines, four-layer safe replacement pool and the new-mod remap guard."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from modfix_mcp.keybind_engine import (
    audit_doc_keybinds,
    format_canonical_to_ini_key,
    load_policy,
    load_reserved_keybinds,
    parse_key_binding,
    remap_report_unknowns,
    rewrite_doc_remap_keybinds,
    suggest_safe_chord,
)
from modfix_mcp.keybind_policy import (
    REMAPPABLE_RULE_IDS,
    category_hint_key,
    classify_redlines,
)
from modfix_mcp.native_bridge import parse_ini_cst
from modfix_mcp.server import ModfixContext

RULES_ROOT = Path(__file__).resolve().parents[1] / "rules"

RED_LINE_CHORDS = [
    "ALT+6", "ALT+K", "ALT+VK_NUMPAD1", "CTRL+ALT+6", "SHIFT+ALT+X", "SHIFT+9",
    "F1", "F9", "F12", "CTRL+F3", "W", "A", "S", "D", "SPACE", "SHIFT", "F", "M", "C",
    "ESCAPE", "TAB", "VK_OEM_3", "1", "5", "Q", "E", "R", "T", "B", "J", "G", "V", "P", "I",
    "XB_LEFT_TRIGGER",
]


def _canon(s: str) -> str:
    return str(parse_key_binding(s)["canonical"])


def _assert_safe(canon: str, reserved: dict[str, str]) -> None:
    pol = load_policy(RULES_ROOT, "zzmi")
    assert canon, "empty suggestion"
    assert "ALT" not in canon.split("+")
    assert not classify_redlines(canon, pol), canon
    assert canon not in reserved, canon
    assert not canon.endswith("VK_OEM_2")


def test_default_profile_schema_and_red_lines_present() -> None:
    data = json.loads((RULES_ROOT / "keybinds" / "default_reserved.json").read_text(encoding="utf-8"))
    assert data["schema_version"] == "2.0"
    # legacy fields stay readable
    assert isinstance(data["common"], dict) and isinstance(data["games"], dict)
    assert isinstance(data["safe_replacement_pool"], list)
    red = data["red_lines"]
    assert {f"F{n}" for n in range(1, 13)} <= set(red["forbidden_any_modifier_keys"]["keys"])
    assert "XB_" in red["forbidden_key_prefixes"]
    rule_ids = {r["id"] for r in red["forbidden_modifier_rules"]}
    assert {"ANY_ALT", "CTRL_ALT", "SHIFT_ALT", "BARE_SHIFT"} <= rule_ids
    for k in ("W", "A", "S", "D", "SPACE", "Q", "E", "1", "5", "VK_OEM_3"):
        assert k in red["forbidden_main_keys"]["keys"]


def test_pool_has_no_alt_and_is_four_layer_ordered() -> None:
    reserved, pool = load_reserved_keybinds(RULES_ROOT, "zzmi")
    assert pool, "pool must not be empty"
    for c in pool:
        assert "ALT" not in c.split("+"), c
        assert "SHIFT" not in c.split("+"), c
        _assert_safe(c, reserved)
    assert pool[:4] == ["UP", "LEFT", "RIGHT", "DOWN"]
    assert pool[4:9] == ["6", "7", "8", "9", "0"]
    assert "VK_OEM_2" not in pool
    ctrl = [c for c in pool if c.startswith("CTRL+")]
    assert ctrl and pool.index(ctrl[0]) > pool.index("VK_OEM_PERIOD")
    for bad in ("CTRL+0", "CTRL+5", "CTRL+7", "CTRL+VK_OEM_COMMA"):
        assert bad not in pool


def test_reserved_contains_slash_backslash_and_alt_k() -> None:
    reserved, _ = load_reserved_keybinds(RULES_ROOT, "efmi")
    for c in ("VK_OEM_2", "VK_OEM_5", "ALT+K", "CTRL+0", "CTRL+5", "CTRL+7", "CTRL+VK_OEM_COMMA",
              "CTRL+F9", "CTRL+SHIFT+L", "HOME", "END", "PRIOR", "NEXT"):
        assert c in reserved, c


@pytest.mark.parametrize("chord", RED_LINE_CHORDS)
def test_red_line_classification(chord: str) -> None:
    pol = load_policy(RULES_ROOT, "zzmi")
    assert classify_redlines(_canon(chord), pol), chord


@pytest.mark.parametrize("chord", ["UP", "6", "0", "VK_OEM_4", "CTRL+6", "CTRL+UP", "CTRL+E", "VK_NUMPAD3", "K"])
def test_allowed_chords_are_not_red_lined(chord: str) -> None:
    pol = load_policy(RULES_ROOT, "zzmi")
    assert classify_redlines(_canon(chord), pol) == [], chord


def test_bare_modifier_keys_are_red_lined() -> None:
    pol = load_policy(RULES_ROOT, "zzmi")
    assert classify_redlines(_canon("VK_MENU"), pol)
    assert classify_redlines(_canon("VK_SHIFT"), pol)


def test_format_emits_guarded_syntax() -> None:
    assert format_canonical_to_ini_key("UP") == "no_modifiers VK_UP"
    assert format_canonical_to_ini_key("6") == "no_modifiers 6"
    assert format_canonical_to_ini_key("CTRL+VK_OEM_4") == "ctrl no_alt no_shift VK_OEM_4"
    assert _canon("ctrl no_alt no_shift 6") == "CTRL+6"
    assert _canon("no_modifiers VK_UP") == "UP"


def test_suggestions_never_return_red_line_keys_even_when_exhausted() -> None:
    reserved, pool = load_reserved_keybinds(RULES_ROOT, "zzmi")
    used: set[str] = set()
    got = []
    for key in ("W", "ALT", "F10", "K", "0", "XB_A", "SPACE") * 10:
        canon, ini = suggest_safe_chord(key, used, reserved, pool)
        if not canon:
            break
        _assert_safe(canon, reserved)
        assert ini.startswith(("no_modifiers ", "ctrl no_alt no_shift "))
        got.append(canon)
    assert len(got) == len(pool)  # every pool slot used once, then a clean "" (manual review)
    assert suggest_safe_chord("K", used, reserved, pool) == ("", "")


def test_legacy_alt_pool_in_custom_profile_is_rejected(tmp_path: Path) -> None:
    prof = tmp_path / "legacy.json"
    prof.write_text(
        json.dumps({"schema_version": "1.0", "safe_replacement_pool": ["ALT+6", "CTRL+ALT+7", "ALT+VK_NUMPAD1", "CTRL+8"]}),
        encoding="utf-8",
    )
    pol = load_policy(RULES_ROOT, "zzmi", custom_profile_path=str(prof))
    assert pol.pool == ["CTRL+8"]
    assert {r["chord"] for r in pol.rejected_pool} == {"ALT+6", "CTRL+ALT+7", "ALT+VK_NUMPAD1"}
    # entirely red-lined legacy pool falls back to the four-layer pool
    prof.write_text(json.dumps({"safe_replacement_pool": ["ALT+6", "ALT+7"]}), encoding="utf-8")
    pol2 = load_policy(RULES_ROOT, "zzmi", custom_profile_path=str(prof))
    assert pol2.pool[0] == "UP"


def test_suggest_without_policy_file_uses_builtin_red_lines(tmp_path: Path) -> None:
    _reserved, pool = load_reserved_keybinds(tmp_path, "zzmi")  # no keybinds/ dir at all
    assert pool and all("ALT" not in c for c in pool)
    canon, _ = suggest_safe_chord("6", set(), {}, ["ALT+6", "CTRL+ALT+7"])
    assert canon and "ALT" not in canon


def test_category_hints_are_deterministic() -> None:
    pol = load_policy(RULES_ROOT, "zzmi")
    assert category_hint_key("KeyHair", [], pol) == "UP"
    assert category_hint_key("KeyToggle", ["$skirt"], pol) == "DOWN"
    assert category_hint_key("KeyCoat", [], pol) == "RIGHT"
    assert category_hint_key("KeyStockings", [], pol) == "6"
    assert category_hint_key("KeyTail", [], pol) == "7"
    assert category_hint_key("KeyUnderwear", [], pol) == "8"
    assert category_hint_key("KeyColor", [], pol) == "9"
    assert category_hint_key("KeyWeaponFx", [], pol) == "0"
    assert category_hint_key("KeyOutfit", [], pol) == "LEFT"
    assert category_hint_key("KeyOffset", ["$reset"], pol) == ""  # no substring false hits


_RED_INI = (
    "[KeyHair]\n"
    "key = alt 6\n"
    "type = cycle\n"
    "$hair = 0,1\n"
    "[KeyTop]\n"
    "key = ctrl alt k ; jacket\n"
    "type = cycle\n"
    "$top = 0,1\n"
    "[KeySkirt]\n"
    "key = shift 9\n"
    "$skirt = 0,1\n"
    "[KeyReload]\n"
    "key = VK_F3\n"
    "[KeyWalk]\n"
    "key = w\n"
    "[KeyPad]\n"
    "key = XB_LEFT_TRIGGER\n"
    "[KeyMouse]\n"
    "key = VK_RBUTTON\n"
    "[KeySemi]\n"
    "key = no_modifiers ;\n"
    "[KeySlash]\n"
    "key = no_modifiers /\n"
    "[KeyOk]\n"
    "key = no_modifiers VK_DOWN\n"
    "[KeyLoose]\n"
    "key = VK_OEM_4\n"
)


def _diags(text: str, game: str = "zzmi") -> dict[str, list[dict]]:
    audit = audit_doc_keybinds(parse_ini_cst(text), "mod.ini", game, RULES_ROOT)
    out: dict[str, list[dict]] = {}
    for d in audit["diagnostics"]:
        out.setdefault(d["section"], []).append(d)
    return out


def test_audit_flags_red_lines_mouse_gamepad_semicolon_and_slash() -> None:
    by_sec = _diags(_RED_INI)
    rule = {s: {d["rule_id"] for d in ds} for s, ds in by_sec.items()}
    assert rule["KeyHair"] == {"KEY_REDLINE_MODIFIER"}
    assert by_sec["KeyHair"][0]["redline"] == "ANY_ALT"
    assert by_sec["KeyTop"][0]["redline"] == "CTRL_ALT"
    assert by_sec["KeySkirt"][0]["redline"] == "BARE_SHIFT"
    assert "KEY_REDLINE_FKEY" in rule["KeyReload"]
    assert "KEY_REDLINE_GAME_KEY" in rule["KeyWalk"]
    assert rule["KeyPad"] == {"KEY_REDLINE_GAMEPAD"}
    assert "suggested_key" not in by_sec["KeyPad"][0]  # never auto-remapped
    assert rule["KeyMouse"] == {"KEY_MOUSE_VK_NRMM"}
    assert by_sec["KeyMouse"][0]["severity"] == "info"
    semi = by_sec["KeySemi"][0]
    assert semi["rule_id"] == "KEY_PUNCT_OR_NUMPAD_VK" and semi["normalized_value"] == "no_modifiers VK_OEM_1"
    assert "KEY_GLOBAL_CONFLICT" in rule["KeySlash"]  # `/` reserved for graphics-menu mods
    assert "KeyOk" not in by_sec
    # every remappable finding carries a safe guarded suggestion
    reserved, _ = load_reserved_keybinds(RULES_ROOT, "zzmi")
    sugg = set()
    for ds in by_sec.values():
        for d in ds:
            if d["rule_id"] in REMAPPABLE_RULE_IDS:
                _assert_safe(d["suggested_canonical"], reserved)
                assert d["suggested_key"].startswith(("no_modifiers ", "ctrl no_alt no_shift "))
                sugg.add(d["suggested_canonical"])
    assert "DOWN" not in sugg  # already used by KeyOk
    assert by_sec["KeyHair"][0]["suggested_canonical"] == "UP"  # hair -> layer-1 Up
    assert by_sec["KeyTop"][0]["suggested_canonical"] == "RIGHT"


def test_audit_reports_unguarded_binding_as_advisory_only() -> None:
    audit = audit_doc_keybinds(parse_ini_cst(_RED_INI), "mod.ini", "zzmi", RULES_ROOT)
    adv = {a["section"] for a in audit["advisories"]}
    assert "KeyLoose" in adv
    assert all(d["rule_id"] != "KEY_UNGUARDED_MODIFIERS" for d in audit["diagnostics"])


def test_remap_refuses_unverified_mod_by_default() -> None:
    doc = parse_ini_cst(_RED_INI)
    report: dict = {}
    new_text, desc = rewrite_doc_remap_keybinds(doc, game_id="zzmi", rules_root=RULES_ROOT, report=report)
    assert new_text == _RED_INI
    assert desc is None
    rep = report["keybind_remap"]
    assert rep["status"] == "refused_unverified"
    assert "mod_verified" in rep["reason"]
    assert rep["pending"]
    assert remap_report_unknowns(report)
    # explicit keybind_map is guarded too
    report2: dict = {}
    t2, _ = rewrite_doc_remap_keybinds(
        doc, game_id="zzmi", rules_root=RULES_ROOT, keybind_map={"KeyWalk": "CTRL+8"}, report=report2
    )
    assert t2 == _RED_INI
    assert report2["keybind_remap"]["status"] == "refused_unverified"


def test_verified_remap_is_safe_lossless_and_idempotent() -> None:
    doc = parse_ini_cst(_RED_INI)
    report: dict = {}
    once, desc = rewrite_doc_remap_keybinds(
        doc, game_id="zzmi", rules_root=RULES_ROOT, mod_verified=True, report=report
    )
    assert desc and report["keybind_remap"]["status"] == "applied"
    assert "key = no_modifiers VK_UP\n" in once
    assert "key = no_modifiers VK_RIGHT ; jacket\n" in once  # inline comment kept
    assert "key = XB_LEFT_TRIGGER\n" in once  # gamepad untouched
    assert "key = VK_RBUTTON\n" in once  # mouse untouched
    assert "key = no_modifiers VK_DOWN\n" in once
    remaining = {d["rule_id"] for ds in _diags(once).values() for d in ds}
    assert not (remaining & {"KEY_REDLINE_MODIFIER", "KEY_REDLINE_FKEY", "KEY_REDLINE_GAME_KEY", "KEY_DUP_IN_MOD"})
    twice, desc2 = rewrite_doc_remap_keybinds(
        parse_ini_cst(once), game_id="zzmi", rules_root=RULES_ROOT, mod_verified=True
    )
    assert twice == once and desc2 is None


def test_explicit_map_refuses_red_line_targets() -> None:
    doc = parse_ini_cst(_RED_INI)
    report: dict = {}
    out, _ = rewrite_doc_remap_keybinds(
        doc,
        game_id="zzmi",
        rules_root=RULES_ROOT,
        keybind_map={"KeyWalk": "ALT+7", "KeyReload": "F5", "KeyHair": "CTRL+8", "KeyMouse": "VK_OEM_2"},
        mod_verified=True,
        report=report,
    )
    refused = {t["section"] for t in report["keybind_remap"]["refused_targets"]}
    assert refused == {"KeyWalk", "KeyReload", "KeyMouse"}
    assert "key = ctrl no_alt no_shift 8\n" in out
    assert "key = w\n" in out and "key = VK_F3\n" in out


def test_mcp_patch_plan_keeps_author_keys_without_opt_in(tmp_path: Path) -> None:
    mod = tmp_path / "NewMod"
    mod.mkdir()
    (mod / "mod.ini").write_text("[KeyHat]\nkey = alt 6\ntype = cycle\n$hat = 0,1\n", encoding="utf-8")
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_wpc")
    audit = ctx.invoke("ini_audit_keybinds", {"mod_root": str(mod), "game_id": "zzmi"})
    assert audit["ok"] is True
    assert any(d["rule_id"] == "KEY_REDLINE_MODIFIER" for d in audit["data"]["diagnostics"])
    h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    plan = ctx.invoke("patch_plan_ini", {"cst_handle": h, "game_id": "zzmi", "operations": ["remap_keybinds"]})
    assert plan["ok"] is True
    assert plan["data"]["status"] == "no_op"

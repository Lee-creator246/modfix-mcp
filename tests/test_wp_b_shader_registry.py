"""WP-B: authoritative ShaderOverride filter_index registry, canonical remap and known-hotfix replay."""

from __future__ import annotations

import hashlib
from decimal import Decimal
from pathlib import Path

import pytest
from modfix_mcp.contracts import PatchOperation
from modfix_mcp.native_bridge import parse_ini_cst
from modfix_mcp.shader_registry import (
    OVERRULE_NOTE,
    ShaderRegistryError,
    annotate_conflicts_with_registry,
    fi_equal,
    fi_key,
    iter_stage_refs,
    load_shader_registry,
    parse_hotfix_op,
    plan_canonical_remap,
    plan_canonical_remap_for_mod,
    plan_known_hotfixes,
    plan_known_hotfixes_for_mod,
    recommended_canonical_fi,
    registry_diagnostics,
    registry_from_dict,
    scan_mods_for_registry_violations,
)

RULES_ROOT = Path(__file__).resolve().parents[1] / "rules"

# Synthetic (fake) shader hashes only.
H_BODY = "aaaa000000000001"  # canonical 201
H_SKIN = "aaaa000000000002"  # canonical 202
H_DEC = "aaaa000000000003"  # canonical 2300.2
H_DEC2 = "aaaa000000000004"  # canonical 1718.62
H_HOT = "aaaa0000000000ff"  # hotfix shader, canonical 202
H_FOREIGN = "bbbb000000000001"  # not in registry

SYNTH = {
    "game_id": "testgame",
    "source": "synthetic_test",
    "canonical": {
        "201": [H_BODY],
        "202": [H_SKIN, H_HOT],
        "2300.2": [H_DEC],
        "1718.62": [H_DEC2],
    },
    "hijackers": [
        {
            "filter_index": "100000",
            "label": "OutlineZero",
            "known_hijacked_hashes": [H_BODY],
            "required_main_ini_guard": "$current_ps != 100000 && $current_vs != 100000",
        }
    ],
    "known_hotfixes": [
        {
            "id": "synthetic_skin",
            "description": "add missing skin override",
            "section": "ShaderOverrideSkinMain",
            "keys": [
                {"key": "hash", "value": H_HOT},
                {"key": "filter_index", "value": "202"},
                {"key": "allow_duplicate_hash", "value": "overrule"},
            ],
            "when": {"required_if_referenced_fi": ["202"]},
        }
    ],
}


@pytest.fixture()
def reg():
    return registry_from_dict(SYNTH)


def _so(name: str, h: str, fi: str, extra: str = "") -> str:
    return f"[ShaderOverride{name}]\nhash = {h}\nfilter_index = {fi}\n{extra}\n"


# ---------------------------------------------------------------- registry / loader


def test_efmi_registry_rule_file_loads_with_exact_decimal_strings() -> None:
    r = load_shader_registry(RULES_ROOT, "efmi")
    assert r is not None
    assert r.source == "user_registry_2026-12-31"
    assert r.canonical_fi("784E51029D4EEE9C") == "2300.2"
    assert r.canonical_fi("30befd796291e549") == "1718.62"
    assert r.canonical_fi("2f079737a005dcf6") == "1718.6"
    assert r.canonical_fi("41dcbdf93d054261") == "1393924"
    assert len(r.hashes_for_fi("202")) == 4
    hj = r.hijacker_for("100000")
    assert hj is not None and hj.label == "OutlineZero"
    assert "f3b955247775c7bf" in hj.known_hijacked_hashes
    hf = r.hotfixes["efmi_skinmain_5869b530"]
    assert hf.section == "ShaderOverrideSkinMain"
    assert hf.shader_hash == "5869b530fc5ca4cf"
    assert hf.required_if_referenced_fi == ("202",)
    assert load_shader_registry(RULES_ROOT, "nonexistent_game") is None


def test_registry_validation_rejects_bad_data() -> None:
    bad = {**SYNTH, "canonical": {"201": [H_BODY], "202": [H_BODY]}}
    with pytest.raises(ShaderRegistryError):
        registry_from_dict(bad)
    with pytest.raises(ShaderRegistryError):
        registry_from_dict({**SYNTH, "canonical": {"abc": [H_BODY]}})
    with pytest.raises(ShaderRegistryError):
        registry_from_dict({**SYNTH, "hijackers": [{"filter_index": "201.0", "label": "x"}]})


def test_decimal_filter_index_identity_never_float_rounded() -> None:
    assert fi_equal("2300.20", "2300.2")
    assert fi_equal("201", "201.0")
    assert not fi_equal("1718.6", "1718.62")
    assert not fi_equal("1718.62", "1718.620000000000001")
    assert fi_key("1718.62 ; comment") == Decimal("1718.62")
    assert fi_key("nope") is None


# ---------------------------------------------------------------- diagnostics


def test_noncanonical_and_hijack_diagnostics(reg) -> None:
    src = (
        _so("A", H_DEC, "9301")
        + _so("B", H_BODY, "100000")
        + _so("C", H_SKIN, "202.0")
        + _so("D", H_FOREIGN, "777")
        + _so("E", H_DEC2, "1718.620")
    )
    diags = registry_diagnostics(parse_ini_cst(src), reg, "m.ini")
    by_rule = {d["rule_id"]: d for d in diags}
    assert len(diags) == 2
    nc = by_rule["SHADER_FI_NONCANONICAL"]
    assert nc["severity"] == "error" and nc["line"] == 3
    assert nc["declared_filter_index"] == "9301" and nc["canonical_filter_index"] == "2300.2"
    hj = by_rule["OUTLINEZERO_SHARED_SHADER_HIJACK"]
    assert hj["severity"] == "warning"
    assert "$current_ps != 100000 && $current_vs != 100000" in hj["message"]
    assert "stripped" in hj["message"]
    assert "confirmed in repair history" in hj["message"]
    assert "does not resolve" in hj["message"]


def test_overrule_does_not_silence_collision(reg) -> None:
    src = _so("A", H_DEC, "9301", "allow_duplicate_hash = overrule")
    diags = registry_diagnostics(parse_ini_cst(src), reg, "m.ini")
    assert [d["rule_id"] for d in diags] == ["SHADER_FI_NONCANONICAL"]
    assert diags[0]["overrule_present"] is True
    assert OVERRULE_NOTE in diags[0]["message"]

    conflicts = {
        H_DEC: {
            "distinct_filter_indices": ["2300.2", "9301"],
            "files": ["A/a.ini", "B/b.ini"],
            "entries": [
                {"file": "A/a.ini", "filter_index": "9301", "allow_duplicate_hash": "overrule"},
                {"file": "B/b.ini", "filter_index": "2300.2", "allow_duplicate_hash": "overrule"},
            ],
        }
    }
    annotate_conflicts_with_registry(conflicts, reg)
    info = conflicts[H_DEC]
    assert info["registry_canonical_filter_index"] == "2300.2"
    assert info["overrule_present"] is True
    assert info["overrule_resolves_conflict"] is False
    assert info["noncanonical_files"] == ["A/a.ini"]
    assert recommended_canonical_fi(H_DEC, ["2300.2", "9301"], reg) == ("2300.2", "registry")
    assert recommended_canonical_fi(H_FOREIGN, ["1", "2"], reg) == (None, "needs_human_choice")


def test_external_dependency_info_is_opt_in(reg) -> None:
    src = "[TextureOverrideBody]\nhash = cccc000000000001\nif vs == 201\n  ib = null\nendif\n"
    doc = parse_ini_cst(src)
    assert registry_diagnostics(doc, reg, "m.ini") == []
    info = registry_diagnostics(doc, reg, "m.ini", include_dependency_info=True)
    assert [d["rule_id"] for d in info] == ["SHADER_FI_EXTERNAL_DEPENDENCY"]
    assert info[0]["severity"] == "info"


def test_stage_ref_scanner_ignores_variables_comments_and_prefixes() -> None:
    src = (
        "[CommandListX]\n"
        "if vs == 201 && PS != 1718.62 ; vs == 999\n"
        "  $x = $vs == 201\n"
        "  $y = $current_ps != 100000\n"
        "  $z = vs == 2010\n"
        "endif\n"
    )
    refs = iter_stage_refs(parse_ini_cst(src))
    assert [(r["stage"], r["op"], r["value"]) for r in refs] == [
        ("vs", "==", "201"),
        ("ps", "!=", "1718.62"),
        ("vs", "==", "2010"),
    ]


# ---------------------------------------------------------------- canonical remap


def test_canonical_remap_rewrites_declaration_and_refs_across_all_inis(reg) -> None:
    a = "\ufeff" + _so("Dec", H_DEC, "9301 ; author value").replace("\n", "\r\n")
    b = (
        "[TextureOverrideBody]\r\n"
        "hash = cccc000000000001\r\n"
        "if vs == 9301 || ps != 9301.0 ; vs == 9301 stays in comment\r\n"
        "  ib = null\r\n"
        "endif\r\n"
        "[CommandListY]\r\n"
        "$hit = vs == 9301\r\n"
        "if vs == 93010 || $vs == 9301\r\n"
        "endif\r\n"
    )
    rep = plan_canonical_remap({"a.ini": a, "sub/b.ini": b}, reg)
    assert rep["fi_transitions"] == {"9301": "2300.2"}
    assert rep["filter_index_map"] == {H_DEC: "2300.2"}
    assert rep["requires_human_confirm"] is False
    na = rep["files"]["a.ini"]["new_text"]
    nb = rep["files"]["sub/b.ini"]["new_text"]
    assert na.startswith("\ufeff")
    assert "filter_index = 2300.2 ; author value\r\n" in na
    assert "allow_duplicate_hash" not in na  # overrule is not the fix; not forced
    assert "if vs == 2300.2 || ps != 2300.2 ; vs == 9301 stays in comment\r\n" in nb
    assert "$hit = vs == 2300.2\r\n" in nb
    assert "if vs == 93010 || $vs == 9301\r\n" in nb
    assert rep["files"]["sub/b.ini"]["ref_updates"] == 3
    assert rep["files"]["a.ini"]["decl_updates"] == 1
    # Idempotent: second pass is a no-op.
    rep2 = plan_canonical_remap({"a.ini": na, "sub/b.ini": nb}, reg)
    assert rep2["fi_transitions"] == {}
    assert not any(f["changed"] for f in rep2["files"].values())
    assert registry_diagnostics(parse_ini_cst(na), reg) == []


def test_decimal_remap_and_neighbour_values_untouched(reg) -> None:
    src = _so("D", H_DEC2, "1718.6") + "[CommandListZ]\nif ps == 1718.6\nendif\nif ps == 1718.61\nendif\n"
    rep = plan_canonical_remap({"m.ini": src}, reg)
    out = rep["files"]["m.ini"]["new_text"]
    assert "filter_index = 1718.62\n" in out
    assert "if ps == 1718.62\n" in out
    assert "if ps == 1718.61\n" in out


def test_swapped_values_rewrite_in_single_pass(reg) -> None:
    src = (
        _so("Body", H_BODY, "202")
        + _so("Skin", H_SKIN, "201")
        + "[CommandListS]\nif vs == 201\nendif\nif vs == 202\nendif\n"
    )
    rep = plan_canonical_remap({"m.ini": src}, reg)
    out = rep["files"]["m.ini"]["new_text"]
    assert f"hash = {H_BODY}\nfilter_index = 201\n" in out
    assert f"hash = {H_SKIN}\nfilter_index = 202\n" in out
    assert "if vs == 202\nendif\nif vs == 201\nendif\n" in out


def test_ambiguous_old_value_is_not_rewritten(reg) -> None:
    src = _so("Reg", H_SKIN, "9000") + _so("Own", H_FOREIGN, "9000") + "[CommandListQ]\nif vs == 9000\nendif\n"
    rep = plan_canonical_remap({"m.ini": src}, reg)
    assert rep["fi_transitions"] == {}
    assert rep["files"]["m.ini"]["changed"] is False
    assert rep["requires_human_confirm"] is True
    assert rep["ambiguous"][0]["old_filter_index"] == "9000"


def test_target_already_used_by_foreign_override_is_held(reg) -> None:
    src = _so("Reg", H_SKIN, "9000") + _so("Own", H_FOREIGN, "202")
    rep = plan_canonical_remap({"m.ini": src}, reg)
    assert rep["fi_transitions"] == {}
    assert rep["target_merges"] and rep["requires_human_confirm"] is True
    assert rep["files"]["m.ini"]["changed"] is False


def test_hijacker_declaration_is_reported_not_remapped(reg) -> None:
    src = _so("Outline", H_BODY, "100000") + "[CommandListO]\nif ps != 100000\nendif\n"
    rep = plan_canonical_remap({"plugin.ini": src}, reg)
    assert rep["files"]["plugin.ini"]["changed"] is False
    assert rep["hijacks"][0]["hijacker"] == "OutlineZero"
    assert rep["requires_human_confirm"] is True


def test_ensure_overrule_flag_is_opt_in(reg) -> None:
    rep = plan_canonical_remap({"m.ini": _so("A", H_DEC, "9301")}, reg, ensure_overrule=True)
    assert "filter_index = 2300.2\nallow_duplicate_hash = overrule\n" in rep["files"]["m.ini"]["new_text"]


def test_mod_level_remap_returns_patch_operations_for_siblings(tmp_path: Path, reg) -> None:
    mod = tmp_path / "ModX"
    (mod / "parts").mkdir(parents=True)
    entry = _so("Dec", H_DEC, "9301")
    (mod / "main.ini").write_text(entry, encoding="utf-8", newline="")
    sib_text = "[TextureOverrideP]\nhash = cccc000000000002\nif vs == 9301\nendif\n"
    (mod / "parts" / "p.ini").write_text(sib_text, encoding="utf-8", newline="")
    (mod / "DISABLED_old.ini").write_text("[CommandListD]\nif vs == 9301\nendif\n", encoding="utf-8")

    res = plan_canonical_remap_for_mod(mod, "main.ini", entry, reg)
    assert "filter_index = 2300.2\n" in res["entry_new_text"]
    assert res["entry_desc"] is not None
    assert [o["rel_path"] for o in res["sibling_operations"]] == ["parts/p.ini"]
    op = dict(res["sibling_operations"][0])
    assert "if vs == 2300.2\n" in op["new_content_utf8"]
    assert op["unified_diff"].startswith("--- a/parts/p.ini")
    op.pop("unified_diff")
    PatchOperation(**op)  # shape accepted by the plan contract
    assert res["sibling_preconditions"] == {
        "parts/p.ini": hashlib.sha256(sib_text.encode("utf-8")).hexdigest()
    }
    assert res["report"]["fi_transitions"] == {"9301": "2300.2"}


# ---------------------------------------------------------------- known hotfix replay


def test_parse_hotfix_op() -> None:
    assert parse_hotfix_op("apply_known_hotfix") == (True, None)
    assert parse_hotfix_op("apply_known_hotfix:abc") == (True, "abc")
    assert parse_hotfix_op("link_shader_filter_index") == (False, None)


def test_known_hotfix_inserts_missing_section_idempotently(reg) -> None:
    src = "\ufeff" + (_so("Body", H_SKIN, "202") + "[TextureOverrideX]\nif vs == 202\nendif").replace("\n", "\r\n")
    out, descs, rows = plan_known_hotfixes(src, reg, hotfix_id="synthetic_skin")
    assert rows == [{"hotfix_id": "synthetic_skin", "status": "applied", "section": "ShaderOverrideSkinMain"}]
    assert len(descs) == 1
    assert out.startswith(src)  # original bytes untouched, append only
    assert out.endswith(
        "endif\r\n\r\n; modfix known hotfix synthetic_skin (synthetic_test)\r\n"
        f"[ShaderOverrideSkinMain]\r\nhash = {H_HOT}\r\nfilter_index = 202\r\n"
        "allow_duplicate_hash = overrule\r\n"
    )
    assert "\n" not in out.replace("\r\n", "")
    out2, descs2, rows2 = plan_known_hotfixes(out, reg, hotfix_id="synthetic_skin")
    assert out2 == out and descs2 == [] and rows2[0]["status"] == "already_present"


def test_known_hotfix_condition_and_sibling_presence(tmp_path: Path, reg) -> None:
    no_ref = _so("Other", H_FOREIGN, "777")
    out, descs, rows = plan_known_hotfixes(no_ref, reg)
    assert out == no_ref and descs == [] and rows[0]["status"] == "condition_not_met"

    mod = tmp_path / "ModY"
    mod.mkdir()
    entry = "[CommandListA]\nif ps == 202.0\nendif\n"
    (mod / "a.ini").write_text(entry, encoding="utf-8")
    (mod / "b.ini").write_text(_so("Present", H_HOT, "202"), encoding="utf-8")
    out, descs, rows = plan_known_hotfixes_for_mod(mod, "a.ini", entry, reg)
    assert out == entry and rows[0]["status"] == "already_present"

    (mod / "b.ini").unlink()
    out, descs, rows = plan_known_hotfixes_for_mod(mod, "a.ini", entry, reg)
    assert rows[0]["status"] == "applied" and f"hash = {H_HOT}\n" in out
    with pytest.raises(KeyError):
        plan_known_hotfixes(entry, reg, hotfix_id="nope")


def test_efmi_skinmain_hotfix_from_rule_file() -> None:
    r = load_shader_registry(RULES_ROOT, "efmi")
    assert r is not None
    src = "[TextureOverrideFakeBody]\nhash = cccc000000000009\nif vs == 202\n  ib = null\nendif\n"
    out, _descs, rows = plan_known_hotfixes(src, r, hotfix_id="efmi_skinmain_5869b530")
    assert rows[0]["status"] == "applied"
    assert "[ShaderOverrideSkinMain]\nhash = 5869b530fc5ca4cf\nfilter_index = 202\n" in out
    assert registry_diagnostics(parse_ini_cst(out), r) == []


# ---------------------------------------------------------------- mods-root scan


def test_scan_mods_finds_global_hijackers(tmp_path: Path, reg) -> None:
    root = tmp_path / "Mods"
    (root / "Plugin").mkdir(parents=True)
    (root / "Victim").mkdir()
    (root / "Other").mkdir()
    (root / "Plugin" / "outline.ini").write_text(_so("O", H_BODY, "100000"), encoding="utf-8")
    (root / "Other" / "x.ini").write_text(_so("X", H_SKIN, "2499"), encoding="utf-8")
    (root / "Victim" / "v.ini").write_text(
        "[TextureOverrideV]\nhash = cccc00000000000a\nif vs == 201 || vs == 202\nendif\n", encoding="utf-8"
    )
    found = scan_mods_for_registry_violations(root, reg)
    assert sorted((d["file"], d["rule_id"]) for d in found) == [
        ("Other/x.ini", "SHADER_FI_NONCANONICAL"),
        ("Plugin/outline.ini", "OUTLINEZERO_SHARED_SHADER_HIJACK"),
    ]


# ---------------------------------------------------------------- review fixes (P1)


def _mod_with_sibling(tmp_path: Path, sib_bytes: bytes) -> tuple[Path, str]:
    mod = tmp_path / "ModU"
    (mod / "parts").mkdir(parents=True)
    entry = _so("Dec", H_DEC, "9301")
    (mod / "main.ini").write_text(entry, encoding="utf-8", newline="")
    (mod / "parts" / "ok.ini").write_text(
        "[TextureOverrideOk]\nhash = cccc000000000003\nif vs == 9301\nendif\n", encoding="utf-8", newline=""
    )
    (mod / "parts" / "bad.ini").write_bytes(sib_bytes)
    return mod, entry


@pytest.mark.parametrize(
    "sib_bytes",
    [
        # Not valid in UTF-8, GBK, GB18030, cp932 or cp1252 -> UnsupportedTextEncodingError.
        b"[CommandListBad]\nif vs == 9301\n\x81\x8d\x8f\x90\x9d\nendif\n",
        # BOM-less UTF-16 "decodes" as UTF-8 full of NULs: refs are invisible to the scanner.
        "[CommandListBad]\nif vs == 9301\nendif\n".encode("utf-16-le"),
    ],
    ids=["undecodable", "bomless_utf16"],
)
def test_mod_level_remap_refuses_when_a_sibling_cannot_be_read(tmp_path: Path, reg, sib_bytes: bytes) -> None:
    mod, entry = _mod_with_sibling(tmp_path, sib_bytes)
    res = plan_canonical_remap_for_mod(mod, "main.ini", entry, reg)
    # No partial remap: entry untouched, no sibling edits, no preconditions on edited files.
    assert res["entry_new_text"] == entry
    assert res["entry_desc"] is None
    assert res["sibling_operations"] == []
    assert res["sibling_preconditions"] == {}
    assert res["requires_human_confirm"] is True
    assert res["refused"] is True
    assert [u["file"] for u in res["unreadable_siblings"]] == ["parts/bad.ini"]
    assert res["notes"] and "parts/bad.ini" in res["notes"][0]
    assert res["report"]["unreadable_siblings"] == res["unreadable_siblings"]


def test_mod_level_remap_unreadable_sibling_without_transitions_only_notes(tmp_path: Path, reg) -> None:
    mod, _entry = _mod_with_sibling(tmp_path, b"\x81\x8d\x8f\x90\x9d\n")
    canon = _so("Dec", H_DEC, "2300.2")
    res = plan_canonical_remap_for_mod(mod, "main.ini", canon, reg)
    assert res["entry_new_text"] == canon
    assert res["refused"] is False
    assert res["requires_human_confirm"] is False
    assert [u["file"] for u in res["unreadable_siblings"]] == ["parts/bad.ini"]
    assert res["notes"]


def test_mod_level_remap_readable_siblings_have_no_notes(tmp_path: Path, reg) -> None:
    mod, entry = _mod_with_sibling(tmp_path, b"[CommandListFine]\nif vs == 9301\nendif\n")
    res = plan_canonical_remap_for_mod(mod, "main.ini", entry, reg)
    assert res["refused"] is False and res["notes"] == [] and res["unreadable_siblings"] == []
    assert sorted(o["rel_path"] for o in res["sibling_operations"]) == ["parts/bad.ini", "parts/ok.ini"]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("allow_duplicate_hash = true ; keep me", "allow_duplicate_hash = overrule ; keep me"),
        ("allow_duplicate_hash=false", "allow_duplicate_hash=overrule"),
        ("allow_duplicate_hash = ; empty", "allow_duplicate_hash = overrule ; empty"),
    ],
)
def test_ensure_overrule_rewrites_existing_non_overrule_value_in_place(reg, line: str, expected: str) -> None:
    src = _so("A", H_DEC, "9301", line)
    rep = plan_canonical_remap({"m.ini": src}, reg, ensure_overrule=True)
    out = rep["files"]["m.ini"]["new_text"]
    assert f"filter_index = 2300.2\n{expected}\n" in out
    assert out.lower().count("allow_duplicate_hash") == 1
    # Idempotent second pass.
    rep2 = plan_canonical_remap({"m.ini": out}, reg, ensure_overrule=True)
    assert rep2["files"]["m.ini"]["changed"] is False


def test_ensure_overrule_leaves_existing_overrule_and_eof_untouched(reg) -> None:
    src = f"[ShaderOverrideA]\nhash = {H_DEC}\nallow_duplicate_hash = Overrule\nfilter_index = 9301"
    rep = plan_canonical_remap({"m.ini": src}, reg, ensure_overrule=True)
    out = rep["files"]["m.ini"]["new_text"]
    assert out == src.replace("9301", "2300.2")

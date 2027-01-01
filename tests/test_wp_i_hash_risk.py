"""WP-I / Pass 8: risk classification of cross-mod shared TextureOverride hashes (synthetic data only)."""

from __future__ import annotations

from pathlib import Path

from modfix_mcp.hash_risk import (
    analyze_ini_overrides,
    attach_hash_risk,
    classify_hash,
    classify_hash_collisions,
    condition_false_by_default,
    mod_collision_risk,
    mod_unit_of,
    ranges_overlap,
)
from modfix_mcp.server import ModfixContext


def _e(file: str, first: str | None = None, count: str | None = None, section: str = "TextureOverrideX", line: int = 2) -> dict:
    d: dict = {"file": file, "section": section, "match_first_index": first, "line": line, "match_priority": None}
    if count is not None:
        d["match_index_count"] = count
    return d


# ---------------------------------------------------------------- identity / ranges


def test_mod_unit_of_nrmm_and_plain() -> None:
    u = mod_unit_of("_MANAGED_/group_18/SkinA/mod.ini")
    assert u["unit"] == "nrmm:group_18" and u["variant"] == "skina"
    assert mod_unit_of("CharMod/sub/x.ini")["unit"] == "mod:charmod"
    assert mod_unit_of("loose.ini")["unit"] == "file:loose.ini"


def test_ranges_overlap_rules() -> None:
    assert ranges_overlap(_e("a"), _e("b", "0", "100"))  # unrestricted overlaps everything
    assert ranges_overlap(_e("a", "0", "13692"), _e("b", "0", "13692"))
    assert not ranges_overlap(_e("a", "0", "100"), _e("b", "100", "50"))
    assert not ranges_overlap(_e("a", "0"), _e("b", "15000"))  # different explicit first index


def test_ranges_overlap_is_exact_match_not_interval() -> None:
    # 3DMigoto: match_first_index / match_index_count are equality filters on the draw's
    # StartIndexLocation / IndexCount, so [0,200) vs first=100 never fire on one draw.
    assert not ranges_overlap(_e("a", "0", "200"), _e("b", "100", "50"))
    assert not ranges_overlap(_e("a", "0", "200"), _e("b", "100"))
    # same first index, different explicit counts -> different draws
    assert not ranges_overlap(_e("a", "0", "200"), _e("b", "0", "300"))
    # same first index, one count unspecified -> may hit the same draw
    assert ranges_overlap(_e("a", "0", "200"), _e("b", "0"))
    # no first index on either side, counts equal / one unspecified / different
    assert ranges_overlap(_e("a", None, "13692"), _e("b", None, "13692"))
    assert ranges_overlap(_e("a", None, "13692"), _e("b"))
    assert not ranges_overlap(_e("a", None, "13692"), _e("b", None, "9000"))
    # numeric normalisation: hex / inline comment
    assert ranges_overlap(_e("a", "0x10", "8 ; body"), _e("b", "16", "8"))


def test_different_explicit_first_index_is_range_disjoint_not_co_deploy() -> None:
    entries = [_e("ModA/a.ini", "0", "200"), _e("ModB/b.ini", "100", "50")]
    r = classify_hash("31313131", entries)
    assert r["risk_class"] == "range_disjoint" and r["severity"] == "info"
    assert r["pair_classes"] == ["range_disjoint"]


def test_shared_hash_count_only_no_first_index_is_co_deploy_risk() -> None:
    # Two characters share hash 29122995, both with match_index_count = 13692 and no first index.
    entries = [
        _e("_MANAGED_/group_18/SkinA/a.ini", None, "13692"),
        _e("_MANAGED_/group_23/SkinB/b.ini", None, "13692"),
    ]
    r = classify_hash("29122995", entries)
    assert r["risk_class"] == "co_deploy_risk" and r["severity"] == "medium"
    assert "both_unrestricted" in r["reasons"]


# ---------------------------------------------------------------- classes


def test_co_deploy_risk_two_nrmm_groups_same_range() -> None:
    entries = [
        _e("_MANAGED_/group_18/SkinA/a.ini", "0", "13692"),
        _e("_MANAGED_/group_23/SkinB/b.ini", "0", "13692"),
    ]
    r = classify_hash("29122995", entries)
    assert r["risk_class"] == "co_deploy_risk"
    assert r["severity"] == "medium"
    assert "on screen at the same time" in r["advice"]
    assert "not a file bug" in r["advice"]
    assert sorted(r["mods"]) == ["group_18", "group_23"]


def test_same_group_exclusive_is_ignored() -> None:
    entries = [
        _e("_MANAGED_/group_5/Var1/a.ini", "0", "10"),
        _e("_MANAGED_/group_5/Var2/b.ini", "0", "10"),
    ]
    r = classify_hash("deadbeef", entries)
    assert r["risk_class"] == "same_group_exclusive"
    assert r["severity"] == "ignore"


def test_shared_component_threshold_configurable() -> None:
    entries = [_e(f"Char{i}/m.ini") for i in range(4)]
    r = classify_hash("7d330dbd", entries)
    assert r["risk_class"] == "shared_component" and r["severity"] == "low"
    assert r["mod_count"] == 4
    # With a higher threshold the same 4 mods fall back to a co-deploy risk
    assert classify_hash("7d330dbd", entries, shared_threshold=5)["risk_class"] == "co_deploy_risk"


def test_shared_component_escalates_when_one_skin_unisolated_or_missing_files() -> None:
    entries = [_e(f"Char{i}/m.ini", "0", str(100 + i)) for i in range(5)]
    meta = {"char2": {"namespaced": False}, "char3": {"missing_files": True}}
    r = classify_hash("151c9982", entries, mod_meta=meta)
    assert r["risk_class"] == "shared_component"
    assert r["severity"] == "medium"
    assert r["reasons"] and "char2" in r["reasons"][0] and "char3" in r["reasons"][0]


def test_shared_component_counts_variants_of_one_group_once() -> None:
    entries = [_e(f"_MANAGED_/group_1/V{i}/m.ini") for i in range(6)] + [_e("Other/m.ini")]
    r = classify_hash("290f53c8", entries)
    assert r["mod_count"] == 2
    assert r["risk_class"] == "co_deploy_risk"


def test_namespaced_safe_and_range_disjoint() -> None:
    a, b = _e("ModA/a.ini", "0", "100"), _e("ModB/b.ini", "100", "100")
    a["namespaced"] = b["namespaced"] = True
    assert classify_hash("9750205d", [a, b])["risk_class"] == "namespaced_safe"
    assert classify_hash("9750205d", [_e("ModA/a.ini", "0", "100"), _e("ModB/b.ini", "100", "100")])[
        "risk_class"
    ] == "range_disjoint"


def test_toggle_gated_from_entry_context() -> None:
    entries = [_e("UiAvatar/ui.ini", section="TextureOverrideAvatar"), _e("OtherUi/o.ini")]
    ctx = {
        "UiAvatar/ui.ini": {
            "namespaced": True,
            "sections": {
                "textureoverrideavatar": {
                    "gated": True,
                    "gated_by": [{"var": "$useRound", "default": 0.0, "persist": True}],
                }
            },
        }
    }
    r = classify_hash("aabbccdd", entries, entry_context=ctx)
    assert r["risk_class"] == "toggle_gated" and r["severity"] == "low"
    assert "$useRound" in r["advice"]


def test_same_mod_internal_two_inis() -> None:
    r = classify_hash("11112222", [_e("ModA/a.ini"), _e("ModA/b.ini")])
    assert r["risk_class"] == "same_mod_internal"


# ---------------------------------------------------------------- CST gating analysis


_UI_INI = (
    "namespace = Synthetic\\UiAvatar\n"
    "[Constants]\n"
    "global persist $useRound = 0\n"
    "global persist $useSelect = 0\n"
    "global $always = 1\n"
    "[TextureOverrideRound]\n"
    "hash = 0a0a0a0a\n"
    "if $useRound == 1\n"
    "  ps-t0 = ResourceRound\n"
    "endif\n"
    "[TextureOverrideSelect]\n"
    "hash = 0b0b0b0b\n"
    "if $useSelect\n"
    "  ps-t0 = ResourceSelect\n"
    "else\n"
    "  ps-t1 = ResourceDefault\n"
    "endif\n"
    "[TextureOverrideAlways]\n"
    "hash = 0c0c0c0c\n"
    "if $always == 1 && $useRound == 1\n"
    "  ps-t0 = ResourceBoth\n"
    "endif\n"
    "[TextureOverridePlain]\n"
    "hash = 0d0d0d0d\n"
    "ps-t0 = ResourcePlain\n"
)


def test_analyze_ini_overrides_detects_default_zero_gating() -> None:
    res = analyze_ini_overrides(_UI_INI)
    assert res["namespaced"] is True
    secs = res["sections"]
    assert secs["textureoverrideround"]["gated"] is True
    assert secs["textureoverrideround"]["gated_by"][0]["var"] == "$useRound"
    assert secs["textureoverrideround"]["gated_by"][0]["persist"] is True
    assert secs["textureoverrideselect"]["gated"] is False  # else-branch is live by default
    assert secs["textureoverridealways"]["gated"] is True  # && with a default-false conjunct
    assert secs["textureoverrideplain"]["gated"] is False


def test_condition_false_by_default_conservative() -> None:
    d = {"$a": {"var": "$a", "default": 0.0}, "$b": {"var": "$b", "default": 1.0}}
    assert condition_false_by_default("$a == 1", d) == ["$a"]
    assert condition_false_by_default("$a == 0", d) == []
    assert condition_false_by_default("$a == 1 || $b == 1", d) == []
    assert condition_false_by_default("$unknown == 1", d) == []
    assert condition_false_by_default("($a == 1 || $b) && $a", d) == []


# ---------------------------------------------------------------- summary / batch helpers


def test_classify_hash_collisions_summary_and_all_entries() -> None:
    collisions = {
        "29122995": {
            "files": ["_MANAGED_/group_18/A/a.ini", "_MANAGED_/group_23/B/b.ini"],
            "entries": [
                _e("_MANAGED_/group_18/A/a.ini", "0", "13692"),
                _e("_MANAGED_/group_23/B/b.ini", "0", "13692"),
            ],
        },
        "7d330dbd": {"files": ["C1/m.ini", "C2/m.ini"], "entries": [_e("C1/m.ini"), _e("C2/m.ini")]},
    }
    all_entries = {
        "7d330dbd": [_e("C1/m.ini"), _e("C2/m.ini"), _e("C3/m.ini", "500", "10"), _e("C4/m.ini", "900", "10")],
        "151c9982": [_e(f"C{i}/m.ini", str(i * 100), "10") for i in range(5)],
    }
    res = classify_hash_collisions(collisions, all_hash_entries=all_entries, top_n=5)
    assert res["classified"]["29122995"]["risk_class"] == "co_deploy_risk"
    assert res["classified"]["7d330dbd"]["risk_class"] == "shared_component"
    s = res["summary"]
    assert s["by_class"] == {"co_deploy_risk": 1, "shared_component": 1}
    assert s["actionable_count"] == 1
    assert s["top_hashes"][0]["hash"] == "29122995"
    assert [x["hash"] for x in s["shared_component_hashes_outside_collisions"]] == ["151c9982"]


def test_mod_collision_risk_keeps_unclassified_actionable() -> None:
    collisions = {"a": {"risk_class": "shared_component"}, "b": {"risk_class": "co_deploy_risk"}, "c": {}}
    r = mod_collision_risk(collisions, ["a", "b", "c"])
    assert r["actionable_hashes"] == ["b", "c"]
    assert r["risk_classes"] == {"shared_component": 1, "co_deploy_risk": 1, "unclassified": 1}


# ---------------------------------------------------------------- end-to-end over the real audit


def _w(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_attach_hash_risk_on_real_ini_audit_conflicts(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    big = "[TextureOverrideBody]\nhash = 29122995\nmatch_first_index = 0\nmatch_index_count = 13692\nib = ResourceIB\n"
    _w(mods / "_MANAGED_" / "group_18" / "SkinA" / "a.ini", big)
    _w(mods / "_MANAGED_" / "group_23" / "SkinB" / "b.ini", big)
    _w(mods / "_MANAGED_" / "group_18" / "SkinC" / "c.ini", big.replace("29122995", "5e5e5e5e"))
    _w(mods / "_MANAGED_" / "group_18" / "SkinD" / "d.ini", big.replace("29122995", "5e5e5e5e"))
    for i in range(4):
        _w(mods / f"Char{i}" / "m.ini", "[TextureOverrideMat]\nhash = 7d330dbd\nps-t0 = ResourceMat\n")
    _w(mods / "UiAvatar" / "ui.ini", _UI_INI.replace("0a0a0a0a", "abcdef01"))
    _w(mods / "OtherUi" / "o.ini", "[TextureOverrideIcon]\nhash = abcdef01\nps-t0 = ResourceIcon\n")

    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    audit = ctx.invoke("ini_audit_conflicts", {"mods_root": str(mods), "game_id": "zzmi"})
    assert audit["ok"] is True
    collisions = audit["data"]["hash_collisions"]
    assert "5e5e5e5e" not in collisions  # same NRMM group already excluded by the audit

    summary = attach_hash_risk(collisions, mods_root=mods)
    assert collisions["29122995"]["risk_class"] == "co_deploy_risk"
    assert collisions["7d330dbd"]["risk_class"] == "shared_component"
    assert collisions["abcdef01"]["risk_class"] == "toggle_gated"
    assert all("advice" in rec for rec in collisions.values())
    assert summary["gating_info_available"] is True
    assert summary["actionable_count"] == 1


def test_range_label_shows_count_only_filter() -> None:
    entries = [_e("ModA/a.ini", None, "13692"), _e("ModB/b.ini", None, "13692")]
    r = classify_hash("29122995", entries)
    assert "count=13692" in r["advice"] and "unrestricted" not in r["advice"]

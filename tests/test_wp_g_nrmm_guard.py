"""WP-G: NRMM managed-rewrite pollution guard (overrule downgrade + `;-;` vs backup)."""

from __future__ import annotations

import os
from pathlib import Path

from modfix_mcp import nrmm_guard as ng
from modfix_mcp.native_bridge import parse_ini_cst, render_ini_cst

BACKUP = (
    "; synthetic managed mod\r\n"
    "[ShaderOverrideModAFace]\r\n"
    "hash = 0123456789abcdef\r\n"
    "filter_index = 3100\r\n"
    "allow_duplicate_hash = overrule ; keep\r\n"
    "\r\n"
    "[ShaderOverrideModABody]\r\n"
    "hash = fedcba9876543210\r\n"
    "allow_duplicate_hash = overrule\r\n"
    "\r\n"
    "[TextureOverrideModAIB]\r\n"
    "hash = aaaabbbb\r\n"
    "if $swapvar == 1\r\n"
    "  ib = ResourceModAIB\r\n"
    "endif\r\n"
    "match_first_index = 0\r\n"
)

POLLUTED = (
    "; synthetic managed mod\r\n"
    "[ShaderOverrideModAFace]\r\n"
    "hash = 0123456789abcdef\r\n"
    "filter_index = 3100\r\n"
    "allow_duplicate_hash = true ; keep\r\n"
    "\r\n"
    "[ShaderOverrideModABody]\r\n"
    "hash = fedcba9876543210\r\n"
    "\r\n"
    "[TextureOverrideModAIB]\r\n"
    "hash = aaaabbbb\r\n"
    ";-; if $swapvar == 1\r\n"
    "  ib = ResourceModAIB\r\n"
    "endif\r\n"
    "match_first_index = 1\r\n"
)


def _managed(tmp_path: Path, active: str = POLLUTED, backup: str | None = BACKUP, backup_name: str = "mod.ini_managed_backup") -> Path:
    mod = tmp_path / "Mods" / "_MANAGED_" / "group_1" / "ModA"
    mod.mkdir(parents=True)
    ini = mod / "mod.ini"
    ini.write_bytes(active.encode("utf-8"))
    if backup is not None:
        (mod / backup_name).write_bytes(backup.encode("utf-8"))
    return ini


def test_find_backup_case_insensitive_and_managed_detection(tmp_path: Path) -> None:
    ini = _managed(tmp_path, backup_name="MOD.INI_Managed_Backup")
    found = ng.find_managed_backup(ini)
    assert found is not None and found.name == "MOD.INI_Managed_Backup"
    assert ng.is_nrmm_managed_path(ini)
    assert not ng.is_nrmm_managed_path(tmp_path / "Mods" / "ModB" / "mod.ini")


def test_find_backup_missing(tmp_path: Path) -> None:
    ini = _managed(tmp_path, backup=None)
    assert ng.find_managed_backup(ini) is None
    assert ng.lint_against_managed_backup(ini, "mod.ini") == []
    info = ng.inspect_managed_ini(ini)
    assert info["backup_found"] is False and info["polluted"] is False


def test_diff_detects_downgrade_missing_key_marker_and_other_changes() -> None:
    d = ng.diff_against_backup(POLLUTED, BACKUP)
    assert d["polluted"] is True
    kinds = {(x["section"], x["kind"]) for x in d["overrule_downgrades"]}
    assert ("ShaderOverrideModAFace", "value_changed") in kinds
    assert ("ShaderOverrideModABody", "key_missing") in kinds
    face = next(x for x in d["overrule_downgrades"] if x["kind"] == "value_changed")
    assert face["active_value"] == "true" and face["active_line"] == 5
    assert len(d["error_markers"]) == 1
    m = d["error_markers"][0]
    assert m["line"] == 12 and m["restorable"] is True
    assert m["alignment"] == "content_match"
    assert m["backup_raw"] == "if $swapvar == 1"
    # match_first_index 0 -> 1 is "another key change", summarised only
    assert d["other_key_changes"]["keys_changed"] == 1


def test_clean_ini_is_not_polluted() -> None:
    d = ng.diff_against_backup(BACKUP, BACKUP)
    assert d == {
        "overrule_downgrades": [],
        "error_markers": [],
        "other_key_changes": d["other_key_changes"],
        "polluted": False,
    }
    assert d["other_key_changes"]["total"] == 0


def test_marker_already_in_backup_is_ignored() -> None:
    text = BACKUP + ";-; legacy marker the author shipped\r\n"
    d = ng.diff_against_backup(text, text)
    assert d["error_markers"] == []


def test_nrmm_header_comment_is_not_a_marker() -> None:
    backup = "[A]\nhash = 11\n"
    active = ";-; Lines starting with ;-; are errored conditional lines\n[A]\nhash = 11\n"
    assert ng.diff_against_backup(active, backup)["error_markers"] == []


def test_positional_alignment_and_ambiguous_marker() -> None:
    backup = "[A]\nhash = 11\nif $x == 1\nrun = CommandListB\nendif\n"
    # payload differs from the backup line -> positional mapping in a same-size block
    active = "[A]\nhash = 11\n;-; if $x==1 broken\nrun = CommandListB\nendif\n"
    m = ng.diff_against_backup(active, backup)["error_markers"][0]
    assert m["alignment"] == "positional" and m["backup_raw"] == "if $x == 1"

    # inserted marker with no counterpart -> not restorable
    active2 = "[A]\nhash = 11\nif $x == 1\n;-; something nrmm added\nrun = CommandListB\nendif\n"
    m2 = ng.diff_against_backup(active2, backup)["error_markers"][0]
    assert m2["restorable"] is False and m2["alignment"] == "none"

    # two identical backup lines, one still live -> the other one is the unique match
    backup3 = "[A]\nif $x == 1\nendif\nif $x == 1\nendif\n"
    active3 = "[A]\n;-; if $x == 1\nendif\nif $x == 1\nendif\n"
    m3 = ng.diff_against_backup(active3, backup3)["error_markers"]
    assert len(m3) == 1 and m3[0]["alignment"] == "content_match" and m3[0]["backup_line"] == 2

    # both identical backup lines commented out -> ambiguous, left untouched
    active4 = "[A]\n;-; if $x == 1\nendif\n;-; if $x == 1\nendif\n"
    m4 = ng.diff_against_backup(active4, backup3)["error_markers"]
    assert len(m4) == 2 and all(x["alignment"] == "ambiguous" and not x["restorable"] for x in m4)
    plan = ng.plan_restore_nrmm_overrule(active4, "mod.ini", backup_text=backup3)
    assert plan["changed"] is False and plan["report"]["skipped_marker_lines"] == 2


def test_marker_copy_of_live_line_is_not_restored() -> None:
    backup = "[A]\nhash = 11\nrun = CommandListB\n"
    active = "[A]\nhash = 11\n;-; run = CommandListB\nrun = CommandListB\n"
    m = ng.diff_against_backup(active, backup)["error_markers"][0]
    assert m["restorable"] is False and m["alignment"] == "already_active"
    plan = ng.plan_restore_nrmm_overrule(active, "mod.ini", backup_text=backup)
    assert plan["changed"] is False


def test_lint_diagnostics(tmp_path: Path) -> None:
    ini = _managed(tmp_path)
    diags = ng.lint_against_managed_backup(ini, "mod.ini")
    ids = [d["rule_id"] for d in diags]
    assert ids.count("NRMM_OVERRULE_DOWNGRADE") == 2
    assert ids.count("NRMM_ERROR_MARKER_VS_BACKUP") == 1
    marker = next(d for d in diags if d["rule_id"] == "NRMM_ERROR_MARKER_VS_BACKUP")
    assert marker["severity"] == "error" and marker["line"] == 12
    assert all(d["file"] == "mod.ini" for d in diags)


def test_plan_restores_lossless_and_requires_confirm(tmp_path: Path) -> None:
    ini = _managed(tmp_path)
    mod_root = ini.parent
    before_backup = (mod_root / "mod.ini_managed_backup").read_bytes()
    before_active = ini.read_bytes()
    active = POLLUTED
    plan = ng.plan_restore_nrmm_overrule(active, ini, mod_root=mod_root)
    assert plan["changed"] is True
    assert plan["requires_human_confirm"] is True
    assert any("re-pollute" in n for n in plan["notes"])
    assert list(plan["extra_preconditions"]) == ["mod.ini_managed_backup"]
    new = plan["new_text"]
    assert "allow_duplicate_hash = overrule ; keep\r\n" in new
    assert "[ShaderOverrideModABody]\r\nhash = fedcba9876543210\r\nallow_duplicate_hash = overrule\r\n" in new
    assert ";-;" not in new
    assert "if $swapvar == 1\r\n  ib = ResourceModAIB" in new
    # other key changes are reported but NOT reverted
    assert "match_first_index = 1\r\n" in new
    assert plan["report"]["other_key_changes"]["keys_changed"] == 1
    # CRLF preserved everywhere; CST round-trips
    assert "\n" not in new.replace("\r\n", "")
    assert render_ini_cst(parse_ini_cst(new)) == new
    # dry run: nothing on disk changed
    assert ini.read_bytes() == before_active
    assert (mod_root / "mod.ini_managed_backup").read_bytes() == before_backup


def test_plan_is_idempotent(tmp_path: Path) -> None:
    ini = _managed(tmp_path)
    first = ng.plan_restore_nrmm_overrule(POLLUTED, ini)
    second = ng.plan_restore_nrmm_overrule(first["new_text"], ini)
    assert second["changed"] is False and second["description"] is None
    assert second["new_text"] == first["new_text"]
    assert ng.diff_against_backup(first["new_text"], BACKUP)["polluted"] is False


def test_plan_outside_managed_does_not_force_confirm(tmp_path: Path) -> None:
    mod = tmp_path / "Mods" / "ModPlain"
    mod.mkdir(parents=True)
    ini = mod / "mod.ini"
    ini.write_text(POLLUTED, encoding="utf-8")
    (mod / "mod.ini_managed_backup").write_text(BACKUP, encoding="utf-8")
    plan = ng.plan_restore_nrmm_overrule(POLLUTED, ini)
    assert plan["changed"] is True and plan["requires_human_confirm"] is False


def test_plan_without_backup_is_noop(tmp_path: Path) -> None:
    ini = _managed(tmp_path, backup=None)
    plan = ng.plan_restore_nrmm_overrule(POLLUTED, ini)
    assert plan["changed"] is False and plan["new_text"] == POLLUTED
    assert plan["requires_human_confirm"] is True
    assert any("No `mod.ini_managed_backup`" in n for n in plan["notes"])


def test_bom_and_lf_preserved() -> None:
    backup = "\ufeff[ShaderOverrideX]\nhash = 01\nallow_duplicate_hash = overrule\n"
    active = "\ufeff[ShaderOverrideX]\nhash = 01\nallow_duplicate_hash=true\n"
    plan = ng.plan_restore_nrmm_overrule(active, "mod.ini", backup_text=backup)
    assert plan["new_text"] == "\ufeff[ShaderOverrideX]\nhash = 01\nallow_duplicate_hash=overrule\n"


def test_idempotency_suffix_changes_with_repollution(tmp_path: Path) -> None:
    assert ng.nrmm_idempotency_suffix(["fix_gi_face_this"], "ab" * 32) == ""
    s1 = ng.nrmm_idempotency_suffix([ng.OP_NAME], "ab" * 32)
    s2 = ng.nrmm_idempotency_suffix([ng.OP_NAME], "cd" * 32)
    assert s1 and s2 and s1 != s2
    # NRMM re-pollutes to identical bytes: only the rewrite time differs
    ini = _managed(tmp_path)
    os.utime(ini, ns=(1_000_000_000, 1_000_000_000))
    k1 = ng.nrmm_idempotency_suffix([ng.OP_NAME], "ab" * 32, ini)
    os.utime(ini, ns=(2_000_000_000, 2_000_000_000))
    k2 = ng.nrmm_idempotency_suffix([ng.OP_NAME], "ab" * 32, ini)
    assert k1 != k2 and k1.startswith(":nrmmabab")


# --- review fix: `;-;`-commented allow_duplicate_hash must not yield the key twice --------

_CO_BACKUP = "\ufeff[ShaderOverrideX]\r\nhash = 01\r\nallow_duplicate_hash = overrule\r\nfilter_index = 5\r\n"
_CO_FIXED = "\ufeff[ShaderOverrideX]\r\nhash = 01\r\nallow_duplicate_hash = overrule\r\nfilter_index = 5\r\n"


def _active_allow_count(text: str) -> int:
    return sum(
        1
        for ln in parse_ini_cst(text)["lines"]
        if ln["kind"] == "key_value" and ln["key"].lower() == "allow_duplicate_hash"
    )


def test_commented_overrule_is_uncommented_in_place_not_duplicated() -> None:
    for payload in ("allow_duplicate_hash = overrule", "allow_duplicate_hash = true"):
        active = f"\ufeff[ShaderOverrideX]\r\nhash = 01\r\n;-; {payload}\r\nfilter_index = 5\r\n"
        d = ng.diff_against_backup(active, _CO_BACKUP)
        assert [x["kind"] for x in d["overrule_downgrades"]] == ["commented_out"]
        assert d["overrule_downgrades"][0]["active_line"] == 3
        assert d["error_markers"] == []  # not reported a second time as a marker
        plan = ng.plan_restore_nrmm_overrule(active, "mod.ini", backup_text=_CO_BACKUP)
        assert plan["new_text"] == _CO_FIXED
        assert _active_allow_count(plan["new_text"]) == 1
        r = plan["report"]
        assert r["uncommented_overrule_keys"] == 1
        assert r["inserted_overrule_keys"] == 0 and r["restored_marker_lines"] == 0
        again = ng.plan_restore_nrmm_overrule(plan["new_text"], "mod.ini", backup_text=_CO_BACKUP)
        assert again["changed"] is False and again["new_text"] == _CO_FIXED


def test_commented_overrule_keeps_inline_comment_indent_and_lf() -> None:
    backup = "[ShaderOverrideX]\nhash = 01\nallow_duplicate_hash = overrule\n"
    active = "[ShaderOverrideX]\nhash = 01\n  ;-;allow_duplicate_hash=true ; nrmm\n"
    plan = ng.plan_restore_nrmm_overrule(active, "mod.ini", backup_text=backup)
    assert plan["new_text"] == "[ShaderOverrideX]\nhash = 01\n  allow_duplicate_hash=overrule ; nrmm\n"


def test_commented_copy_next_to_active_key_is_left_alone() -> None:
    backup = "[ShaderOverrideX]\nhash = 01\nallow_duplicate_hash = overrule\n"
    active = "[ShaderOverrideX]\nhash = 01\nallow_duplicate_hash = true\n;-; allow_duplicate_hash = overrule\n"
    d = ng.diff_against_backup(active, backup)
    assert [x["kind"] for x in d["overrule_downgrades"]] == ["value_changed"]
    m = d["error_markers"][0]
    assert m["alignment"] == "superseded_by_active_key" and m["restorable"] is False
    plan = ng.plan_restore_nrmm_overrule(active, "mod.ini", backup_text=backup)
    assert _active_allow_count(plan["new_text"]) == 1
    assert plan["new_text"].endswith("allow_duplicate_hash = overrule\n;-; allow_duplicate_hash = overrule\n")


def test_commented_overrule_lint_reports_once(tmp_path: Path) -> None:
    active = "\ufeff[ShaderOverrideX]\r\nhash = 01\r\n;-; allow_duplicate_hash = overrule\r\nfilter_index = 5\r\n"
    ini = _managed(tmp_path, active=active, backup=_CO_BACKUP)
    diags = ng.lint_against_managed_backup(ini, "mod.ini")
    assert len(diags) == 1
    assert diags[0]["rule_id"] == "NRMM_OVERRULE_DOWNGRADE" and diags[0]["line"] == 3

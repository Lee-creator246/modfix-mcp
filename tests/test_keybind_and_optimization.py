"""TDD tests for Step 2 (Keybind audit & CST adaptation) and Step 3 (Optimization ops, Shader filter_index linker & CLI)."""

from __future__ import annotations

import struct
from pathlib import Path

from modfix_mcp.server import ModfixContext


def test_ini_audit_keybinds_detects_punct_global_dup_missing_and_respects_conditions(
    tmp_path: Path,
) -> None:
    mod_dir = tmp_path / "KeyMod"
    mod_dir.mkdir()
    (mod_dir / "mod.ini").write_text(
        "[Constants]\n"
        "global persist $hat = 0\n"
        "global persist $coat = 0\n"
        "global persist $tab = 0\n"
        "[KeyHat]\n"
        "condition = $active == 1\n"
        "key = no_modifiers ]\n"
        "back = Num 4\n"
        "type = cycle\n"
        "$hat = 0,1\n"
        "[KeyHudClash]\n"
        "condition = $active == 1\n"
        "key = ctrl 0\n"
        "type = cycle\n"
        "$coat = 0,1\n"
        "[KeyDupA]\n"
        "condition = $active == 1\n"
        "key = k\n"
        "type = cycle\n"
        "$coat = 0,1\n"
        "[KeyDupB]\n"
        "condition = $active == 1\n"
        "key = K\n"
        "type = cycle\n"
        "$hat = 0,1\n"
        "[KeyTab0]\n"
        "condition = $tab == 0\n"
        "key = j\n"
        "type = cycle\n"
        "$hat = 0,1\n"
        "[KeyTab1]\n"
        "condition = $tab == 1\n"
        "key = j\n"
        "type = cycle\n"
        "$coat = 0,1\n"
        "[KeyMouseClick]\n"
        "condition = $active == 1\n"
        "key = VK_LBUTTON\n"
        "type = hold\n"
        "$hat = 1\n"
        "[KeyBrokenMissing]\n"
        "condition = $active == 1\n"
        "type = cycle\n"
        "$hat = 0,1\n",
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_kb1")
    audit = ctx.invoke("ini_audit_keybinds", {"mod_root": str(mod_dir), "game_id": "zzmi"})
    assert audit["ok"] is True
    data = audit["data"]
    diags = data["diagnostics"]
    by_rule: dict[str, list[dict]] = {}
    for d in diags:
        by_rule.setdefault(d["rule_id"], []).append(d)

    # Punctuation `]` and `Num 4` caught for VK normalization
    assert "KEY_PUNCT_OR_NUMPAD_VK" in by_rule
    punct_msgs = " ".join(d["message"] for d in by_rule["KEY_PUNCT_OR_NUMPAD_VK"])
    assert "VK_OEM_6" in punct_msgs
    assert "VK_NUMPAD4" in punct_msgs

    # Global conflict `ctrl 0` caught with conflict-free replacement suggestion
    assert "KEY_GLOBAL_CONFLICT" in by_rule
    gc = by_rule["KEY_GLOBAL_CONFLICT"][0]
    assert gc["section"] == "KeyHudClash"
    assert gc.get("suggested_key")
    assert "CTRL+0" not in gc["suggested_key"].upper()

    # Duplicate in-mod key `K` with identical condition caught, while different-tab `j` is NOT flagged!
    assert "KEY_DUP_IN_MOD" in by_rule
    dup_secs = {d["section"] for d in by_rule["KEY_DUP_IN_MOD"]}
    assert "KeyDupB" in dup_secs
    assert "KeyTab0" not in dup_secs
    assert "KeyTab1" not in dup_secs

    # Missing key binding caught; mouse VK_LBUTTON is info only, never error
    assert "KEY_MISSING_BINDING" in by_rule
    assert by_rule["KEY_MISSING_BINDING"][0]["section"] == "KeyBrokenMissing"
    mouse_entry = next(k for k in data["keybinds"] if k["section"] == "KeyMouseClick")
    assert mouse_entry["is_mouse_or_gamepad"] is True


def test_cst_keybind_normalization_and_auto_remap_preserve_crlf_and_rollback(tmp_path: Path) -> None:
    mod_dir = tmp_path / "KeyPatchMod"
    mod_dir.mkdir()
    orig = (
        "\ufeff[KeyOutfit]\r\n"
        "condition = $active == 1\r\n"
        "key = no_modifiers ]\r\n"
        "back = Num 2\r\n"
        "type = cycle\r\n"
        "$v = 0,1\r\n"
        "[KeyClash]\r\n"
        "condition = $active == 1\r\n"
        "key = CTRL 7\r\n"
        "type = cycle\r\n"
        "$x = 0,1\r\n"
        "[ShaderRegexKeep.Pattern]\r\n"
        "key = ]\r\n"
    )
    ini_path = mod_dir / "mod.ini"
    ini_path.write_bytes(orig.encode("utf-8"))

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_kb2")
    h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    plan = ctx.invoke(
        "patch_plan_ini",
        {
            "cst_handle": h,
            "game_id": "zzmi",
            "operations": ["normalize_keybinds_vk", "remap_keybinds"],
        },
    )
    assert plan["ok"] is True
    assert plan["data"]["status"] == "ready"
    # Dry-run invariant: file untouched on disk
    assert ini_path.read_bytes() == orig.encode("utf-8")

    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["data"]["plan_id"]})
    assert tx["ok"] is True
    assert tx["data"]["status"] == "committed"

    updated = ini_path.read_bytes().decode("utf-8")
    assert updated.startswith("\ufeff")
    assert "\r\n" in updated
    assert "key = no_modifiers VK_OEM_6\r\n" in updated
    assert "back = VK_NUMPAD2\r\n" in updated
    # New-mod guard (WP-C): remap_keybinds without an explicit mod_verified opt-in keeps the
    # author's keys; only the lossless VK normalization is applied.
    assert "key = CTRL 7\r\n" in updated
    # Raw ShaderRegex block MUST NOT be modified!
    assert "[ShaderRegexKeep.Pattern]\r\nkey = ]\r\n" in updated

    # Re-audit after patch: zero punctuation diagnostics; the reserved CTRL+7 clash stays
    # reported (with a red-line-free suggestion) until the mod is verified and remapped.
    re_audit = ctx.invoke("ini_audit_keybinds", {"mod_root": str(mod_dir), "game_id": "zzmi"})
    rem_rules = {d["rule_id"] for d in re_audit["data"]["diagnostics"]}
    assert "KEY_PUNCT_OR_NUMPAD_VK" not in rem_rules
    assert "KEY_GLOBAL_CONFLICT" in rem_rules

    # Byte-identical rollback
    rb = ctx.invoke("tx_rollback", {"tx_id": tx["data"]["tx_id"]})
    assert rb["ok"] is True
    assert ini_path.read_bytes() == orig.encode("utf-8")


def test_optimization_ops_shader_filter_linker_and_ib_clamp(tmp_path: Path) -> None:
    mods_root = tmp_path / "Mods"
    m1 = mods_root / "_MANAGED_" / "group_20" / "ModA"
    m2 = mods_root / "_MANAGED_" / "group_14" / "ModB"
    m1.mkdir(parents=True)
    m2.mkdir(parents=True)
    (m1 / "small.ib").write_bytes(struct.pack("<6I", *range(6)))

    (m1 / "a.ini").write_text(
        "[ShaderOverrideCommon]\n"
        "hash = deadbeef12345678\n"
        "filter_index = 203\n"
        "[TextureOverrideBody]\n"
        "hash = 11112222\n"
        "if vs == 203\n"
        "  ib = ResourceSmallIB\n"
        "  drawindexed = 9, 0, 0\n"
        "endif\n"
        "analyse_options = dump_rt\n"
        "[ResourceSmallIB]\n"
        "type = Buffer\n"
        "format = R32_UINT\n"
        "filename = small.ib\n"
        "[ResourceUnusedGhost]\n"
        "filename = ghost_missing.dds\n",
        encoding="utf-8",
    )
    (m2 / "b.ini").write_text(
        "[ShaderOverrideCommonB]\n"
        "hash = deadbeef12345678\n"
        "filter_index = 777\n"
        "allow_duplicate_hash = overrule\n"
        "[TextureOverrideOther]\n"
        "hash = 33334444\n"
        "if vs == 777\n"
        "  $active = 1\n"
        "endif\n",
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_opt1")
    # 1. Cross-group shader filter_index conflict detected!
    conflicts = ctx.invoke("ini_audit_conflicts", {"mods_root": str(mods_root), "game_id": "efmi"})
    assert conflicts["ok"] is True
    fi_conf = conflicts["data"]["shader_filter_index_conflicts"]
    assert "deadbeef12345678" in fi_conf
    assert set(fi_conf["deadbeef12345678"]["distinct_filter_indices"]) == {"203", "777"}

    # 2. Apply clean_analyse_options + prune_unused_missing_resources + link_shader_filter_index + fix_ib_drawindexed_clamp on ModA
    h = ctx.invoke("ini_parse_cst", {"mod_root": str(m1), "entry_ini": "a.ini"})["data"]["cst_handle"]
    plan = ctx.invoke(
        "patch_plan_ini",
        {
            "cst_handle": h,
            "game_id": "efmi",
            "operations": [
                "clean_analyse_options",
                "prune_unused_missing_resources",
                "link_shader_filter_index",
                "fix_ib_drawindexed_clamp",
            ],
            "filter_index_map": {"deadbeef12345678": "777"},
        },
    )
    assert plan["ok"] is True
    assert plan["data"]["status"] == "ready"
    # IB clamp must require human confirmation
    assert plan["data"]["requires_human_confirm"] is True

    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["data"]["plan_id"], "human_confirmed": True})
    assert tx["ok"] is True

    patched_a = (m1 / "a.ini").read_text(encoding="utf-8")
    assert "filter_index = 777\n" in patched_a
    assert "allow_duplicate_hash = overrule\n" in patched_a
    assert "if vs == 777\n" in patched_a
    assert "; analyse_options = dump_rt\n" in patched_a
    assert "; [ResourceUnusedGhost]\n" in patched_a
    assert "drawindexed = 6, 0, 0\n" in patched_a

    # Re-audit conflicts across Mods: shader filter_index conflict MUST be 0 now!
    conflicts_after = ctx.invoke("ini_audit_conflicts", {"mods_root": str(mods_root), "game_id": "efmi"})
    assert conflicts_after["data"]["shader_filter_index_conflict_count"] == 0

    # Re-lint ModA: zero IB OOB, zero analyse_options, zero unused missing resource warnings!
    h2 = ctx.invoke("ini_parse_cst", {"mod_root": str(m1), "entry_ini": "a.ini"})["data"]["cst_handle"]
    lint2 = ctx.invoke("ini_lint_static", {"cst_handle": h2, "game_id": "efmi"})
    # EFMI INIs without `namespace =` now get a MISSING_NAMESPACE warning (user batch: 61 fixed);
    # nothing else may remain after the optimisation ops.
    assert [d["rule_id"] for d in lint2["data"]["diagnostics"]] in ([], ["MISSING_NAMESPACE"])


def test_cli_keybinds_and_optimize_end_to_end(tmp_path: Path, capsys) -> None:
    import json

    from modfix_mcp.cli import main as cli_main

    mod_dir = tmp_path / "CliOptMod"
    mod_dir.mkdir()
    ini_p = mod_dir / "mod.ini"
    ini_p.write_text(
        "[KeyToggle]\n"
        "condition = $active == 1\n"
        "key = ctrl 0\n"
        "back = ]\n"
        "type = cycle\n"
        "$v = 0,1\n"
        "[TextureOverrideBody]\n"
        "hash = 12345678\n"
        "analyse_options = dump_rt\n"
        "[ResourceDead]\n"
        "filename = dead_missing.dds\n",
        encoding="utf-8",
    )
    state_root = tmp_path / ".modfix"

    # 1. Dry-run optimize leaves disk untouched
    orig = ini_p.read_bytes()
    assert cli_main(["optimize", str(mod_dir), "--game", "zzmi", "--state-root", str(state_root)]) == 0
    out_opt_dry = json.loads(capsys.readouterr().out)
    assert out_opt_dry["mode"] == "dry_run"
    assert len(out_opt_dry["staged_plans"]) == 1
    assert ini_p.read_bytes() == orig

    # 2. Apply optimize
    assert cli_main(["optimize", str(mod_dir), "--game", "zzmi", "--apply", "--state-root", str(state_root)]) == 0
    out_opt = json.loads(capsys.readouterr().out)
    assert out_opt["mode"] == "applied"
    txt_after_opt = ini_p.read_text(encoding="utf-8")
    assert "; analyse_options = dump_rt" in txt_after_opt
    assert "; [ResourceDead]" in txt_after_opt
    assert "back = VK_OEM_6" in txt_after_opt

    # 3. Auto-adapt & apply keybinds: the new-mod guard refuses to remap an unverified mod,
    #    so nothing is staged and the author's CTRL 0 binding is kept (WP-C).
    assert (
        cli_main(
            [
                "keybinds",
                str(mod_dir),
                "--game",
                "zzmi",
                "--auto-adapt",
                "--apply",
                "--state-root",
                str(state_root),
            ]
        )
        == 0
    )
    out_kb = json.loads(capsys.readouterr().out)
    assert out_kb["mode"] == "dry_run"
    assert out_kb["staged_plans"] == []
    assert "key = ctrl 0" in ini_p.read_text(encoding="utf-8")
    kb_rules = {d["rule_id"] for d in out_kb["audit"]["diagnostics"]}
    assert "KEY_GLOBAL_CONFLICT" in kb_rules


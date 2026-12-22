"""TDD tests for lossless INI CST structure, multi-file symbols, 5-game lints, and CST conflict audit."""

from __future__ import annotations

from pathlib import Path

from modfix_mcp.native_bridge import parse_ini_cst, render_ini_cst
from modfix_mcp.server import ModfixContext


def test_cst_structured_nodes_and_byte_identical_roundtrip() -> None:
    src = (
        "\ufeffnamespace = Test\\CharA\r\n"
        "; hash = ffffffff\r\n"
        "[TextureOverrideBody]\r\n"
        "hash = 1234abcd\r\n"
        "match_first_index = 0\r\n"
        "Pool.t[0] = ref ps-t0\r\n"
        "$scale = .125 ; inline comment stays in value\r\n"
        "if $active == 1\r\n"
        "  run = CommandList\\Global\\ORFix\\ORFix\r\n"
        "  run = CommandListLocalHelper\r\n"
        "endif\r\n"
        "[ResourceBodyVB]\r\n"
        "type = Buffer\r\n"
        "stride = 40\r\n"
        "filename = Body.buf\r\n"
        "[ShaderRegexGlow.Pattern]\r\n"
        "hash = 99999999\r\n"
        "mul r0.xyz, r0.xyz, cb0[1].xyz\r\n"
    )
    doc = parse_ini_cst(src)
    assert render_ini_cst(doc) == src
    assert doc["has_utf8_bom"] is True
    assert doc["unbalanced_if_depth"] == 0

    # Key-value lines expose structured key/value/indent/eol while keeping verbatim raw
    kv_lines = [ln for ln in doc["lines"] if ln["kind"] == "key_value"]
    kv_by_key = {ln["key"].lower(): ln for ln in kv_lines}
    assert kv_by_key["hash"]["value"] == "1234abcd"
    assert kv_by_key["pool.t[0]"]["value"] == "ref ps-t0"
    assert kv_by_key["$scale"]["value"] == ".125 ; inline comment stays in value"
    assert kv_by_key["hash"]["section"] == "TextureOverrideBody"

    # ShaderRegex body lines must NOT be parsed as key_value or leak into hashes
    symbols = doc["symbols"]
    assert symbols["hashes"] == [
        {
            "hash": "1234abcd",
            "section": "TextureOverrideBody",
            "section_kind": "texture_override",
            "match_first_index": "0",
            "line": 4,
        }
    ]
    assert "Body.buf" in symbols["filenames_referenced"]
    assert "CommandListLocalHelper" in symbols["commandlists_called"]
    assert "CommandList\\Global\\ORFix\\ORFix" in symbols["commandlists_called"]
    assert "ResourceBodyVB" in symbols["resources_defined"]


def test_ini_lint_universal_missing_files_undefined_refs_and_duplicate_sections(tmp_path: Path) -> None:
    mod_dir = tmp_path / "BrokenMod"
    mod_dir.mkdir()
    (mod_dir / "exists.buf").write_bytes(b"\x00" * 40)
    (mod_dir / "mod.ini").write_text(
        "[TextureOverrideBody]\n"
        "hash = aabbccdd\n"
        "vb0 = ResourceMissingVB\n"
        "vb1 = ResourceMissingFile\n"
        "run = CommandListMissingLocal\n"
        "run = CommandList\\Global\\ORFix\\ORFix\n"
        "[ResourceExists]\n"
        "type = Buffer\n"
        "filename = exists.buf\n"
        "[ResourceMissingFile]\n"
        "type = Buffer\n"
        "filename = does_not_exist.buf\n"
        "[TextureOverrideBody]\n"
        "hash = aabbccdd\n",
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "mod.ini"})
    assert parsed["ok"] is True
    cst_h = parsed["data"]["cst_handle"]

    lint = ctx.invoke("ini_lint_static", {"cst_handle": cst_h, "game_id": "gimi"})
    rules = {d["rule_id"] for d in lint["data"]["diagnostics"]}
    assert "INI_MISSING_REFERENCED_FILE" in rules
    assert "INI_UNDEFINED_COMMANDLIST" in rules
    assert "INI_UNDEFINED_RESOURCE" in rules
    assert "INI_DUPLICATE_SECTION" in rules

    # Global namespaced CommandList\Global\ORFix\ORFix must NOT trigger undefined commandlist
    undef_msgs = [
        d["message"] for d in lint["data"]["diagnostics"] if d["rule_id"] == "INI_UNDEFINED_COMMANDLIST"
    ]
    assert all("ORFix" not in msg for msg in undef_msgs)
    assert any("CommandListMissingLocal" in msg for msg in undef_msgs)


def test_ini_lint_static_gimi_srmi_zzmi_wwmi_efmi_rules(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")

    # 1. GIMI: Face ps-t0 legacy, Face ORFix ban, TexFx before ORFix, slot mismatch
    gimi_dir = tmp_path / "gimi_mod"
    gimi_dir.mkdir()
    (gimi_dir / "mod.ini").write_text(
        "[TextureOverrideCharFaceHeadDiffuse]\n"
        "hash = 11111111\n"
        "ps-t0 = ResourceCharFaceHeadDiffuse\n"
        "run = CommandList\\global\\ORFix\\ORFix\n"
        "[TextureOverrideCharBody]\n"
        "hash = 22222222\n"
        "ps-t0 = ResourceCharBodyDiffuse\n"
        "ps-t1 = ResourceCharBodyLightMap\n"
        "run = CommandList\\TexFx\\T.0\n"
        "run = CommandList\\global\\ORFix\\ORFix\n"
        "[ResourceCharFaceHeadDiffuse]\n"
        "[ResourceCharBodyDiffuse]\n"
        "[ResourceCharBodyLightMap]\n",
        encoding="utf-8",
    )
    h_gimi = ctx.invoke("ini_parse_cst", {"mod_root": str(gimi_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    gimi_rules = {
        d["rule_id"]
        for d in ctx.invoke("ini_lint_static", {"cst_handle": h_gimi, "game_id": "gimi"})["data"]["diagnostics"]
    }
    assert "GIMI_NO_ORFIX_ON_FACE" in gimi_rules
    assert "GIMI_FACE_PS_T0_LEGACY" in gimi_rules
    assert "GIMI_TEXFX_BEFORE_ORFIX" in gimi_rules
    assert "GIMI_ORFIX_SLOT_MISMATCH" in gimi_rules

    # 2. SRMI 3.2+: active Position override + missing draw_type
    srmi_dir = tmp_path / "srmi_mod"
    srmi_dir.mkdir()
    (srmi_dir / "mod.ini").write_text(
        "[TextureOverrideKafkaPosition]\n"
        "hash = 33333333\n"
        "vb0 = ResourceKafkaPosition\n"
        "$active = 1\n"
        "[ResourceKafkaPosition]\n"
        "type = Buffer\n"
        "stride = 40\n",
        encoding="utf-8",
    )
    h_srmi = ctx.invoke("ini_parse_cst", {"mod_root": str(srmi_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    srmi_rules = {
        d["rule_id"]
        for d in ctx.invoke("ini_lint_static", {"cst_handle": h_srmi, "game_id": "srmi"})["data"]["diagnostics"]
    }
    assert "SRMI_3_2_POSITION_OVERRIDE_ACTIVE" in srmi_rules

    # 3. ZZMI: missing ref on Resource\ZZMI\* + legacy ps-t7 conflict with SlotFix
    zzmi_dir = tmp_path / "zzmi_mod"
    zzmi_dir.mkdir()
    (zzmi_dir / "mod.ini").write_text(
        "[TextureOverrideEllenBody]\n"
        "hash = 44444444\n"
        "Resource\\ZZMI\\Diffuse = ResourceEllenDiffuse\n"
        "ps-t7 = ResourceOldGlow\n"
        "run = CommandList\\ZZMI\\SetTextures\n"
        "[ResourceEllenDiffuse]\n"
        "[ResourceOldGlow]\n",
        encoding="utf-8",
    )
    h_zzmi = ctx.invoke("ini_parse_cst", {"mod_root": str(zzmi_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    zzmi_rules = {
        d["rule_id"]
        for d in ctx.invoke("ini_lint_static", {"cst_handle": h_zzmi, "game_id": "zzmi"})["data"]["diagnostics"]
    }
    assert "ZZMI_SLOTFIX_MISSING_REF" in zzmi_rules
    assert "ZZMI_LEGACY_19291_PST7_CONFLICT" in zzmi_rules

    # 4. WWMI: Blender 4.2 export warning
    wwmi_dir = tmp_path / "wwmi_mod"
    wwmi_dir.mkdir()
    (wwmi_dir / "mod.ini").write_text(
        "; Exported with WWMI Tools (Blender 4.2.1)\n"
        "[TextureOverrideRover]\n"
        "hash = 55555555\n",
        encoding="utf-8",
    )
    h_wwmi = ctx.invoke("ini_parse_cst", {"mod_root": str(wwmi_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    wwmi_rules = {
        d["rule_id"]
        for d in ctx.invoke("ini_lint_static", {"cst_handle": h_wwmi, "game_id": "wwmi"})["data"]["diagnostics"]
    }
    assert "WWMI_BLENDER_4_2_EXPORT_WARNING" in wwmi_rules

    # 5. EFMI: nonzero base_vertex_location in EFMITTL call
    efmi_dir = tmp_path / "efmi_mod"
    efmi_dir.mkdir()
    (efmi_dir / "mod.ini").write_text(
        "[TextureOverrideEndfieldChar]\n"
        "hash = 66666666\n"
        "run = CommandList\\EFMITTL\\Draw\n"
        "drawindexed = 1200, 0, 128\n",
        encoding="utf-8",
    )
    h_efmi = ctx.invoke("ini_parse_cst", {"mod_root": str(efmi_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    efmi_rules = {
        d["rule_id"]
        for d in ctx.invoke("ini_lint_static", {"cst_handle": h_efmi, "game_id": "efmi"})["data"]["diagnostics"]
    }
    assert "EFMI_NONZERO_BASE_VERTEX_LOCATION" in efmi_rules


def test_ini_audit_conflicts_respects_cst_comments_match_first_index_and_markers(tmp_path: Path) -> None:
    mods_root = tmp_path / "Mods"
    (mods_root / "ModA").mkdir(parents=True)
    (mods_root / "ModB").mkdir(parents=True)
    (mods_root / "DISABLED_OldMod").mkdir(parents=True)

    # Real collision: deadbeef both match_first_index = 0
    # Non-collision: cafebabe disjoint match_first_index (0 vs 15000)
    # Ignored: commented ;hash = 77777777 and ShaderRegex hash = 88888888
    (mods_root / "ModA" / "a.ini").write_text(
        "[TextureOverrideHead]\n"
        "hash = deadbeef\n"
        "match_first_index = 0\n"
        "[TextureOverridePartA]\n"
        "hash = cafebabe\n"
        "match_first_index = 0\n"
        "; hash = 77777777\n"
        "[ShaderRegexA.Pattern]\n"
        "hash = 88888888\n",
        encoding="utf-8",
    )
    (mods_root / "ModB" / "b.ini").write_text(
        "[TextureOverrideHeadConflict]\n"
        "hash = deadbeef\n"
        "match_first_index = 0\n"
        "[TextureOverridePartB]\n"
        "hash = cafebabe\n"
        "match_first_index = 15000\n"
        "[TextureOverrideCommentedOnly]\n"
        "hash = 77777777\n"
        "[TextureOverrideRegexOnly]\n"
        "hash = 88888888\n",
        encoding="utf-8",
    )
    # Manager marker & DISABLED folder must be ignored
    (mods_root / "ModB" / "manager_group.ini").write_text(
        "[TextureOverrideMgr]\nhash = deadbeef\n", encoding="utf-8"
    )
    (mods_root / "DISABLED_OldMod" / "old.ini").write_text(
        "[TextureOverrideOld]\nhash = deadbeef\nmatch_first_index = 0\n", encoding="utf-8"
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    audit = ctx.invoke("ini_audit_conflicts", {"mods_root": str(mods_root), "game_id": "gimi"})
    assert audit["ok"] is True
    collisions = audit["data"]["hash_collisions"]
    assert "deadbeef" in collisions
    assert "cafebabe" not in collisions
    assert "77777777" not in collisions
    assert "88888888" not in collisions
    # Verify DISABLED_OldMod and manager_group.ini are not blamed
    files_for_deadbeef = collisions["deadbeef"]["files"]
    assert sorted(files_for_deadbeef) == ["ModA/a.ini", "ModB/b.ini"]
    assert audit["data"]["multi_active_ini_dirs"] == {}

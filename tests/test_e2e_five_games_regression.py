"""Track A end-to-end regression suite using sanitized realistic 5-game Mod fixtures
(GIMI, SRMI 3.2+, ZZMI, WWMI, EFMI), conflict audit precision, and workspace artifact detection.
"""

from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path

from modfix_mcp.server import ModfixContext


def _make_minimal_dx10_dds(dxgi_format: int = 99) -> bytes:
    """Create a valid 148+16 byte DX10 DDS file (4x4 BC7)."""
    header = bytearray(128)
    header[0:4] = b"DDS "
    struct.pack_into("<I", header, 4, 124)  # dwSize
    struct.pack_into("<I", header, 8, 0x1 | 0x2 | 0x4 | 0x1000)  # dwFlags
    struct.pack_into("<I", header, 12, 4)  # height
    struct.pack_into("<I", header, 16, 4)  # width
    struct.pack_into("<I", header, 28, 1)  # mipMapCount
    struct.pack_into("<I", header, 76, 32)  # ddspf.dwSize
    struct.pack_into("<I", header, 80, 0x4)  # DDPF_FOURCC
    header[84:88] = b"DX10"
    dx10 = struct.pack("<IIIII", dxgi_format, 3, 0, 1, 0)
    return bytes(header) + dx10 + (b"\x00" * 16)


def test_e2e_gimi_sanitized_character_mod_closed_loop(tmp_path: Path) -> None:
    mod_dir = tmp_path / "GIMI_CharA_Outfit"
    mod_dir.mkdir()
    (mod_dir / "CharAFaceHeadDiffuse.dds").write_bytes(_make_minimal_dx10_dds(99))
    (mod_dir / "CharABodyDiffuse.dds").write_bytes(_make_minimal_dx10_dds(99))
    (mod_dir / "CharABodyLightMap.dds").write_bytes(_make_minimal_dx10_dds(98))
    (mod_dir / "CharABodyNormalMap.dds").write_bytes(_make_minimal_dx10_dds(98))

    orig_ini = (
        "\ufeff; Sanitized GIMI Character Mod\r\n"
        "namespace = GIMI\\CharA\r\n"
        "[TextureOverrideCharAFaceHeadDiffuse]\r\n"
        "hash = 1a2b3c4d\r\n"
        "ps-t0 = ResourceCharAFaceHeadDiffuse\r\n"
        "run = CommandList\\Global\\ORFix\\ORFix\r\n"
        "\r\n"
        "[TextureOverrideCharABody]\r\n"
        "hash = 5e6f7a8b\r\n"
        "match_first_index = 0\r\n"
        "ps-t0 = ResourceCharABodyNormalMap\r\n"
        "ps-t1 = ResourceCharABodyDiffuse\r\n"
        "ps-t2 = ResourceCharABodyLightMap\r\n"
        "run = CommandList\\TexFx\\T.0\r\n"
        "run = CommandList\\Global\\ORFix\\ORFix\r\n"
        "\r\n"
        "[ShaderRegexOutline.Pattern]\r\n"
        "mul r0.xyz, r0.xyz, cb0[1].xyz\r\n"
        "\r\n"
        "[ResourceCharAFaceHeadDiffuse]\r\n"
        "filename = CharAFaceHeadDiffuse.dds\r\n"
        "[ResourceCharABodyNormalMap]\r\n"
        "filename = CharABodyNormalMap.dds\r\n"
        "[ResourceCharABodyDiffuse]\r\n"
        "filename = CharABodyDiffuse.dds\r\n"
        "[ResourceCharABodyLightMap]\r\n"
        "filename = CharABodyLightMap.dds\r\n"
    )
    ini_path = mod_dir / "CharA.ini"
    ini_path.write_bytes(orig_ini.encode("utf-8"))

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="e2e_gimi")
    scan = ctx.invoke("mod_scan_workspace", {"mod_root": str(mod_dir)})
    assert scan["ok"] is True
    assert scan["data"]["game_id"] == "gimi"
    assert scan["data"]["protection_status"] == "clean"

    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "CharA.ini"})
    cst_h = parsed["data"]["cst_handle"]
    assert parsed["data"]["roundtrip_byte_identical"] is True

    lint = ctx.invoke("ini_lint_static", {"cst_handle": cst_h, "game_id": "gimi"})
    rule_ids = {d["rule_id"] for d in lint["data"]["diagnostics"]}
    assert {"GIMI_NO_ORFIX_ON_FACE", "GIMI_FACE_PS_T0_LEGACY", "GIMI_TEXFX_BEFORE_ORFIX"} <= rule_ids

    plan = ctx.invoke(
        "patch_plan_ini",
        {
            "cst_handle": cst_h,
            "game_id": "gimi",
            "operations": ["fix_gi_face_this", "remove_face_orfix", "fix_gi_texfx_order"],
        },
    )
    assert plan["data"]["status"] == "ready"
    # Dry-run invariant: file untouched on disk
    assert ini_path.read_bytes() == orig_ini.encode("utf-8")

    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["data"]["plan_id"]})
    assert tx["data"]["status"] == "committed"
    patched_text = ini_path.read_bytes().decode("utf-8")
    assert patched_text.startswith("\ufeff")
    assert "\r\n" in patched_text
    assert "mul r0.xyz, r0.xyz, cb0[1].xyz" in patched_text
    assert "this = ResourceCharAFaceHeadDiffuse" in patched_text

    verify = ctx.invoke(
        "verify_static_gate",
        {
            "mod_root": str(mod_dir),
            "entry_ini": "CharA.ini",
            "tx_id": tx["data"]["tx_id"],
            "game_id": "gimi",
            "recheck_operations": ["fix_gi_face_this", "remove_face_orfix", "fix_gi_texfx_order"],
        },
    )
    assert verify["ok"] is True
    assert verify["data"]["static_verified"] is True
    assert verify["data"]["render_verified"] is False
    assert verify["data"]["cst_roundtrip_clean"] is True
    assert verify["data"]["idempotency_recheck_noop"] is True

    rb = ctx.invoke("tx_rollback", {"tx_id": tx["data"]["tx_id"]})
    assert rb["ok"] is True
    assert ini_path.read_bytes() == orig_ini.encode("utf-8")


def test_e2e_srmi_3_2_cs_draw_type_and_active_migration_closed_loop(tmp_path: Path) -> None:
    mod_dir = tmp_path / "SRMI_CharB_3_2"
    mod_dir.mkdir()
    (mod_dir / "CharBPosition.buf").write_bytes(b"\x00" * 40)
    (mod_dir / "CharBBlend.buf").write_bytes(b"\x00" * 32)

    orig_ini = (
        "[Constants]\n"
        "global $active = 0\n"
        "[TextureOverrideCharBPosition]\n"
        "hash = 1111aaaa\n"
        "vb0 = ResourceCharBPosition\n"
        "$active = 1\n"
        "\n"
        "[TextureOverrideCharBPositionCS]\n"
        "hash = 2222bbbb\n"
        "cs-t0 = ResourceCharBPosition\n"
        "\n"
        "[TextureOverrideCharBBlendCS]\n"
        "hash = 3333cccc\n"
        "draw_type = 3\n"
        "cs-t1 = ResourceCharBBlend\n"
        "\n"
        "[TextureOverrideCharBBlend]\n"
        "hash = 4444dddd\n"
        "vb1 = ResourceCharBBlend\n"
        "\n"
        "[ResourceCharBPosition]\n"
        "type = Buffer\n"
        "stride = 40\n"
        "filename = CharBPosition.buf\n"
        "[ResourceCharBBlend]\n"
        "type = Buffer\n"
        "stride = 32\n"
        "filename = CharBBlend.buf\n"
    )
    ini_path = mod_dir / "CharB.ini"
    ini_path.write_text(orig_ini, encoding="utf-8")

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="e2e_srmi")
    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "CharB.ini"})
    cst_h = parsed["data"]["cst_handle"]

    lint = ctx.invoke("ini_lint_static", {"cst_handle": cst_h, "game_id": "srmi"})
    rule_ids = {d["rule_id"] for d in lint["data"]["diagnostics"]}
    assert "SRMI_3_2_POSITION_OVERRIDE_ACTIVE" in rule_ids
    assert "SRMI_3_2_ACTIVE_FLAG_IN_POSITION" in rule_ids
    assert "SRMI_3_2_CS_MISSING_DRAW_TYPE" in rule_ids
    assert "SRMI_3_2_CS_DRAW_TYPE_INVALID" in rule_ids

    plan = ctx.invoke(
        "patch_plan_ini",
        {
            "cst_handle": cst_h,
            "game_id": "srmi",
            "operations": ["fix_srmi_3_2_position", "fix_srmi_3_2_cs_draw_type"],
        },
    )
    assert plan["data"]["status"] == "ready"
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["data"]["plan_id"]})
    assert tx["data"]["status"] == "committed"

    patched = ini_path.read_text(encoding="utf-8")
    assert "; [TextureOverrideCharBPosition]" in patched
    assert "draw_type = 1" in patched
    assert "draw_type = 3" not in patched
    # Verify $active was migrated into Blend section
    blend_idx = patched.index("[TextureOverrideCharBBlend]")
    assert "$active = 1" in patched[blend_idx:]

    verify = ctx.invoke(
        "verify_static_gate",
        {
            "mod_root": str(mod_dir),
            "entry_ini": "CharB.ini",
            "tx_id": tx["data"]["tx_id"],
            "game_id": "srmi",
            "recheck_operations": ["fix_srmi_3_2_position", "fix_srmi_3_2_cs_draw_type"],
        },
    )
    assert verify["ok"] is True
    assert verify["data"]["static_verified"] is True
    assert verify["data"]["render_verified"] is False
    assert verify["data"]["idempotency_recheck_noop"] is True

    # Re-planning same ops on patched file must be NO_OP
    parsed2 = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "CharB.ini"})
    plan2 = ctx.invoke(
        "patch_plan_ini",
        {
            "cst_handle": parsed2["data"]["cst_handle"],
            "game_id": "srmi",
            "operations": ["fix_srmi_3_2_position", "fix_srmi_3_2_cs_draw_type"],
        },
    )
    assert plan2["data"]["status"] == "no_op"

    ctx.invoke("tx_rollback", {"tx_id": tx["data"]["tx_id"]})
    assert ini_path.read_text(encoding="utf-8") == orig_ini


def test_e2e_wwmi_namespace_slot_ref_and_dual_entity_limit(tmp_path: Path) -> None:
    mod_dir = tmp_path / "WWMI_CharC"
    mod_dir.mkdir()
    (mod_dir / "CharCDiffuse.dds").write_bytes(_make_minimal_dx10_dds(99))

    orig_ini = (
        "; Exported with WWMI Tools (Blender 4.2.3)\n"
        "[TextureOverrideEntityA]\n"
        "hash = aaaa1111\n"
        "Resource\\WWMI\\CustomTexture0 = ResourceCharCDiffuse\n"
        "run = CommandList\\WWMI\\SetMergedSkeleton\n"
        "\n"
        "[TextureOverrideEntityB]\n"
        "hash = bbbb2222\n"
        "Resource\\WWMIv1\\CustomTexture1 = ResourceCharCDiffuse\n"
        "run = CommandList\\WWMIv1\\SetMergedSkeleton\n"
        "\n"
        "[ResourceCharCDiffuse]\n"
        "filename = CharCDiffuse.dds\n"
    )
    ini_path = mod_dir / "CharC.ini"
    ini_path.write_text(orig_ini, encoding="utf-8")

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="e2e_wwmi")
    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "CharC.ini"})
    cst_h = parsed["data"]["cst_handle"]

    lint = ctx.invoke("ini_lint_static", {"cst_handle": cst_h, "game_id": "wwmi"})
    rule_ids = {d["rule_id"] for d in lint["data"]["diagnostics"]}
    assert "WWMI_BLENDER_4_2_EXPORT_WARNING" in rule_ids
    assert "WWMI_LEGACY_NAMESPACE" in rule_ids
    assert "WWMI_SLOT_MISSING_REF" in rule_ids
    assert "WWMI_MERGED_SKELETON_DUAL_ENTITY_LIMIT" in rule_ids

    plan = ctx.invoke(
        "patch_plan_ini",
        {
            "cst_handle": cst_h,
            "game_id": "wwmi",
            "operations": ["fix_wwmi_v1_namespace", "fix_wwmi_slot_ref"],
        },
    )
    assert plan["data"]["status"] == "ready"
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["data"]["plan_id"]})
    assert tx["data"]["status"] == "committed"

    patched = ini_path.read_text(encoding="utf-8")
    assert "CommandList\\WWMIv1\\SetMergedSkeleton" in patched
    assert "Resource\\WWMIv1\\CustomTexture0 = ref ResourceCharCDiffuse" in patched
    assert "Resource\\WWMIv1\\CustomTexture1 = ref ResourceCharCDiffuse" in patched

    verify = ctx.invoke(
        "verify_static_gate",
        {
            "mod_root": str(mod_dir),
            "entry_ini": "CharC.ini",
            "tx_id": tx["data"]["tx_id"],
            "game_id": "wwmi",
            "recheck_operations": ["fix_wwmi_v1_namespace", "fix_wwmi_slot_ref"],
        },
    )
    assert verify["ok"] is True
    assert verify["data"]["static_verified"] is True
    assert verify["data"]["render_verified"] is False
    assert verify["data"]["idempotency_recheck_noop"] is True

    ctx.invoke("tx_rollback", {"tx_id": tx["data"]["tx_id"]})
    assert ini_path.read_text(encoding="utf-8") == orig_ini


def test_e2e_efmi_black_mod_fix_nvidia_bones_and_crossib_vb2_stride(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="e2e_efmi")

    # Part 1: Merged skeleton mod with Intel RWBuffer, NVIDIA ResourceConfigWithBones, and obsolete BlackModFix
    mod_dir = tmp_path / "EFMI_CharD_Merged"
    mod_dir.mkdir()
    orig_ini = (
        "; Includes EFMI 1.3 Black Mod Fix\n"
        "[TextureOverrideCharD]\n"
        "hash = cccc3333\n"
        "run = CommandListBlackModFix\n"
        "\n"
        "[CommandListBlackModFix]\n"
        "ps-t0 = null\n"
        "\n"
        "[ResourceMergedSkeletonDataRW]\n"
        "type = RWBuffer\n"
        "format = R32G32B32A32_FLOAT\n"
        "\n"
        "[ResourceConfigWithBones]\n"
        "type = RWStructuredBuffer\n"
        "stride = 16\n"
    )
    ini_path = mod_dir / "CharD.ini"
    ini_path.write_text(orig_ini, encoding="utf-8")

    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "CharD.ini"})
    cst_h = parsed["data"]["cst_handle"]

    lint_nv = ctx.invoke("ini_lint_static", {"cst_handle": cst_h, "game_id": "efmi", "gpu_vendor": "nvidia"})
    diags_by_rule = {d["rule_id"]: d for d in lint_nv["data"]["diagnostics"]}
    assert "EFMI_OBSOLETE_BLACK_MOD_FIX" in diags_by_rule
    assert "EFMI_NVIDIA_CONFIG_WITH_BONES_TYPE" in diags_by_rule
    assert diags_by_rule["EFMI_NVIDIA_CONFIG_WITH_BONES_TYPE"]["severity"] == "error"
    assert "EFMI_INTEL_RWSTRUCTUREDBUFFER" in diags_by_rule

    plan = ctx.invoke(
        "patch_plan_ini",
        {
            "cst_handle": cst_h,
            "game_id": "efmi",
            "operations": [
                "fix_efmi_intel_rw",
                "fix_efmi_nvidia_config_bones",
                "fix_efmi_remove_black_mod_fix",
            ],
        },
    )
    assert plan["data"]["status"] == "ready"
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["data"]["plan_id"]})
    assert tx["data"]["status"] == "committed"

    patched = ini_path.read_text(encoding="utf-8")
    assert "type = RWStructuredBuffer" in patched
    assert "type = RWBuffer" in patched
    assert "; [CommandListBlackModFix]" in patched
    assert "; run = CommandListBlackModFix" in patched

    verify = ctx.invoke(
        "verify_static_gate",
        {
            "mod_root": str(mod_dir),
            "entry_ini": "CharD.ini",
            "tx_id": tx["data"]["tx_id"],
            "game_id": "efmi",
            "gpu_vendor": "nvidia",
            "recheck_operations": [
                "fix_efmi_intel_rw",
                "fix_efmi_nvidia_config_bones",
                "fix_efmi_remove_black_mod_fix",
            ],
        },
    )
    assert verify["ok"] is True
    assert verify["data"]["static_verified"] is True
    assert verify["data"]["render_verified"] is False
    assert verify["data"]["idempotency_recheck_noop"] is True

    ctx.invoke("tx_rollback", {"tx_id": tx["data"]["tx_id"]})
    assert ini_path.read_text(encoding="utf-8") == orig_ini

    # Part 2: Non-merged cross-IB vb2 stride validation ([12, 4] valid, 20 invalid)
    cross_dir = tmp_path / "EFMI_CrossIB"
    cross_dir.mkdir()
    (cross_dir / "vb2_bad.buf").write_bytes(b"\x00" * 20)
    (cross_dir / "vb2_ok.buf").write_bytes(b"\x00" * 12)
    (cross_dir / "cross.ini").write_text(
        "[TextureOverridePartBad]\n"
        "hash = dddd4444\n"
        "vb2 = ResourceBadVB2\n"
        "[TextureOverridePartOk]\n"
        "hash = eeee5555\n"
        "vb2 = ResourceOkVB2\n"
        "[ResourceBadVB2]\n"
        "type = Buffer\n"
        "stride = 20\n"
        "filename = vb2_bad.buf\n"
        "[ResourceOkVB2]\n"
        "type = Buffer\n"
        "stride = 12\n"
        "filename = vb2_ok.buf\n",
        encoding="utf-8",
    )
    h_cross = ctx.invoke("ini_parse_cst", {"mod_root": str(cross_dir), "entry_ini": "cross.ini"})[
        "data"
    ]["cst_handle"]
    lint_cross = ctx.invoke("ini_lint_static", {"cst_handle": h_cross, "game_id": "efmi"})
    vb2_diags = [
        d for d in lint_cross["data"]["diagnostics"] if d["rule_id"] == "EFMI_CROSSIB_VB2_STRIDE_INVALID"
    ]
    assert len(vb2_diags) == 1
    assert "ResourceBadVB2" in vb2_diags[0]["message"]


def test_e2e_zzmi_closed_loop_and_conflict_audit_index_count_and_priority(tmp_path: Path) -> None:
    mods_root = tmp_path / "ZZMI_Mods"
    mod_a = mods_root / "ModA_Base"
    mod_b = mods_root / "ModB_Addon"
    mod_a.mkdir(parents=True)
    mod_b.mkdir(parents=True)
    (mod_a / "EllenDiffuse.dds").write_bytes(_make_minimal_dx10_dds(99))
    (mod_a / "OldGlow.dds").write_bytes(_make_minimal_dx10_dds(98))

    # ModA has ZZMI issues + 3 hashes:
    # - 11110000: disjoint match_index_count (3600 vs 7200) -> NO collision
    # - 22220000: same first_index/count but distinct match_priority (0 vs 10) -> priority_layered, NO collision
    # - 33330000: same first_index/count and same priority -> REAL collision
    (mod_a / "ellen.ini").write_text(
        "[TextureOverrideEllenBody]\n"
        "hash = 11110000\n"
        "match_first_index = 0\n"
        "match_index_count = 3600\n"
        "Resource\\ZZMI\\Diffuse = ResourceEllenDiffuse\n"
        "ps-t7 = ResourceOldGlow\n"
        "run = CommandList\\ZZMI\\SetTextures\n"
        "[TextureOverrideEllenLayered]\n"
        "hash = 22220000\n"
        "match_first_index = 0\n"
        "match_priority = 0\n"
        "[TextureOverrideEllenCollide]\n"
        "hash = 33330000\n"
        "match_first_index = 0\n"
        "match_index_count = 1200\n"
        "[ResourceEllenDiffuse]\n"
        "filename = EllenDiffuse.dds\n"
        "[ResourceOldGlow]\n"
        "filename = OldGlow.dds\n",
        encoding="utf-8",
    )
    (mod_b / "addon.ini").write_text(
        "[TextureOverrideEllenSubPart]\n"
        "hash = 11110000\n"
        "match_first_index = 0\n"
        "match_index_count = 7200\n"
        "[TextureOverrideEllenTexLayer]\n"
        "hash = 22220000\n"
        "match_first_index = 0\n"
        "match_priority = 10\n"
        "[TextureOverrideEllenCollideB]\n"
        "hash = 33330000\n"
        "match_first_index = 0\n"
        "match_index_count = 1200\n",
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="e2e_zzmi")
    audit = ctx.invoke("ini_audit_conflicts", {"mods_root": str(mods_root), "game_id": "zzmi"})
    assert audit["ok"] is True
    assert list(audit["data"]["hash_collisions"].keys()) == ["33330000"]
    assert "11110000" not in audit["data"]["hash_collisions"]
    assert "22220000" not in audit["data"]["hash_collisions"]
    assert "22220000" in audit["data"]["priority_layered_hashes"]

    # Closed-loop fix on ModA
    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_a), "entry_ini": "ellen.ini"})
    plan = ctx.invoke(
        "patch_plan_ini",
        {
            "cst_handle": parsed["data"]["cst_handle"],
            "game_id": "zzmi",
            "operations": ["fix_zzmi_slotfix_ref", "fix_zzmi_remove_legacy_pst7"],
        },
    )
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["data"]["plan_id"]})
    assert tx["data"]["status"] == "committed"
    verify = ctx.invoke(
        "verify_static_gate",
        {
            "mod_root": str(mod_a),
            "entry_ini": "ellen.ini",
            "tx_id": tx["data"]["tx_id"],
            "game_id": "zzmi",
            "recheck_operations": ["fix_zzmi_slotfix_ref", "fix_zzmi_remove_legacy_pst7"],
        },
    )
    assert verify["ok"] is True
    assert verify["data"]["static_verified"] is True
    assert verify["data"]["render_verified"] is False
    assert verify["data"]["idempotency_recheck_noop"] is True


def test_mod_scan_workspace_detects_encrypted_archives_and_non_idempotent_artifacts(tmp_path: Path) -> None:
    mod_dir = tmp_path / "ArchiveAndFixerMod"
    mod_dir.mkdir()

    # 1. Plain unencrypted zip (must NOT be flagged)
    plain_buf = io.BytesIO()
    with zipfile.ZipFile(plain_buf, "w") as zf:
        zf.writestr("readme.txt", "hello")
    (mod_dir / "plain_pack.zip").write_bytes(plain_buf.getvalue())

    # 2. Password-encrypted zip (flag_bits bit 0 set in local + central header)
    enc_buf = io.BytesIO()
    with zipfile.ZipFile(enc_buf, "w") as zf:
        zf.writestr("secret.ini", "[TextureOverrideX]\nhash = 12345678\n")
    raw_zip = bytearray(enc_buf.getvalue())
    # Patch general purpose bit flag in Local File Header (offset 6) and Central Directory Header
    raw_zip[6] |= 0x01
    cd_pos = raw_zip.find(b"PK\x01\x02")
    assert cd_pos != -1
    raw_zip[cd_pos + 8] |= 0x01
    (mod_dir / "locked_pack.zip").write_bytes(bytes(raw_zip))

    # 3. Password-encrypted 7z (7z magic + AES-256-SHA256 codec ID)
    (mod_dir / "locked_pack.7z").write_bytes(b"7z\xbc\xaf\x27\x1c\x00\x04" + b"\x00" * 24 + b"\x06\xf1\x07\x01")

    # 4. Known non-idempotent fixer residual artifacts (.bak, script, and INI comment footprint)
    (mod_dir / "mod.ini.bak").write_text("; old backup\n", encoding="utf-8")
    (mod_dir / "Jane.remapper.py").write_text("# remapper\n", encoding="utf-8")
    (mod_dir / "mod.ini").write_text(
        "; Fixed by universal_mod_fixer.py\n"
        "[TextureOverrideChar]\n"
        "hash = 99998888\n",
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="scan_enc")
    scan = ctx.invoke("mod_scan_workspace", {"mod_root": str(mod_dir)})
    assert scan["ok"] is True

    enc_paths = {item["path"]: item["reason"] for item in scan["data"]["encrypted_archives"]}
    assert enc_paths == {
        "locked_pack.zip": "zip_encrypted_entry",
        "locked_pack.7z": "7z_aes_encrypted",
    }
    assert "plain_pack.zip" not in enc_paths

    artifact_patterns = {(a["path"], a["pattern"]) for a in scan["data"]["non_idempotent_artifacts"]}
    assert ("mod.ini.bak", "backup_residual") in artifact_patterns
    assert ("Jane.remapper.py", "jane.remapper") in artifact_patterns
    assert ("mod.ini", "universal_mod_fixer") in artifact_patterns

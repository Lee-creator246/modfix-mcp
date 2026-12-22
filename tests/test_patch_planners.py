"""TDD tests for F5 pure dry-run planners: lossless CST INI, DDS texture, and binary buffer planners."""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path

from modfix_mcp.server import ModfixContext


def _make_dx10_dds(dxgi_format: int) -> bytes:
    hdr = bytearray(148)
    hdr[0:4] = b"DDS "
    struct.pack_into("<I", hdr, 4, 124)
    struct.pack_into("<II", hdr, 12, 4, 4)
    struct.pack_into("<I", hdr, 28, 1)
    struct.pack_into("<I", hdr, 80, 0x4)
    hdr[84:88] = b"DX10"
    struct.pack_into("<I", hdr, 128, dxgi_format)
    return bytes(hdr) + b"\xab" * 16


def test_patch_plan_ini_uses_cst_preserving_comments_shaderregex_and_all_game_ops(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")

    # 1. EFMI: keys separated by comments + ShaderRegex containing same text must NOT be mutated
    efmi_dir = tmp_path / "efmi"
    efmi_dir.mkdir()
    efmi_src = (
        "\ufeff[ResourceMergedSkeletonDataRW]\r\n"
        "; comment between keys\r\n"
        "  format = R32G32B32A32_FLOAT\r\n"
        "  type = RWBuffer\r\n"
        "[ShaderRegexKeep.Pattern]\r\n"
        "type = RWBuffer\r\n"
        "hash = 11111111\r\n"
        "[TextureOverrideBody]\r\n"
        "; hash = 11111111\r\n"
        "hash = 11111111\r\n"
    )
    (efmi_dir / "mod.ini").write_text(efmi_src, encoding="utf-8", newline="")
    orig_sha = hashlib.sha256((efmi_dir / "mod.ini").read_bytes()).hexdigest()

    h = ctx.invoke("ini_parse_cst", {"mod_root": str(efmi_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    plan_res = ctx.invoke(
        "patch_plan_ini",
        {
            "cst_handle": h,
            "game_id": "efmi",
            "operations": ["fix_efmi_intel_rw", "migrate_hashes"],
            "hash_map": {"11111111": "22222222"},
        },
    )
    assert plan_res["ok"] is True
    plan = plan_res["data"]
    assert plan["status"] == "ready"
    new_text = plan["operations"][0]["new_content_utf8"]
    # Pure dry-run: disk untouched
    assert hashlib.sha256((efmi_dir / "mod.ini").read_bytes()).hexdigest() == orig_sha
    # Preserves BOM, CRLF, comment, and ShaderRegex untouched!
    assert new_text.startswith("\ufeff")
    assert "\r\n" in new_text
    assert "; comment between keys\r\n" in new_text
    assert "  type = RWStructuredBuffer\r\n" in new_text
    assert "  stride = 16\r\n" in new_text
    assert "[ShaderRegexKeep.Pattern]\r\ntype = RWBuffer\r\nhash = 11111111\r\n" in new_text
    assert "; hash = 11111111\r\nhash = 22222222\r\n" in new_text

    # 2. GIMI TexFx reorder + ZZMI SlotFix ref & ps-t7 + SRMI 3.2 position comment-out
    gimi_dir = tmp_path / "gimi"
    gimi_dir.mkdir()
    (gimi_dir / "mod.ini").write_text(
        "[TextureOverrideBody]\n"
        "hash = aaaa0001\n"
        "ps-t0 = ResourceNormal\n"
        "run = CommandList\\TexFx\\T.0\n"
        "run = CommandList\\global\\ORFix\\ORFix\n",
        encoding="utf-8",
    )
    hg = ctx.invoke("ini_parse_cst", {"mod_root": str(gimi_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    pg = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": hg, "game_id": "gimi", "operations": ["fix_gi_texfx_order"]},
    )["data"]
    assert pg["status"] == "ready"
    out_g = pg["operations"][0]["new_content_utf8"]
    assert out_g.index("ORFix") < out_g.index("TexFx")

    zz_dir = tmp_path / "zzmi"
    zz_dir.mkdir()
    (zz_dir / "mod.ini").write_text(
        "[TextureOverrideEllen]\n"
        "Resource\\ZZMI\\Diffuse = ResourceEllenDiffuse\n"
        "ps-t7 = ResourceLegacyGlow\n"
        "run = CommandList\\ZZMI\\SetTextures\n",
        encoding="utf-8",
    )
    hz = ctx.invoke("ini_parse_cst", {"mod_root": str(zz_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    pz = ctx.invoke(
        "patch_plan_ini",
        {
            "cst_handle": hz,
            "game_id": "zzmi",
            "operations": ["fix_zzmi_slotfix_ref", "fix_zzmi_remove_legacy_pst7"],
        },
    )["data"]
    assert pz["status"] == "ready"
    out_z = pz["operations"][0]["new_content_utf8"]
    assert "Resource\\ZZMI\\Diffuse = ref ResourceEllenDiffuse" in out_z
    assert "; ps-t7 = ResourceLegacyGlow" in out_z


def test_patch_plan_texture_dx10_srgb_header_and_normal_flip_guard(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod_dir = tmp_path / "TexMod"
    mod_dir.mkdir()
    dds_path = mod_dir / "Body_Diffuse.dds"
    dds_path.write_bytes(_make_dx10_dds(98))  # BC7_UNORM (wrong linear for Diffuse!)
    orig_sha = hashlib.sha256(dds_path.read_bytes()).hexdigest()

    # 1. Dry-run DX10 sRGB header fix stages binary blob without touching disk
    res = ctx.invoke(
        "patch_plan_texture",
        {
            "mod_root": str(mod_dir),
            "rel_path": "Body_Diffuse.dds",
            "game_id": "gimi",
            "action": "fix_dx10_srgb_header",
        },
    )
    assert res["ok"] is True
    plan = res["data"]
    assert plan["status"] == "ready"
    assert hashlib.sha256(dds_path.read_bytes()).hexdigest() == orig_sha  # pure dry-run!
    op = plan["operations"][0]
    assert op["staged_blob_path"] is not None
    staged_bytes = Path(op["staged_blob_path"]).read_bytes()
    assert struct.unpack_from("<I", staged_bytes, 128)[0] == 99  # BC7_UNORM_SRGB
    assert hashlib.sha256(staged_bytes).hexdigest() == op["staged_blob_sha256"]

    # 2. Normal-map double-flip guard returns no_op when already_flipped_flag=True
    guard_res = ctx.invoke(
        "patch_plan_texture",
        {
            "mod_root": str(mod_dir),
            "rel_path": "Body_Diffuse.dds",
            "game_id": "gimi",
            "action": "plan_texconv_reencode",
            "flip_normal_green": True,
            "already_flipped_flag": True,
        },
    )
    assert guard_res["ok"] is True
    assert guard_res["data"]["status"] == "no_op"


def test_patch_plan_buffer_vg_remap_single_pass_swap_and_efmi_shapekey(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod_dir = tmp_path / "BufMod"
    mod_dir.mkdir()

    # Blend.buf with 2 vertices (stride 32): VG 1 <-> VG 2 simultaneous swap
    blend_path = mod_dir / "CharBlend.buf"
    orig_blend = struct.pack("<4f4I", 0.6, 0.4, 0.0, 0.0, 1, 2, 0, 0) + struct.pack(
        "<4f4I", 1.0, 0.0, 0.0, 0.0, 2, 0, 0, 0
    )
    blend_path.write_bytes(orig_blend)
    orig_sha = hashlib.sha256(orig_blend).hexdigest()

    res = ctx.invoke(
        "patch_plan_buffer",
        {
            "mod_root": str(mod_dir),
            "rel_path": "CharBlend.buf",
            "game_id": "zzmi",
            "action": "vg_remap",
            "stride": 32,
            "vg_map": {"1": 2, "2": 1},
        },
    )
    assert res["ok"] is True
    plan = res["data"]
    assert plan["status"] == "ready"
    assert plan["requires_human_confirm"] is True
    # Pure dry-run: original file untouched
    assert hashlib.sha256(blend_path.read_bytes()).hexdigest() == orig_sha
    staged = Path(plan["operations"][0]["staged_blob_path"]).read_bytes()
    # Verify simultaneous swap: v0 indices (2, 1, 0, 0), v1 indices (1, 0, 0, 0)
    assert struct.unpack_from("<4I", staged, 16) == (2, 1, 0, 0)
    assert struct.unpack_from("<4I", staged, 48) == (1, 0, 0, 0)

    # EFMI ShapeKey batchStart dry-run patch
    sk_path = mod_dir / "ShapeKeyBatchConfigs.buf"
    cfg = bytearray(560)
    struct.pack_into("<I", cfg, 32, 10)
    sk_path.write_bytes(bytes(cfg))
    res_sk = ctx.invoke(
        "patch_plan_buffer",
        {
            "mod_root": str(mod_dir),
            "rel_path": "ShapeKeyBatchConfigs.buf",
            "game_id": "efmi",
            "action": "fix_efmi_shapekey_batch_start",
            "stride": 560,
            "new_batch_start": 42,
        },
    )
    assert res_sk["ok"] is True
    assert res_sk["data"]["status"] == "ready"
    sk_staged = Path(res_sk["data"]["operations"][0]["staged_blob_path"]).read_bytes()
    assert struct.unpack_from("<I", sk_staged, 32)[0] == 42

"""TDD tests for F3 static asset inspectors: DDS CRC32C/mip0-2/BC1/color-space, binary buffers, DXBC/ASM shaders, chained hash lookup."""

from __future__ import annotations

import json
import struct
from pathlib import Path

from modfix_mcp.server import ModfixContext


def _build_dds_dx10(width: int, height: int, mip_count: int, dxgi_format: int, payload: bytes) -> bytes:
    header = bytearray(148)
    header[0:4] = b"DDS "
    struct.pack_into("<I", header, 4, 124)
    struct.pack_into("<II", header, 12, height, width)
    struct.pack_into("<I", header, 28, mip_count)
    struct.pack_into("<I", header, 80, 0x4)  # DDPF_FOURCC
    header[84:88] = b"DX10"
    struct.pack_into("<I", header, 128, dxgi_format)
    return bytes(header) + payload


def _build_minimal_dxbc_with_rdef_and_isgn() -> bytes:
    """Build a valid minimal DXBC binary with RDEF (cb0 + t0 + t1) and ISGN (POSITION0)."""
    # Build RDEF chunk body:
    # Header (28 bytes): cb_count, cb_offset, rb_count, rb_offset, target_ver, flags, creator_offset
    # Strings at end of RDEF
    # 1 constant buffer: "cbPerObject" with 1 var "gWorld" (offset 0, size 64)
    # 2 resource bindings: "cbPerObject" (type=0 CBUFFER, bind=0), "DiffuseTex" (type=2 TEXTURE, bind=1)
    rdef = bytearray(28)
    cb_offset = 28
    # 1 CB descriptor = 24 bytes -> 28..52
    var_offset = 52
    # 1 Var descriptor = 24 bytes -> 52..76
    rb_offset = 76
    # 2 RB descriptors = 2 * 32 = 64 bytes -> 76..140
    str_base = 140
    cb_name_off = str_base
    var_name_off = cb_name_off + len(b"cbPerObject\x00")
    tex_name_off = var_name_off + len(b"gWorld\x00")
    creator_off = tex_name_off + len(b"DiffuseTex\x00")
    strings = b"cbPerObject\x00gWorld\x00DiffuseTex\x00modfix_test\x00"

    # target_ver: ps_5_0 -> type 0xFFFF (PS), major 5, minor 0 => (0xFFFF << 16) | (5 << 8) | 0
    struct.pack_into("<IIIIIII", rdef, 0, 1, cb_offset, 2, rb_offset, 0xFFFF0500, 0, creator_off)
    cb_desc = struct.pack("<IIIIII", cb_name_off, 1, var_offset, 64, 0, 0)
    var_desc = struct.pack("<IIIIII", var_name_off, 0, 64, 0, 0, 0)
    rb0 = struct.pack("<IIIIIIII", cb_name_off, 0, 0, 0, 0, 0, 1, 0)  # CBUFFER bind=0
    rb1 = struct.pack("<IIIIIIII", tex_name_off, 2, 5, 3, 1, 1, 1, 0)  # TEXTURE bind=1
    rdef_body = bytes(rdef) + cb_desc + var_desc + rb0 + rb1 + strings

    # Build ISGN chunk body: count=1, unknown=8, element(24B): name_off, sem_idx, sys_val, comp_type, reg, mask/rw
    isgn_str_off = 8 + 24
    isgn_body = (
        struct.pack("<II", 1, 8)
        + struct.pack("<IIIIII", isgn_str_off, 0, 0, 3, 0, 0x0F0F)
        + b"POSITION\x00"
    )

    chunks = [(b"RDEF", rdef_body), (b"ISGN", isgn_body)]
    header_size = 32 + 4 * len(chunks)
    offsets: list[int] = []
    cur = header_size
    chunk_blobs: list[bytes] = []
    for tag, body in chunks:
        offsets.append(cur)
        blob = tag + struct.pack("<I", len(body)) + body
        chunk_blobs.append(blob)
        cur += len(blob)

    dxbc = bytearray(32)
    dxbc[0:4] = b"DXBC"
    # bytes 4..20 = md5 (zeros ok for parser)
    struct.pack_into("<III", dxbc, 20, 1, cur, len(chunks))
    for off in offsets:
        dxbc.extend(struct.pack("<I", off))
    for blob in chunk_blobs:
        dxbc.extend(blob)
    return bytes(dxbc)


def test_dds_crc32c_mip_hashes_bc1_alpha_and_color_space_contract(tmp_path: Path) -> None:
    from modfix_mcp.dds_inspect import crc32c

    # Standard Castagnoli CRC32C check value for ASCII "123456789"
    assert crc32c(b"123456789") == 0xE3069283

    # 1. BC1 8x8 with 3 mips (mip0=32B, mip1=8B, mip2=8B -> 48B) and 1-bit punch-through alpha in block 0
    # Block 0: c0=0x0001 <= c1=0x0002, indices has 0b11 in lowest 2 bits -> punch-through alpha!
    mip0 = struct.pack("<HHI", 1, 2, 0x00000003) + b"\x00" * 24
    mip1 = b"\x11" * 8
    mip2 = b"\x22" * 8
    bc1_file = tmp_path / "Char_Diffuse.dds"
    bc1_file.write_bytes(_build_dds_dx10(8, 8, 3, 71, mip0 + mip1 + mip2))  # BC1_UNORM (linear!)

    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    res = ctx.invoke("tex_inspect_dds", {"file_paths": [str(bc1_file)], "game_id": "gimi"})
    assert res["ok"] is True
    t0 = res["data"]["textures"][0]
    assert t0["payload_crc32c"] == crc32c(mip0 + mip1 + mip2)
    assert t0["mip_crc32c"]["mip0"] == crc32c(mip0)
    assert t0["mip_crc32c"]["mip1"] == crc32c(mip1)
    assert t0["mip_crc32c"]["mip2"] == crc32c(mip2)
    assert t0["truncated_payload"] is False
    assert t0["bc1_has_punchthrough_alpha"] is True
    # Diffuse is BC1_UNORM (linear) instead of expected BC7_UNORM_SRGB for GIMI -> flagged!
    assert len(t0["color_space_violations"]) >= 1


def test_buf_inspect_binary_position_blend_ib_and_vertex_color(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")

    # 1. Position buffer (2 vertices, stride 40)
    pos_data = bytearray(80)
    struct.pack_into("<fff", pos_data, 0, -1.0, 0.0, 2.5)
    struct.pack_into("<fff", pos_data, 40, 3.0, 4.0, -0.5)
    pos_file = tmp_path / "CharPosition.buf"
    pos_file.write_bytes(bytes(pos_data))
    res_pos = ctx.invoke(
        "buf_inspect_binary",
        {"file_path": str(pos_file), "stride": 40, "buffer_kind": "position"},
    )
    assert res_pos["ok"] is True
    pos_info = res_pos["data"]["position_summary"]
    assert pos_info["aabb_min"] == [-1.0, 0.0, -0.5]
    assert pos_info["aabb_max"] == [3.0, 4.0, 2.5]
    assert pos_info["nan_or_inf_count"] == 0

    # 2. Blend buffer (2 vertices, stride 32: 4xf32 weights + 4xu32 indices; one index = 300 > 255!)
    blend_data = struct.pack("<4f4I", 0.7, 0.3, 0.0, 0.0, 1, 2, 0, 0) + struct.pack(
        "<4f4I", 1.0, 0.0, 0.0, 0.0, 300, 0, 0, 0
    )
    blend_file = tmp_path / "CharBlend.buf"
    blend_file.write_bytes(blend_data)
    res_blend = ctx.invoke(
        "buf_inspect_binary",
        {"file_path": str(blend_file), "stride": 32, "buffer_kind": "blend", "game_id": "wwmi"},
    )
    assert res_blend["ok"] is True
    blend_info = res_blend["data"]["blend_summary"]
    assert blend_info["max_vg"] == 300
    assert blend_info["exceeds_bone_palette"] is True
    assert blend_info["bad_weight_sum_count"] == 0

    # 3. Index buffer (6 indices = 2 triangles, 1 degenerate)
    ib_file = tmp_path / "Char.ib"
    ib_file.write_bytes(struct.pack("<6I", 0, 1, 2, 1, 1, 2))
    res_ib = ctx.invoke(
        "buf_inspect_binary",
        {"file_path": str(ib_file), "stride": 4, "buffer_kind": "index", "vertex_count": 3},
    )
    assert res_ib["ok"] is True
    ib_info = res_ib["data"]["index_summary"]
    assert ib_info["triangle_count"] == 2
    assert ib_info["degenerate_triangles"] == 1
    assert ib_info["out_of_bounds_count"] == 0

    # 4. Vertex Color buffer (GIMI outline channel A all zeros -> warning!)
    vc_file = tmp_path / "Texcoord.buf"
    # stride 12, color at offset 0: RGBA = (128, 128, 128, 0)
    vc_file.write_bytes((bytes([128, 128, 128, 0]) + b"\x00" * 8) * 4)
    res_vc = ctx.invoke(
        "buf_inspect_binary",
        {"file_path": str(vc_file), "stride": 12, "buffer_kind": "vertex_color", "game_id": "gimi"},
    )
    assert res_vc["ok"] is True
    assert res_vc["data"]["vertex_color_summary"]["outline_channel"] == "A"
    assert res_vc["data"]["vertex_color_summary"]["outline_warning"] is not None


def test_shader_inspect_bytecode_parses_dxbc_rdef_isgn_and_hlsl_asm(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")

    dxbc_file = tmp_path / "ps_body.bin"
    dxbc_file.write_bytes(_build_minimal_dxbc_with_rdef_and_isgn())

    asm_file = tmp_path / "ps_glow.txt"
    asm_file.write_bytes(
        b"\xef\xbb\xbf"
        b"ps_5_0\n"
        b"dcl_constantbuffer cb0[4], immediateIndexed\n"
        b"dcl_resource_texture2d (float,float,float,float) t0\n"
        b"dcl_resource_texture2d (float,float,float,float) t1\n"
    )

    res = ctx.invoke("shader_inspect_bytecode", {"file_paths": [str(dxbc_file), str(asm_file)]})
    assert res["ok"] is True
    s_dxbc, s_asm = res["data"]["shaders"]

    assert s_dxbc["kind"] == "dxbc_binary"
    assert s_dxbc["shader_model"] == "ps_5_0"
    assert s_dxbc["constant_buffers"][0]["name"] == "cbPerObject"
    assert s_dxbc["constant_buffers"][0]["variables"][0]["name"] == "gWorld"
    assert any(b["slot"] == "t1" and b["name"] == "DiffuseTex" for b in s_dxbc["resource_bindings"])
    assert s_dxbc["inputs"][0]["semantic"] == "POSITION0"

    assert s_asm["kind"] == "text_asm_or_hlsl"
    assert s_asm["x3000_bom_risk"] is True
    assert s_asm["shader_model"] == "ps_5_0"
    assert "cb0" in s_asm["declared_slots"]["constant_buffers"]
    assert "t0" in s_asm["declared_slots"]["textures"]
    assert "t1" in s_asm["declared_slots"]["textures"]


def test_hash_lookup_catalog_chained_resolution_and_cycle_guard(tmp_path: Path) -> None:
    catalog_file = tmp_path / "custom_hashes.json"
    catalog_file.write_text(
        json.dumps(
            {
                "game_id": "gimi",
                "migrations": {
                    "aaaaaaaa": "bbbbbbbb",
                    "bbbbbbbb": "cccccccc",
                    "11111111": "22222222",
                    "22222222": "11111111",
                },
            }
        ),
        encoding="utf-8",
    )
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    res = ctx.invoke(
        "hash_lookup_catalog",
        {
            "game_id": "gimi",
            "hashes": ["AAAAAAAA", "11111111", "99999999"],
            "catalog_path": str(catalog_file),
        },
    )
    assert res["ok"] is True
    by_old = {m["old_hash"]: m for m in res["data"]["matches"]}
    assert by_old["AAAAAAAA"]["status"] == "outdated"
    assert by_old["AAAAAAAA"]["new_hash"] == "cccccccc"
    assert by_old["AAAAAAAA"]["hops"] == ["aaaaaaaa", "bbbbbbbb", "cccccccc"]
    assert by_old["11111111"]["status"] == "cycle_error"
    assert by_old["99999999"]["status"] == "unknown"

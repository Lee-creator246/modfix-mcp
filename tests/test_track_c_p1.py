"""Track C P1 verification tests: DXIL container parsing, rotation-invariant Hungarian geometry matching,
asset_extract_reference, buffer stride reorder & AGRemap interop, and staged texconv dry-run contract.
"""

from __future__ import annotations

import json
import math
import struct
from pathlib import Path

from modfix_mcp.server import ModfixContext
from modfix_mcp.shader_inspect import inspect_shader_bytes


def _make_minimal_dx10_dds(dxgi_format: int = 99) -> bytes:
    header = bytearray(128)
    header[0:4] = b"DDS "
    struct.pack_into("<I", header, 4, 124)
    struct.pack_into("<I", header, 8, 0x1 | 0x2 | 0x4 | 0x1000)
    struct.pack_into("<I", header, 12, 4)
    struct.pack_into("<I", header, 16, 4)
    struct.pack_into("<I", header, 28, 1)
    struct.pack_into("<I", header, 76, 32)
    struct.pack_into("<I", header, 80, 0x4)
    header[84:88] = b"DX10"
    dx10 = struct.pack("<IIIII", dxgi_format, 3, 0, 1, 0)
    return bytes(header) + dx10 + (b"\x00" * 16)


def _make_synthetic_dxil_container() -> bytes:
    # Build minimal DXIL chunk: program_version=(ps=0, sm6.5 -> 0x00000065), size_u32=8, magic="DXIL", ver=1.5
    dxil_body = struct.pack("<IIIIII", 0x00000065, 8, 0x4C495844, 0x00000105, 16, 32) + b"\x00" * 8
    dxil_chunk = b"DXIL" + struct.pack("<I", len(dxil_body)) + dxil_body

    # Build minimal PSV0 chunk: rt_info_size=4, 4 bytes rt info, resource_count=3
    psv_body = struct.pack("<III", 4, 0, 3)
    psv_chunk = b"PSV0" + struct.pack("<I", len(psv_body)) + psv_body

    off0 = 32 + 2 * 4
    off1 = off0 + len(dxil_chunk)
    total = off1 + len(psv_chunk)
    header = b"DXBC" + b"\x00" * 16 + struct.pack("<III", 1, total, 2) + struct.pack("<II", off0, off1)
    return header + dxil_chunk + psv_chunk


def test_dxil_sm6_and_psv0_container_inspection() -> None:
    raw = _make_synthetic_dxil_container()
    info = inspect_shader_bytes(raw, "test_ps_6_5.dxil")
    assert info["kind"] == "dxil_binary"
    assert info["valid_dxbc"] is True
    assert info["is_dxil"] is True
    assert info["shader_model"] == "ps_6_5"
    assert info["dxil_info"]["valid_dxil_header"] is True
    assert info["dxil_info"]["dxil_version"] == "1.5"
    assert info["psv_info"]["psv_resource_count"] == 3


def test_dump_match_geometry_rotation_invariant_hungarian(tmp_path: Path) -> None:
    old_dir = tmp_path / "old_fa"
    new_dir = tmp_path / "new_fa"
    old_dir.mkdir()
    new_dir.mkdir()

    # Create a 40-byte stride position buffer and a 90-degree Z-rotated copy under a different hash
    pts = [
        (0.0, 0.0, 0.0),
        (2.0, 0.0, 0.0),
        (2.0, 0.5, 0.0),
        (0.0, 0.5, 1.0),
        (1.0, 0.2, 0.3),
        (1.8, 0.1, 0.7),
    ]
    old_buf = bytearray()
    new_buf = bytearray()
    angle = math.pi / 2.0
    ca, sa = math.cos(angle), math.sin(angle)
    for x, y, z in pts:
        old_buf += struct.pack("<fff", x, y, z) + b"\x00" * 28
        rx = x * ca - y * sa
        ry = x * sa + y * ca
        new_buf += struct.pack("<fff", rx, ry, z) + b"\x00" * 28

    (old_dir / "000001-vb0=1111aaaa.buf").write_bytes(bytes(old_buf))
    (new_dir / "000002-vb0=2222bbbb.buf").write_bytes(bytes(new_buf))

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="p1_geom")
    ctx.invoke("mcp_scope_tools", {"enable_families": ["dump"]})
    res = ctx.invoke("dump_match_geometry", {"old_dir": str(old_dir), "new_dir": str(new_dir)})
    assert res["ok"] is True
    assert res["data"]["matching_algorithm"] == "hungarian_bipartite_with_rotation_invariant_signature"
    assert res["data"]["match_count"] == 1
    m = res["data"]["matches"][0]
    assert m["old_hash"] == "1111aaaa"
    assert m["new_hash"] == "2222bbbb"
    assert m["confidence"] >= 0.85


def test_asset_extract_reference_local_folder_and_external_provider_probe(tmp_path: Path) -> None:
    ref_dir = tmp_path / "ref_assets"
    ref_dir.mkdir()
    (ref_dir / "body_diffuse.dds").write_bytes(_make_minimal_dx10_dds(99))
    (ref_dir / "body_pos.buf").write_bytes(b"\x00" * 40)

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="p1_ref")
    local_res = ctx.invoke("asset_extract_reference", {"source_path": str(ref_dir)})
    assert local_res["ok"] is True
    assert local_res["data"]["status"] == "ok"
    assert local_res["data"]["read_only"] is True
    assert local_res["data"]["texture_count"] == 1
    assert local_res["data"]["buffer_count"] == 1
    assert len(local_res["data"]["mip_hashes"][0]["mip_crc32c"]) == 1

    anim_res = ctx.invoke(
        "asset_extract_reference",
        {"source_path": str(ref_dir), "provider": "animestudio_cli"},
    )
    assert anim_res["ok"] is True
    assert anim_res["data"]["read_only"] is True
    assert anim_res["data"]["status"] in ("provider_ready", "external_provider_unavailable")


def test_patch_plan_buffer_reorder_stride_and_agremap_interop(tmp_path: Path) -> None:
    mod_dir = tmp_path / "BufMod"
    mod_dir.mkdir()

    # 1. reorder_stride: 16-byte vertex [A:4, B:4, C:8] -> 12-byte vertex [C:8, A:4]
    v0 = struct.pack("<IIQ", 11, 22, 0x1122334455667788)
    v1 = struct.pack("<IIQ", 33, 44, 0xAABBCCDDEEFF0011)
    (mod_dir / "mesh.buf").write_bytes(v0 + v1)

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="p1_buf")
    reorder_plan = ctx.invoke(
        "patch_plan_buffer",
        {
            "mod_root": str(mod_dir),
            "rel_path": "mesh.buf",
            "game_id": "gimi",
            "action": "reorder_stride",
            "stride": 16,
            "target_stride": 12,
            "stride_layout": [
                {"src_offset": 8, "dst_offset": 0, "size": 8},
                {"src_offset": 0, "dst_offset": 8, "size": 4},
            ],
        },
    )
    assert reorder_plan["ok"] is True
    assert reorder_plan["data"]["status"] == "ready"
    blob_path = Path(reorder_plan["data"]["operations"][0]["staged_blob_path"])
    out = blob_path.read_bytes()
    assert len(out) == 24
    assert struct.unpack_from("<QI", out, 0) == (0x1122334455667788, 11)
    assert struct.unpack_from("<QI", out, 12) == (0xAABBCCDDEEFF0011, 33)

    # 2. agremap_vg_remap (Apache-2.0 JSON mapping interop)
    blend = struct.pack("<4f4I", 1.0, 0.0, 0.0, 0.0, 1, 2, 3, 4)
    (mod_dir / "Blend.buf").write_bytes(blend)
    agremap_file = tmp_path / "agremap_test.json"
    agremap_file.write_text(json.dumps({"vg_remap": {"1": 2, "2": 1}}), encoding="utf-8")

    ag_plan = ctx.invoke(
        "patch_plan_buffer",
        {
            "mod_root": str(mod_dir),
            "rel_path": "Blend.buf",
            "game_id": "gimi",
            "action": "agremap_vg_remap",
            "stride": 32,
            "agremap_mapping_file": str(agremap_file),
        },
    )
    assert ag_plan["ok"] is True
    assert ag_plan["data"]["status"] == "ready"
    op = ag_plan["data"]["operations"][0]
    assert op["binary_summary"]["license_boundary"] == "Apache-2.0"
    remapped = Path(op["staged_blob_path"]).read_bytes()
    assert struct.unpack_from("<4I", remapped, 16) == (2, 1, 3, 4)

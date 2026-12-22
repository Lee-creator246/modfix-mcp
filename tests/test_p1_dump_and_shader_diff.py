"""TDD tests for P1 Family 4 tools: FrameAnalysis parser, geometry matcher, shader layout diff, and probe bridge."""

from __future__ import annotations

import json
import struct
from pathlib import Path

from modfix_mcp.server import ModfixContext


def _build_dxbc_rdef(tex_slots: list[tuple[str, int]], cb_var_offset: int) -> bytes:
    """Build minimal DXBC with RDEF containing 1 CB var at `cb_var_offset` and given (name, t-slot) bindings."""
    rdef = bytearray(28)
    cb_offset = 28
    var_offset = 52
    rb_offset = 76
    rb_count = 1 + len(tex_slots)
    str_base = rb_offset + rb_count * 32

    str_blob = bytearray()

    def add_str(s: str) -> int:
        off = str_base + len(str_blob)
        str_blob.extend(s.encode("ascii") + b"\x00")
        return off

    cb_name_off = add_str("cbPerObject")
    var_name_off = add_str("gTintColor")
    tex_offs = [(add_str(name), slot) for name, slot in tex_slots]
    creator_off = add_str("modfix_diff_test")

    struct.pack_into("<IIIIIII", rdef, 0, 1, cb_offset, rb_count, rb_offset, 0xFFFF0500, 0, creator_off)
    cb_desc = struct.pack("<IIIIII", cb_name_off, 1, var_offset, 64, 0, 0)
    var_desc = struct.pack("<IIIIII", var_name_off, cb_var_offset, 16, 0, 0, 0)
    rbs = [struct.pack("<IIIIIIII", cb_name_off, 0, 0, 0, 0, 0, 1, 0)]
    for t_off, slot in tex_offs:
        rbs.append(struct.pack("<IIIIIIII", t_off, 2, 5, 3, 0, slot, 1, 0))

    rdef_body = bytes(rdef) + cb_desc + var_desc + b"".join(rbs) + bytes(str_blob)
    chunk_off = 32 + 4
    chunk_blob = b"RDEF" + struct.pack("<I", len(rdef_body)) + rdef_body
    dxbc = bytearray(32)
    dxbc[0:4] = b"DXBC"
    struct.pack_into("<III", dxbc, 20, 1, chunk_off + len(chunk_blob), 1)
    dxbc.extend(struct.pack("<I", chunk_off))
    dxbc.extend(chunk_blob)
    return bytes(dxbc)


def test_dump_parse_frame_analysis_parses_log_jsonl_and_dump_files(tmp_path: Path) -> None:
    dump_dir = tmp_path / "FrameAnalysis-2026-12-20"
    dump_dir.mkdir()
    (dump_dir / "log.jsonl").write_text(
        json.dumps(
            {
                "draw_id": "000042",
                "ib": "aabbccdd",
                "vb0": "11223344",
                "vs": "55667788",
                "ps": "9900aabb",
                "index_count": 3600,
                "start_index": 0,
                "ps_t": {"ps-t0": "dead0001", "ps-t1": "dead0002"},
            }
        )
        + "\n"
        + json.dumps(
            {
                "draw_id": "000043",
                "ib": "ffffffff",
                "vb0": "00000001",
                "index_count": 120,
                "start_index": 0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (dump_dir / "000042-ib=aabbccdd-vs=55667788-ps=9900aabb.buf").write_bytes(b"\x00" * 12)
    (dump_dir / "000042-ps-t0=dead0001-ps=9900aabb.dds").write_bytes(b"DDS " + b"\x00" * 124)

    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    ctx.invoke("mcp_scope_tools", {"enable_families": ["dump"]})

    res = ctx.invoke(
        "dump_parse_frame_analysis",
        {"dump_dir": str(dump_dir), "filter_hash": "aabbccdd"},
    )
    assert res["ok"] is True
    data = res["data"]
    assert data["log_format"] == "jsonl"
    assert data["draw_call_count"] == 1
    dc0 = data["draw_calls"][0]
    assert dc0["draw_id"] == "000042"
    assert dc0["ib"] == "aabbccdd"
    assert dc0["ps_t"]["ps-t0"] == "dead0001"
    assert len(data["indexed_dump_files"]) >= 1


def test_dump_match_geometry_matches_old_and_new_position_and_ib_buffers(tmp_path: Path) -> None:
    old_dir = tmp_path / "old_dump"
    new_dir = tmp_path / "new_dump"
    old_dir.mkdir()
    new_dir.mkdir()

    # Create two distinct meshes in old_dump and shifted hashes in new_dump
    def make_pos(verts: list[tuple[float, float, float]]) -> bytes:
        out = bytearray(len(verts) * 40)
        for i, (x, y, z) in enumerate(verts):
            struct.pack_into("<fff", out, i * 40, x, y, z)
        return bytes(out)

    head_verts = [(0.0, 1.5, 0.0), (0.2, 1.7, 0.2), (-0.2, 1.6, -0.1), (0.1, 1.8, 0.1)]
    body_verts = [(-0.8, 0.0, -0.5), (0.8, 1.4, 0.5), (0.0, 0.7, 0.0)]

    (old_dir / "000010-vb0=1111aaaa-vs=00000001.buf").write_bytes(make_pos(head_verts))
    (old_dir / "000011-vb0=2222bbbb-vs=00000001.buf").write_bytes(make_pos(body_verts))
    # New patch: hashes changed, head has tiny +0.01 jitter
    head_new = [(x + 0.01, y, z) for x, y, z in head_verts]
    (new_dir / "000020-vb0=9999aaaa-vs=00000002.buf").write_bytes(make_pos(head_new))
    (new_dir / "000021-vb0=8888bbbb-vs=00000002.buf").write_bytes(make_pos(body_verts))

    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    ctx.invoke("mcp_scope_tools", {"enable_families": ["dump"]})
    res = ctx.invoke("dump_match_geometry", {"old_dir": str(old_dir), "new_dir": str(new_dir)})
    assert res["ok"] is True
    matches = {m["old_hash"]: m for m in res["data"]["matches"]}
    assert matches["1111aaaa"]["new_hash"] == "9999aaaa"
    assert matches["1111aaaa"]["confidence"] >= 0.85
    assert matches["2222bbbb"]["new_hash"] == "8888bbbb"
    assert matches["2222bbbb"]["confidence"] >= 0.95


def test_shader_diff_layout_detects_cb_offset_shift_slot_swap_and_regex_test(tmp_path: Path) -> None:
    old_s = tmp_path / "old_ps.bin"
    new_s = tmp_path / "new_ps.bin"
    old_s.write_bytes(_build_dxbc_rdef([("DiffuseTex", 0), ("LightMapTex", 1)], cb_var_offset=16))
    new_s.write_bytes(_build_dxbc_rdef([("LightMapTex", 0), ("DiffuseTex", 1)], cb_var_offset=32))

    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    ctx.invoke("mcp_scope_tools", {"enable_families": ["dump"]})
    res = ctx.invoke(
        "shader_diff_layout",
        {"old_shader_path": str(old_s), "new_shader_path": str(new_s)},
    )
    assert res["ok"] is True
    data = res["data"]
    assert any(
        d["variable"] == "gTintColor" and d["old_offset"] == 16 and d["new_offset"] == 32
        for d in data["constant_buffer_var_shifts"]
    )
    assert any(
        s["name"] == "DiffuseTex" and s["old_slot"] == "t0" and s["new_slot"] == "t1"
        for s in data["slot_swaps"]
    )

    # Also test offline ShaderRegex match against text ASM
    asm_file = tmp_path / "new_ps.txt"
    asm_file.write_text("ps_5_0\nmul r0.xyz, r0.xyz, cb0[1].xyz\nret\n", encoding="utf-8")
    res_rx = ctx.invoke(
        "shader_diff_layout",
        {
            "old_shader_path": str(asm_file),
            "new_shader_path": str(asm_file),
            "regex_pattern": r"mul r0\.xyz, r0\.xyz, cb0\[\d+\]\.xyz",
        },
    )
    assert res_rx["ok"] is True
    assert res_rx["data"]["regex_test"]["matched"] is True
    assert res_rx["data"]["regex_test"]["match_count"] == 1


def test_runtime_probe_bridge_enforces_provider_allowlist_and_license_boundary(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    ctx.invoke("mcp_scope_tools", {"enable_families": ["dump"]})

    # Unknown / arbitrary binary provider must be rejected
    bad = ctx.invoke(
        "runtime_probe_bridge",
        {"provider": "untrusted_random_exe", "action": "probe"},
    )
    assert bad["ok"] is False

    # Allowlisted provider reports license boundary & detection cleanly
    ok = ctx.invoke(
        "runtime_probe_bridge",
        {"provider": "projectbunny", "action": "probe"},
    )
    assert ok["ok"] is True
    assert ok["data"]["license_boundary"] == "GPL-3.0"
    assert ok["data"]["isolation_mode"] == "external_process_or_mcp_only"

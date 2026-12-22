"""TDD tests for headless offline 3D multi-view renderer (verify_render_preview) & render_verified loop."""

from __future__ import annotations

import struct
from pathlib import Path

from modfix_mcp.server import ModfixContext


def _make_cube_buffers(scale: float = 1.0, spike_vertex0: bool = False) -> tuple[bytes, bytes]:
    """Build a valid unit cube Position.buf (stride 40) and triangle Index.ib (stride 4)."""
    s = 0.5 * scale
    verts = [
        (-s, -s, -s),
        (s, -s, -s),
        (s, s, -s),
        (-s, s, -s),
        (-s, -s, s),
        (s, -s, s),
        (s, s, s),
        (-s, s, s),
    ]
    if spike_vertex0:
        verts[0] = (-s * 12.0, -s * 12.0, -s * 12.0)

    pos = bytearray()
    for x, y, z in verts:
        pos.extend(struct.pack("<fff", x, y, z) + b"\x00" * 28)

    tris = [
        # Front (+Z)
        (4, 5, 6), (4, 6, 7),
        # Back (-Z)
        (1, 0, 3), (1, 3, 2),
        # Right (+X)
        (5, 1, 2), (5, 2, 6),
        # Left (-X)
        (0, 4, 7), (0, 7, 3),
        # Top (+Y)
        (7, 6, 2), (7, 2, 3),
        # Bottom (-Y)
        (0, 1, 5), (0, 5, 4),
    ]
    ib = bytearray()
    for a, b, c in tris:
        ib.extend(struct.pack("<III", a, b, c))
    return bytes(pos), bytes(ib)


def test_verify_render_preview_renders_four_valid_png_views_without_gpu(tmp_path: Path) -> None:
    mod_dir = tmp_path / "CubeMod"
    mod_dir.mkdir()
    pos_b, ib_b = _make_cube_buffers()
    pos_file = mod_dir / "CharPosition.buf"
    ib_file = mod_dir / "Char.ib"
    pos_file.write_bytes(pos_b)
    ib_file.write_bytes(ib_b)

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_ren_single")
    res = ctx.invoke(
        "verify_render_preview",
        {
            "position_buf": str(pos_file),
            "index_buf": str(ib_file),
            "width": 64,
            "height": 64,
        },
    )
    assert res["ok"] is True
    data = res["data"]
    assert data["mode"] == "single_preview"
    assert data["geometry_healthy"] is True
    assert data["vertex_count"] == 8
    assert data["triangle_count"] == 12
    views = data["rendered_views"]
    assert sorted(views.keys()) == ["back", "front", "left", "right"]
    for view_name, vinfo in views.items():
        p = Path(vinfo["image_path"])
        assert p.exists(), f"Missing rendered PNG for {view_name}"
        assert p.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert vinfo["coverage_ratio"] > 0.1
        # Must live inside .modfix/sessions/, never inside user mod_dir
        assert mod_dir.resolve() not in p.resolve().parents


def test_verify_render_preview_pair_diff_certifies_clean_and_catches_spiked_explosion(
    tmp_path: Path,
) -> None:
    ref_pos, ref_ib = _make_cube_buffers(scale=1.0, spike_vertex0=False)
    bad_pos, bad_ib = _make_cube_buffers(scale=1.0, spike_vertex0=True)

    ref_p = tmp_path / "ref_pos.buf"
    ref_i = tmp_path / "ref.ib"
    cand_ok_p = tmp_path / "cand_ok_pos.buf"
    cand_bad_p = tmp_path / "cand_bad_pos.buf"
    cand_i = tmp_path / "cand.ib"

    ref_p.write_bytes(ref_pos)
    ref_i.write_bytes(ref_ib)
    cand_ok_p.write_bytes(ref_pos)
    cand_bad_p.write_bytes(bad_pos)
    cand_i.write_bytes(bad_ib)

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_ren_pair")

    # 1. Identical geometry -> passes verify_visual_offline -> render_verified = True!
    ok_res = ctx.invoke(
        "verify_render_preview",
        {
            "tx_id": "tx_clean_mesh",
            "position_buf": str(cand_ok_p),
            "index_buf": str(cand_i),
            "reference_position_buf": str(ref_p),
            "reference_index_buf": str(ref_i),
            "width": 64,
            "height": 64,
        },
    )
    assert ok_res["ok"] is True
    assert ok_res["data"]["mode"] == "before_after_diff"
    assert ok_res["data"]["render_verified"] is True
    assert ok_res["data"]["visual_diff"]["status"] == "verified"

    # 2. Spiked vertex explosion -> visual regression fails -> render_verified = False!
    bad_res = ctx.invoke(
        "verify_render_preview",
        {
            "tx_id": "tx_spiked_mesh",
            "position_buf": str(cand_bad_p),
            "index_buf": str(cand_i),
            "reference_position_buf": str(ref_p),
            "reference_index_buf": str(ref_i),
            "width": 64,
            "height": 64,
            "max_mean_error": 0.03,
            "max_peak_error": 0.15,
        },
    )
    assert bad_res["ok"] is True
    assert bad_res["data"]["render_verified"] is False
    assert bad_res["data"]["visual_diff"]["status"] == "visual_regression_failed"

"""Tests for multi-part 3D scene assembly, UV auto-detection, defect tagging, and WebGL2 Before/After HTML viewer."""

from __future__ import annotations

import struct
from pathlib import Path

from modfix_mcp.server import ModfixContext


def _make_sample_mod(mod_dir: Path, *, ib_oob: bool) -> None:
    mod_dir.mkdir(parents=True, exist_ok=True)
    # 3 vertices, stride=40 (pos f32x3 + norm f32x3 + tan f32x4)
    verts = [
        (0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0),
        (1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0),
        (0.5, 1.0, 0.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0),
    ]
    (mod_dir / "BodyPosition.buf").write_bytes(b"".join(struct.pack("<10f", *v) for v in verts))
    # Texcoord stride=20: COLOR u8x4 + FP16 UV + pad
    tcs = [
        struct.pack("<4B2e12B", 255, 128, 128, 255, 0.1, 0.1, *([0] * 12)),
        struct.pack("<4B2e12B", 255, 128, 128, 255, 0.9, 0.1, *([0] * 12)),
        struct.pack("<4B2e12B", 255, 128, 128, 255, 0.5, 0.9, *([0] * 12)),
    ]
    (mod_dir / "BodyTexcoord.buf").write_bytes(b"".join(tcs))
    (mod_dir / "BodyA.ib").write_bytes(struct.pack("<3I", 0, 1, 2))
    draw_cnt = 9 if ib_oob else 3
    (mod_dir / "mod.ini").write_text(
        "[TextureOverrideBodyA]\n"
        "hash = 12345678\n"
        "ib = ResourceBodyAIB\n"
        "Resource\\ZZMI\\Diffuse = ref ResourceBodyADiffuse\n"
        f"drawindexed = {draw_cnt}, 0, 0\n"
        "[ResourceBodyPosition]\n"
        "type = Buffer\n"
        "stride = 40\n"
        "filename = BodyPosition.buf\n"
        "[ResourceBodyTexcoord]\n"
        "type = Buffer\n"
        "stride = 20\n"
        "filename = BodyTexcoord.buf\n"
        "[ResourceBodyAIB]\n"
        "type = Buffer\n"
        "format = DXGI_FORMAT_R32_UINT\n"
        "filename = BodyA.ib\n"
        "[ResourceBodyADiffuse]\n"
        "filename = MissingDiffuse.dds\n",
        encoding="utf-8",
    )


def test_mod_build_visual_viewer_before_after_html(tmp_path: Path) -> None:
    before_dir = tmp_path / "ModBefore"
    after_dir = tmp_path / "ModAfter"
    _make_sample_mod(before_dir, ib_oob=True)
    _make_sample_mod(after_dir, ib_oob=False)

    out_html = tmp_path / "viewer.html"
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_vis")
    res = ctx.invoke(
        "mod_build_visual_viewer",
        {
            "output_html": str(out_html),
            "cases": [
                {
                    "id": "demo",
                    "title": "DemoChar",
                    "game_id": "zzmi",
                    "before_root": str(before_dir),
                    "after_root": str(after_dir),
                    "summary": "IB OOB + missing texture demo",
                    "repair_action": "IB Clamp",
                }
            ],
        },
    )
    assert res["ok"] is True
    data = res["data"]
    assert out_html.exists()
    assert data["case_count"] == 1
    assert data["cases"][0]["before_defects"] == 2  # IB_OUT_OF_BOUNDS + MISSING_TEXTURE
    assert data["cases"][0]["after_defects"] == 1   # IB fixed, missing texture remains
    html = out_html.read_text(encoding="utf-8")
    assert "DecompressionStream" in html
    assert "IB_OUT_OF_BOUNDS" in html
    assert "DemoChar" in html

"""Track D (P2) tests: verify_visual_offline, engine_patch_adapter, and license inventory hygiene."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

from modfix_mcp.server import ModfixContext


def _make_png_rgb(width: int, height: int, rgb_pixels: bytes) -> bytes:
    """Build a valid 8-bit RGB PNG using only Python stdlib."""
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = bytearray()
    stride = width * 3
    for y in range(height):
        rows.append(0)  # Filter type 0 (None)
        rows.extend(rgb_pixels[y * stride : (y + 1) * stride])
    idat = zlib.compress(bytes(rows))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def test_verify_visual_offline_passes_and_sets_render_verified_true(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    ref_png = tmp_path / "ref_front.png"
    cand_png = tmp_path / "cand_front.png"
    ref_ppm = tmp_path / "ref_back.ppm"
    cand_ppm = tmp_path / "cand_back.ppm"

    px = bytes([120, 180, 200] * 16)  # 4x4 RGB
    ref_png.write_bytes(_make_png_rgb(4, 4, px))
    cand_png.write_bytes(_make_png_rgb(4, 4, px))

    ppm_bytes = b"P6\n2 2\n255\n" + bytes([50, 100, 150] * 4)
    ref_ppm.write_bytes(ppm_bytes)
    cand_ppm.write_bytes(ppm_bytes)

    res = ctx.invoke(
        "verify_visual_offline",
        {
            "tx_id": "tx-visual-pass",
            "reference_images": [str(ref_png), str(ref_ppm)],
            "candidate_images": [str(cand_png), str(cand_ppm)],
            "prefer_flip_cli": False,
        },
    )
    assert res["ok"] is True
    data = res["data"]
    assert data["status"] == "verified"
    assert data["render_verified"] is True
    assert data["view_count"] == 2
    assert all(v["ok"] and v["mean_error"] == 0.0 for v in data["views"])


def test_verify_visual_offline_fails_on_regression_vlm_defect_or_missing_views(
    tmp_path: Path,
) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")

    # 1. Missing views -> render_verified stays False
    empty_res = ctx.invoke("verify_visual_offline", {"tx_id": "tx-empty"})
    assert empty_res["ok"] is True
    assert empty_res["data"]["render_verified"] is False
    assert empty_res["data"]["status"] == "awaiting_rendered_views"

    # 2. Divergent pixels -> render_verified stays False
    ref_png = tmp_path / "ref.png"
    bad_png = tmp_path / "bad.png"
    ref_png.write_bytes(_make_png_rgb(4, 4, bytes([10, 10, 10] * 16)))
    bad_png.write_bytes(_make_png_rgb(4, 4, bytes([245, 245, 245] * 16)))
    reg_res = ctx.invoke(
        "verify_visual_offline",
        {
            "tx_id": "tx-reg",
            "reference_images": [str(ref_png)],
            "candidate_images": [str(bad_png)],
            "max_mean_error": 0.05,
            "max_peak_error": 0.20,
            "prefer_flip_cli": False,
        },
    )
    assert reg_res["ok"] is True
    assert reg_res["data"]["render_verified"] is False
    assert reg_res["data"]["status"] == "visual_regression_failed"
    assert reg_res["data"]["views"][0]["mean_error"] > 0.5

    # 3. Matching pixels but blocking VLM defect note -> render_verified stays False
    vlm_res = ctx.invoke(
        "verify_visual_offline",
        {
            "tx_id": "tx-vlm",
            "reference_images": [str(ref_png)],
            "candidate_images": [str(ref_png)],
            "prefer_flip_cli": False,
            "vlm_defect_notes": ["Spiked vertex explosion on left shoulder"],
        },
    )
    assert vlm_res["ok"] is True
    assert vlm_res["data"]["render_verified"] is False

    # 4. Dimension mismatch -> render_verified stays False
    small_png = tmp_path / "small.png"
    small_png.write_bytes(_make_png_rgb(2, 2, bytes([10, 10, 10] * 4)))
    dim_res = ctx.invoke(
        "verify_visual_offline",
        {
            "tx_id": "tx-dim",
            "reference_images": [str(ref_png)],
            "candidate_images": [str(small_png)],
            "prefer_flip_cli": False,
        },
    )
    assert dim_res["ok"] is True
    assert dim_res["data"]["render_verified"] is False
    assert dim_res["data"]["views"][0]["reason"] == "dimension_mismatch"


def test_engine_patch_adapter_ue_re_and_creation_readonly(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")

    # 1. UE IoStore directory
    ue_dir = tmp_path / "ue_mod"
    ue_dir.mkdir()
    (ue_dir / "pakchunk0.utoc").write_bytes(b"-==--==--==--==-" + b"\x00" * 32)
    (ue_dir / "char.uasset").write_bytes(struct.pack("<I", 0x9E2A83C1) + b"\x00" * 28)
    (ue_dir / "legacy.pak").write_bytes(b"\x00" * 32 + b"\xe1\x12\x6f\x5a" + b"\x00" * 16)

    ue_res = ctx.invoke(
        "engine_patch_adapter",
        {"engine": "ue_iostore", "target_path": str(ue_dir), "action": "plan_patch"},
    )
    assert ue_res["ok"] is True
    assert ue_res["data"]["destructive"] is False
    assert ue_res["data"]["asset_count"] == 3
    assert all(a["valid_magic"] for a in ue_res["data"]["assets"])
    assert ue_res["data"]["planned_command"] is not None

    # 2. RE Engine .mdf2
    mdf_file = tmp_path / "char_body.mdf2.32"
    mdf_file.write_bytes(b"MDF\x00" + struct.pack("<HH", 1, 4) + b"\x00" * 16)
    re_res = ctx.invoke(
        "engine_patch_adapter",
        {"engine": "re_engine_mdf2", "target_path": str(mdf_file), "action": "inspect"},
    )
    assert re_res["ok"] is True
    mat = re_res["data"]["materials"][0]
    assert mat["valid_magic"] is True
    assert mat["mdf_version"] == 1
    assert mat["material_count"] == 4

    # 3. Creation Engine .esl + .ba2
    ce_dir = tmp_path / "ce_mod"
    ce_dir.mkdir()
    # TES4 header: magic + data_size + flags (Master | Light ESL = 0x201) + 12 bytes padding
    (ce_dir / "patch.esl").write_bytes(b"TES4" + struct.pack("<II", 64, 0x00000201) + b"\x00" * 16)
    (ce_dir / "textures.ba2").write_bytes(b"BTDX" + struct.pack("<I", 1) + b"DX10" + struct.pack("<I", 12) + b"\x00" * 12)
    ce_res = ctx.invoke(
        "engine_patch_adapter",
        {"engine": "creation_engine", "target_path": str(ce_dir), "action": "plan_patch"},
    )
    assert ce_res["ok"] is True
    by_ext = {r["ext"]: r for r in ce_res["data"]["records"]}
    assert by_ext[".esl"]["valid_magic"] is True
    assert by_ext[".esl"]["is_master"] is True
    assert by_ext[".esl"]["is_light_esl"] is True
    assert by_ext[".ba2"]["valid_magic"] is True
    assert by_ext[".ba2"]["archive_type"] == "DX10"
    assert by_ext[".ba2"]["file_count"] == 12


def test_license_inventories_exist_and_have_no_copyleft_core_deps() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    py_lic = repo_root / "licenses" / "python-dependencies.txt"
    rs_lic = repo_root / "licenses" / "cargo-dependencies.txt"
    assert py_lic.exists()
    assert rs_lic.exists()

    forbidden = ("GPL-3.0", "AGPL-3.0", "CC BY-NC-ND", "GPLv3", "AGPLv3")
    for path in (py_lic, rs_lic):
        lines = [
            ln.strip()
            for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        assert len(lines) >= 5
        for ln in lines:
            for bad in forbidden:
                assert bad not in ln, f"Forbidden license marker {bad} found in {path.name}: {ln}"

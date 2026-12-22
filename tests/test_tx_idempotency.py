"""End-to-end closed-loop tests: CST roundtrip, lint, dry-run, Staging apply, idempotency, rollback, DRM, DDS, EFMI ShapeKey."""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path

from modfix_mcp.server import ModfixContext


def test_efmi_intel_closed_loop_apply_idempotency_and_rollback(tmp_path: Path) -> None:
    mod_dir = tmp_path / "EFMI_Char"
    mod_dir.mkdir()
    ini_path = mod_dir / "mod.ini"
    original_ini = (
        "\ufeffnamespace = EFMI\\TestChar\r\n"
        "[ResourceMergedSkeletonDataRW]\r\n"
        "type = RWBuffer\r\n"
        "format = R32G32B32A32_FLOAT\r\n"
        "[TextureOverrideBody]\r\n"
        "Pool.t[0] = ref ps-t0\r\n"
        "$scale = .125 ; keep inline semicolon\r\n"
        "[ShaderRegexGlow.Pattern]\r\n"
        "mul r0.xyz, r0.xyz, cb0[1].xyz\r\n"
    )
    ini_path.write_text(original_ini, encoding="utf-8", newline="")
    orig_sha = hashlib.sha256(ini_path.read_bytes()).hexdigest()

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_efmi")

    # 1. Parse CST (lossless roundtrip)
    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "mod.ini"})
    assert parsed["ok"] is True
    assert parsed["data"]["roundtrip_byte_identical"] is True
    assert parsed["data"]["has_utf8_bom"] is True
    cst_h = parsed["data"]["cst_handle"]

    # 2. Lint detects EFMI Intel RWBuffer error
    lint = ctx.invoke("ini_lint_static", {"cst_handle": cst_h, "game_id": "efmi", "gpu_vendor": "intel"})
    rule_ids = [d["rule_id"] for d in lint["data"]["diagnostics"]]
    assert "EFMI_INTEL_RWSTRUCTUREDBUFFER" in rule_ids

    # 3. Dry-run PatchPlan does NOT touch disk
    planned = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": cst_h, "game_id": "efmi", "operations": ["fix_efmi_intel_rw"]},
    )
    assert planned["data"]["status"] == "ready"
    assert "RWStructuredBuffer" in planned["data"]["unified_diff"]
    assert hashlib.sha256(ini_path.read_bytes()).hexdigest() == orig_sha

    # 4. Atomic apply via single write gate
    plan_id = planned["data"]["plan_id"]
    applied = ctx.invoke("tx_apply_patch", {"plan_id": plan_id})
    assert applied["data"]["status"] == "committed"
    tx_id = applied["data"]["tx_id"]
    assert "type = RWStructuredBuffer" in ini_path.read_text(encoding="utf-8")

    # 5. Re-applying same plan is rejected by idempotency ledger
    dup = ctx.invoke("tx_apply_patch", {"plan_id": plan_id})
    assert dup["data"]["status"] == "rejected_already_applied"

    # 6. Static verification gate certifies static_verified=True, render_verified=False, NO_OP recheck
    verified = ctx.invoke(
        "verify_static_gate",
        {
            "mod_root": str(mod_dir),
            "entry_ini": "mod.ini",
            "tx_id": tx_id,
            "game_id": "efmi",
            "recheck_operations": ["fix_efmi_intel_rw"],
        },
    )
    assert verified["data"]["static_verified"] is True
    assert verified["data"]["render_verified"] is False
    assert verified["data"]["idempotency_recheck_noop"] is True

    # 7. Rollback restores exact byte-for-byte original
    rb = ctx.invoke("tx_rollback", {"tx_id": tx_id})
    assert rb["data"]["verified_sha256_match"] is True
    assert hashlib.sha256(ini_path.read_bytes()).hexdigest() == orig_sha


def test_drm_boundary_dds_and_efmi_shapekey_inspection(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")

    # DRM boundary
    drm_dir = tmp_path / "PaidMod"
    drm_dir.mkdir()
    (drm_dir / "d3d11.dll").write_bytes(b"MZ_PRIVATE_LOADER")
    (drm_dir / "nhd.json").write_text("{}", encoding="utf-8")
    scan = ctx.invoke("mod_scan_workspace", {"mod_root": str(drm_dir)})
    assert scan["data"]["protection_status"] == "unsupported_drm_protected"
    assert "nhd.json" in scan["data"]["manager_markers_found"]

    # DDS DX10 BC7_UNORM_SRGB inspection
    dds_buf = bytearray(164)
    dds_buf[0:4] = b"DDS "
    struct.pack_into("<II", dds_buf, 12, 1024, 2048)
    struct.pack_into("<I", dds_buf, 28, 11)
    struct.pack_into("<I", dds_buf, 80, 0x4)
    dds_buf[84:88] = b"DX10"
    struct.pack_into("<I", dds_buf, 128, 99)  # BC7_UNORM_SRGB
    dds_file = tmp_path / "body.dds"
    dds_file.write_bytes(bytes(dds_buf))
    tex = ctx.invoke("tex_inspect_dds", {"file_paths": [str(dds_file)]})
    t0 = tex["data"]["textures"][0]
    assert t0["valid_magic"] is True
    assert t0["dxgi_format_name"] == "BC7_UNORM_SRGB"
    assert t0["is_srgb"] is True
    assert t0["pow2_ok"] is True

    # EFMI 560B ShapeKey trio inspection
    sk_dir = tmp_path / "sk"
    sk_dir.mkdir()
    cfg = bytearray(560)
    struct.pack_into("<I", cfg, 32, 7)
    (sk_dir / "ShapeKeyBatchConfigs.buf").write_bytes(bytes(cfg))
    (sk_dir / "ShapeKeyVertexIds.buf").write_bytes(bytes(12 * 4))
    (sk_dir / "ShapeKeyVertexOffsets.buf").write_bytes(bytes(12 * 6))
    pos = sk_dir / "Position.buf"
    pos.write_bytes(bytes(10 * 40))

    buf_res = ctx.invoke(
        "buf_inspect_binary",
        {"file_path": str(pos), "stride": 40, "efmi_shapekey_dir": str(sk_dir)},
    )
    assert buf_res["data"]["alignment"]["aligned"] is True
    assert buf_res["data"]["efmi_shapekeys"]["batch_configs_valid"] is True
    assert buf_res["data"]["efmi_shapekeys"]["batch_start"] == 7
    assert buf_res["data"]["efmi_shapekeys"]["offsets_valid"] is True

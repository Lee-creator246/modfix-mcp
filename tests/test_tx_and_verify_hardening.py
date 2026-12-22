"""TDD tests for hardened F6 transactions (binary blobs, DISABLED_* rename, rollback, guards) and F7 verify gate."""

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
    return bytes(hdr) + b"\xcd" * 16


def test_tx_apply_and_rollback_binary_dds_and_buffer_with_confirm_gate(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_bin")
    mod_dir = tmp_path / "CharMod"
    mod_dir.mkdir()

    # 1. DDS DX10 sRGB binary apply + verify_static_gate + rollback
    dds_file = mod_dir / "Body_Diffuse.dds"
    orig_dds = _make_dx10_dds(98)  # BC7_UNORM
    dds_file.write_bytes(orig_dds)
    orig_dds_sha = hashlib.sha256(orig_dds).hexdigest()

    tex_plan = ctx.invoke(
        "patch_plan_texture",
        {
            "mod_root": str(mod_dir),
            "rel_path": "Body_Diffuse.dds",
            "game_id": "gimi",
            "action": "fix_dx10_srgb_header",
        },
    )["data"]
    assert tex_plan["status"] == "ready"

    tx_res = ctx.invoke("tx_apply_patch", {"plan_id": tex_plan["plan_id"]})["data"]
    assert tx_res["status"] == "committed"
    assert struct.unpack_from("<I", dds_file.read_bytes(), 128)[0] == 99  # BC7_UNORM_SRGB

    # Rollback restores exact original bytes
    rb = ctx.invoke("tx_rollback", {"tx_id": tx_res["tx_id"]})["data"]
    assert rb["verified_sha256_match"] is True
    assert hashlib.sha256(dds_file.read_bytes()).hexdigest() == orig_dds_sha

    # 2. Blend.buf VG remap requires human_confirmed=True
    blend_file = mod_dir / "CharBlend.buf"
    orig_blend = struct.pack("<4f4I", 1.0, 0.0, 0.0, 0.0, 5, 0, 0, 0)
    blend_file.write_bytes(orig_blend)
    orig_blend_sha = hashlib.sha256(orig_blend).hexdigest()

    buf_plan = ctx.invoke(
        "patch_plan_buffer",
        {
            "mod_root": str(mod_dir),
            "rel_path": "CharBlend.buf",
            "game_id": "zzmi",
            "action": "vg_remap",
            "stride": 32,
            "vg_map": {"5": 9},
        },
    )["data"]

    rej = ctx.invoke("tx_apply_patch", {"plan_id": buf_plan["plan_id"], "human_confirmed": False})["data"]
    assert rej["status"] == "rejected_human_confirm_required"
    assert hashlib.sha256(blend_file.read_bytes()).hexdigest() == orig_blend_sha

    ok_tx = ctx.invoke("tx_apply_patch", {"plan_id": buf_plan["plan_id"], "human_confirmed": True})["data"]
    assert ok_tx["status"] == "committed"
    assert struct.unpack_from("<4I", blend_file.read_bytes(), 16)[0] == 9

    rb_buf = ctx.invoke("tx_rollback", {"tx_id": ok_tx["tx_id"]})["data"]
    assert rb_buf["verified_sha256_match"] is True
    assert hashlib.sha256(blend_file.read_bytes()).hexdigest() == orig_blend_sha


def test_tx_apply_and_rollback_non_destructive_disable_rename(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_ren")
    mod_dir = tmp_path / "ConflictMod"
    mod_dir.mkdir()
    ini_file = mod_dir / "conflict.ini"
    ini_file.write_text("[TextureOverrideX]\nhash = deadbeef\n", encoding="utf-8")
    orig_sha = hashlib.sha256(ini_file.read_bytes()).hexdigest()

    h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "conflict.ini"})["data"]["cst_handle"]
    plan = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": h, "game_id": "gimi", "operations": ["disable_conflicting_mod"]},
    )["data"]
    assert plan["status"] == "ready"
    assert plan["requires_human_confirm"] is True

    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"], "human_confirmed": True})["data"]
    assert tx["status"] == "committed"
    disabled_path = mod_dir / "DISABLED_conflict.ini"
    assert not ini_file.exists()
    assert disabled_path.exists()
    assert hashlib.sha256(disabled_path.read_bytes()).hexdigest() == orig_sha

    rb = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"]})["data"]
    assert rb["verified_sha256_match"] is True
    assert ini_file.exists()
    assert not disabled_path.exists()
    assert hashlib.sha256(ini_file.read_bytes()).hexdigest() == orig_sha


def test_tx_rejects_path_traversal_and_manager_metadata_writes(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_sec")
    mod_dir = tmp_path / "SafeMod"
    mod_dir.mkdir()
    outside = tmp_path / "outside.ini"
    outside.write_text("secret\n", encoding="utf-8")
    outside_sha = hashlib.sha256(outside.read_bytes()).hexdigest()

    # Inject a forged plan trying path traversal
    ctx.plan_cache["plan_traversal"] = {
        "plan_id": "plan_traversal",
        "mod_root": str(mod_dir),
        "game_id": "gimi",
        "status": "ready",
        "idempotency_key": "forged_traversal",
        "precondition_hashes": {"../outside.ini": outside_sha},
        "operations": [
            {
                "op": "replace_cst_utf8",
                "rel_path": "../outside.ini",
                "description": "escape",
                "idempotent": True,
                "new_content_utf8": "pwned\n",
            }
        ],
        "requires_human_confirm": False,
    }
    res_trav = ctx.invoke("tx_apply_patch", {"plan_id": "plan_traversal"})["data"]
    assert res_trav["status"] == "rejected_path_traversal"
    assert outside.read_text(encoding="utf-8") == "secret\n"

    # Inject a forged plan targeting nhd.json manager metadata
    nhd = mod_dir / "nhd.json"
    nhd.write_text('{"id": 1}', encoding="utf-8")
    nhd_sha = hashlib.sha256(nhd.read_bytes()).hexdigest()
    ctx.plan_cache["plan_mgr"] = {
        "plan_id": "plan_mgr",
        "mod_root": str(mod_dir),
        "game_id": "gimi",
        "status": "ready",
        "idempotency_key": "forged_mgr",
        "precondition_hashes": {"nhd.json": nhd_sha},
        "operations": [
            {
                "op": "replace_cst_utf8",
                "rel_path": "nhd.json",
                "description": "touch manager",
                "idempotent": True,
                "new_content_utf8": "{}",
            }
        ],
        "requires_human_confirm": False,
    }
    res_mgr = ctx.invoke("tx_apply_patch", {"plan_id": "plan_mgr"})["data"]
    assert res_mgr["status"] == "rejected_protected_manager_metadata"
    assert nhd.read_text(encoding="utf-8") == '{"id": 1}'


def test_verify_static_gate_checks_ledger_sha_and_post_patch_lint(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_ver")
    mod_dir = tmp_path / "GimiFace"
    mod_dir.mkdir()
    ini = mod_dir / "mod.ini"
    ini.write_text(
        "[TextureOverrideCharFaceHeadDiffuse]\n"
        "hash = 12345678\n"
        "ps-t0 = ResourceCharFaceHeadDiffuse\n"
        "run = CommandList\\global\\ORFix\\ORFix\n"
        "[ResourceCharFaceHeadDiffuse]\n",
        encoding="utf-8",
    )

    h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    plan = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": h, "game_id": "gimi", "operations": ["fix_gi_face_this", "remove_face_orfix"]},
    )["data"]
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]
    assert tx["status"] == "committed"

    ver = ctx.invoke(
        "verify_static_gate",
        {
            "mod_root": str(mod_dir),
            "entry_ini": "mod.ini",
            "tx_id": tx["tx_id"],
            "game_id": "gimi",
            "recheck_operations": ["fix_gi_face_this", "remove_face_orfix"],
        },
    )["data"]
    assert ver["static_verified"] is True
    assert ver["render_verified"] is False
    check_map = {c["check"]: c["ok"] for c in ver["checks"]}
    assert check_map["ledger_sha256_integrity"] is True
    assert check_map["post_patch_lint_zero_errors"] is True
    assert check_map["idempotency_recheck_noop"] is True

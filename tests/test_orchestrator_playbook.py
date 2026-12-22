"""TDD tests for AI Repair Orchestrator (mod_diagnose_and_plan & mod_batch_audit) and patch cooldown gate."""

from __future__ import annotations

import hashlib
import json
import struct
from datetime import UTC, datetime, timedelta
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
    return bytes(hdr) + b"\xaa" * 16


def test_mod_diagnose_and_plan_builds_actionable_playbook_and_ready_plans(tmp_path: Path) -> None:
    mod_dir = tmp_path / "GimiBrokenChar"
    mod_dir.mkdir()
    ini_path = mod_dir / "mod.ini"
    ini_src = (
        "[TextureOverrideCharFaceHeadDiffuse]\n"
        "hash = 1111aaaa\n"
        "ps-t0 = ResourceCharFaceHeadDiffuse\n"
        "run = CommandList\\global\\ORFix\\ORFix\n"
        "[TextureOverrideCharBody]\n"
        "hash = 2222bbbb\n"
        "ps-t0 = ResourceNormal\n"
        "ps-t1 = ResourceBodyDiffuse\n"
        "ps-t2 = ResourceBodyLightMap\n"
        "run = CommandList\\TexFx\\T.0\n"
        "run = CommandList\\global\\ORFix\\ORFix\n"
        "[ResourceCharFaceHeadDiffuse]\n"
        "[ResourceNormal]\n"
        "[ResourceBodyDiffuse]\n"
        "filename = Body_Diffuse.dds\n"
        "[ResourceBodyLightMap]\n"
    )
    ini_path.write_text(ini_src, encoding="utf-8")
    dds_path = mod_dir / "Body_Diffuse.dds"
    dds_path.write_bytes(_make_dx10_dds(98))  # BC7_UNORM instead of BC7_UNORM_SRGB

    orig_ini_sha = hashlib.sha256(ini_path.read_bytes()).hexdigest()
    orig_dds_sha = hashlib.sha256(dds_path.read_bytes()).hexdigest()

    cat_path = tmp_path / "gimi_migrations.json"
    cat_path.write_text(
        json.dumps({"game_id": "gimi", "migrations": {"1111aaaa": "9999aaaa"}}),
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_orch")
    res = ctx.invoke(
        "mod_diagnose_and_plan",
        {
            "mod_root": str(mod_dir),
            "game_id": "gimi",
            "catalog_path": str(cat_path),
            "auto_stage_plans": True,
        },
    )
    assert res["ok"] is True
    data = res["data"]
    assert data["verdict"] == "auto_fixable"
    assert data["game_id"] == "gimi"
    # Pure dry-run: zero bytes modified on disk!
    assert hashlib.sha256(ini_path.read_bytes()).hexdigest() == orig_ini_sha
    assert hashlib.sha256(dds_path.read_bytes()).hexdigest() == orig_dds_sha

    # Playbook steps must guide AI clearly with exact tools and categories
    steps = data["playbook_steps"]
    cats = {s["category"] for s in steps}
    assert "ini_patch" in cats
    assert "hash_migration" in cats
    assert "texture_patch" in cats
    assert any(s["recommended_tool"] == "tx_apply_patch" for s in steps)

    # Pre-staged dry-run plans exist in plan_cache and can be applied directly by AI!
    staged_plans = data["staged_plans"]
    assert len(staged_plans) == 2  # 1 INI plan + 1 DDS DX10 sRGB plan
    applied_tx_ids: list[str] = []
    for sp in staged_plans:
        tx = ctx.invoke("tx_apply_patch", {"plan_id": sp["plan_id"]})
        assert tx["ok"] is True
        assert tx["data"]["status"] == "committed"
        applied_tx_ids.append(tx["data"]["tx_id"])

    # Verify applied INI and DDS on disk
    new_ini = ini_path.read_text(encoding="utf-8")
    assert "this = ResourceCharFaceHeadDiffuse" in new_ini
    assert "hash = 9999aaaa" in new_ini
    assert new_ini.index("ORFix") < new_ini.index("TexFx")
    assert struct.unpack_from("<I", dds_path.read_bytes(), 128)[0] == 99  # BC7_UNORM_SRGB

    # Static verification gate passes after applying orchestrator plans
    ver = ctx.invoke(
        "verify_static_gate",
        {
            "mod_root": str(mod_dir),
            "entry_ini": "mod.ini",
            "tx_id": applied_tx_ids[0],
            "game_id": "gimi",
        },
    )
    assert ver["data"]["static_verified"] is True
    assert ver["data"]["render_verified"] is False


def test_orchestrator_enforces_drm_host_freeze_and_major_patch_cooldown(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_gates")

    # 1. DRM protected mod -> immediate abort, no staged plans
    drm_dir = tmp_path / "PaidMod"
    drm_dir.mkdir()
    (drm_dir / "d3d11.dll").write_bytes(b"PRIVATE")
    (drm_dir / "mod.ini").write_text("[TextureOverrideX]\nhash = 12345678\n", encoding="utf-8")
    drm_res = ctx.invoke("mod_diagnose_and_plan", {"mod_root": str(drm_dir), "game_id": "gimi"})
    assert drm_res["ok"] is True
    assert drm_res["data"]["verdict"] == "blocked_drm"
    assert drm_res["data"]["staged_plans"] == []

    # 2. Major-patch cooldown active (released 4 hours ago < 24h default) -> freezes mod writes
    clean_dir = tmp_path / "EfmiChar"
    clean_dir.mkdir()
    (clean_dir / "mod.ini").write_text(
        "[ResourceMergedSkeletonDataRW]\ntype = RWBuffer\nformat = R32G32B32A32_FLOAT\n",
        encoding="utf-8",
    )
    recent_patch = (datetime.now(UTC) - timedelta(hours=4)).isoformat()
    cd_res = ctx.invoke(
        "mod_diagnose_and_plan",
        {
            "mod_root": str(clean_dir),
            "game_id": "efmi",
            "patch_release_utc": recent_patch,
            "auto_stage_plans": True,
        },
    )
    assert cd_res["ok"] is True
    assert cd_res["data"]["verdict"] == "host_frozen"
    assert cd_res["data"]["major_patch_cooldown"]["active"] is True
    assert cd_res["data"]["staged_plans"] == []

    # 3. Stale game-dir d3d11.dll -> host_frozen
    game_dir = tmp_path / "GameDir"
    game_dir.mkdir()
    (game_dir / "d3d11.dll").write_bytes(b"STALE")
    host_res = ctx.invoke(
        "mod_diagnose_and_plan",
        {
            "mod_root": str(clean_dir),
            "game_id": "efmi",
            "mods_root": str(tmp_path),
            "game_exe_dir": str(game_dir),
            "auto_stage_plans": True,
        },
    )
    assert host_res["ok"] is True
    assert host_res["data"]["verdict"] == "host_frozen"
    assert host_res["data"]["staged_plans"] == []


def test_mod_batch_audit_scans_mods_root_buckets_verdicts_and_links_conflicts(
    tmp_path: Path,
) -> None:
    mods_root = tmp_path / "Mods"
    mods_root.mkdir()

    # 1. Healthy mod
    m_ok = mods_root / "HealthyMod"
    m_ok.mkdir()
    (m_ok / "mod.ini").write_text("[TextureOverrideOk]\nhash = aaaa1111\n", encoding="utf-8")

    # 2. Auto-fixable mod (ZZMI missing ref) + hash collision with ConflictMod
    m_fix = mods_root / "FixableMod"
    m_fix.mkdir()
    (m_fix / "mod.ini").write_text(
        "[TextureOverrideEllen]\n"
        "hash = deadbeef\n"
        "match_first_index = 0\n"
        "Resource\\ZZMI\\Diffuse = ResourceEllenDiffuse\n"
        "run = CommandList\\ZZMI\\SetTextures\n"
        "[ResourceEllenDiffuse]\n",
        encoding="utf-8",
    )

    # 3. Conflicting mod sharing deadbeef
    m_conf = mods_root / "ConflictMod"
    m_conf.mkdir()
    (m_conf / "mod.ini").write_text(
        "[TextureOverrideEllenAlt]\nhash = deadbeef\nmatch_first_index = 0\n",
        encoding="utf-8",
    )

    # 4. DRM mod
    m_drm = mods_root / "LockedMod"
    m_drm.mkdir()
    (m_drm / "secret.enc").write_bytes(b"\x00\x01")
    (m_drm / "mod.ini").write_text("[TextureOverrideSecret]\nhash = 77777777\n", encoding="utf-8")

    # 5. Disabled mod (must be skipped)
    m_dis = mods_root / "DISABLED_OldMod"
    m_dis.mkdir()
    (m_dis / "mod.ini").write_text("[TextureOverrideOld]\nhash = deadbeef\n", encoding="utf-8")

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_batch")
    res = ctx.invoke("mod_batch_audit", {"mods_root": str(mods_root), "game_id": "zzmi"})
    assert res["ok"] is True
    data = res["data"]
    assert data["mod_count"] == 4
    by_name = {m["mod_name"]: m for m in data["mods"]}
    assert "DISABLED_OldMod" not in by_name
    assert by_name["HealthyMod"]["verdict"] == "healthy"
    assert by_name["LockedMod"]["verdict"] == "blocked_drm"
    assert by_name["FixableMod"]["conflict_count"] >= 1
    assert by_name["ConflictMod"]["conflict_count"] >= 1
    assert data["verdict_counts"]["blocked_drm"] == 1
    assert data["hash_collision_count"] == 1

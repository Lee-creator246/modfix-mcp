"""TDD tests for F0 host environment probe/core-lib audit and F1 workspace/runtime log scanner."""

from __future__ import annotations

from pathlib import Path

from modfix_mcp.server import ModfixContext


def test_env_probe_host_uses_cst_ignoring_commented_d3dx_flags(tmp_path: Path) -> None:
    loader = tmp_path / "WWMI"
    loader.mkdir()
    (loader / "d3dx.ini").write_text(
        "[Loader]\n"
        "delay = 100\n"
        "[Include]\n"
        "exclude_recursive = DISABLED*\n"
        "[System]\n"
        "; force_cpu_affinity = 1\n"
        "[Hunting]\n"
        "; hunting = 1\n"
        "hunting = 0\n"
        "[Logging]\n"
        "; calls = 1\n"
        "debug = 0\n",
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    res = ctx.invoke("env_probe_host", {"game_id": "wwmi", "loader_root": str(loader)})
    assert res["ok"] is True
    flags = res["data"]["d3dx_flags"]
    assert flags["present"] is True
    assert flags["has_exclude_disabled"] is True
    assert flags["force_cpu_affinity_on"] is False
    assert flags["hunting_enabled"] is False
    assert flags["debug_logging_on"] is False
    assert flags["loader_delay_ms"] == 100
    assert any(w["code"] == "WWMI_DELAY_TOO_LOW" for w in res["data"]["preflight_warnings"])


def test_mod_scan_workspace_detects_binary_ini_drm_intrusive_tags_and_infers_game(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")

    # 1. Clean ZZMI mod with intrusive manager tag ($managed_slot_id) and ignored marker
    zz_dir = tmp_path / "EllenMod"
    zz_dir.mkdir()
    (zz_dir / ".JASM_meta.json").write_text("{}", encoding="utf-8")
    (zz_dir / "mod.ini").write_text(
        "[Constants]\n"
        "global $managed_slot_id = 1\n"
        "[TextureOverrideEllen]\n"
        "hash = aabbccdd\n"
        "run = CommandList\\ZZMI\\SetTextures\n",
        encoding="utf-8",
    )
    scan_zz = ctx.invoke("mod_scan_workspace", {"mod_root": str(zz_dir)})
    assert scan_zz["ok"] is True
    assert scan_zz["data"]["protection_status"] == "clean"
    assert scan_zz["data"]["inferred_game_id"] == "zzmi"
    assert "$managed_slot_id" in scan_zz["data"]["intrusive_manager_tags_found"]
    assert ".JASM_meta.json" in scan_zz["data"]["manager_markers_found"]

    # 2. Encrypted/binary obfuscated .ini must trigger unsupported_drm_protected
    enc_dir = tmp_path / "EncryptedMod"
    enc_dir.mkdir()
    (enc_dir / "mod.ini").write_bytes(b"\x00\x01\xff\xfeENCRYPTED_BLOB\x00\x00")
    scan_enc = ctx.invoke("mod_scan_workspace", {"mod_root": str(enc_dir)})
    assert scan_enc["ok"] is True
    assert scan_enc["data"]["protection_status"] == "unsupported_drm_protected"
    assert any("mod.ini" in sig for sig in scan_enc["data"]["drm_signals"])


def test_mod_parse_runtime_log_slices_last_reload_and_categorizes_errors(tmp_path: Path) -> None:
    log_file = tmp_path / "d3d11_log.txt"
    log_file.write_text(
        "Parsing d3dx.ini\n"
        "Error opening stale_old_run.buf\n"
        "Reloading configuration...\n"
        "Loading Z:\\home\\deck\\Games\\WWMI\\Mods\\Char\\mod.ini\n"
        "Error opening missing_body.dds\n"
        "WARNING: Duplicate section [TextureOverrideBody]\n"
        "error X3000: unrecognized identifier '\ufeff'\n"
        "RecreateCompatibleTexture failed\n"
        "Exception 0xc0000005 in d3dcompiler_47.dll\n",
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    res = ctx.invoke("mod_parse_runtime_log", {"log_path": str(log_file), "last_reload_only": True})
    assert res["ok"] is True
    data = res["data"]
    assert data["is_proton_linux"] is True
    assert data["slice_start_line"] == 3
    assert data["error_count"] == 5
    cats = data["category_counts"]
    assert cats["missing_file"] == 1
    assert cats["duplicate_entry"] == 1
    assert cats["shader_compile"] == 1
    assert cats["texture_mismatch"] == 1
    assert cats["crash_code"] == 1
    assert all("stale_old_run.buf" not in e["text"] for e in data["errors"])

"""TDD tests for unified modfix-mcp product CLI: diagnose, repair (--apply/--confirm), batch, rollback, harvest, render-preview, tools-check."""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path

from modfix_mcp.cli import main as cli_main


def test_cli_diagnose_repair_apply_and_rollback_closed_loop(tmp_path: Path, capsys) -> None:
    state_dir = tmp_path / ".modfix"
    mod_dir = tmp_path / "EfmiChar"
    mod_dir.mkdir()
    ini = mod_dir / "mod.ini"
    orig = (
        "[ResourceMergedSkeletonDataRW]\n"
        "type = RWBuffer\n"
        "format = R32G32B32A32_FLOAT\n"
    )
    ini.write_text(orig, encoding="utf-8")
    orig_sha = hashlib.sha256(ini.read_bytes()).hexdigest()

    # 1. diagnose (pure dry-run)
    rc_d = cli_main(
        ["diagnose", str(mod_dir), "--game", "efmi", "--gpu", "intel", "--state-root", str(state_dir)]
    )
    assert rc_d == 0
    diag = json.loads(capsys.readouterr().out)
    assert diag["verdict"] == "auto_fixable"
    assert hashlib.sha256(ini.read_bytes()).hexdigest() == orig_sha

    # 2. repair without --apply stays dry-run
    rc_dry = cli_main(
        ["repair", str(mod_dir), "--game", "efmi", "--gpu", "intel", "--state-root", str(state_dir)]
    )
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["mode"] == "dry_run"
    assert hashlib.sha256(ini.read_bytes()).hexdigest() == orig_sha

    # 3. repair --apply commits atomically + runs verify_static_gate
    rc_app = cli_main(
        [
            "repair",
            str(mod_dir),
            "--game",
            "efmi",
            "--gpu",
            "intel",
            "--apply",
            "--state-root",
            str(state_dir),
        ]
    )
    assert rc_app == 0
    app_out = json.loads(capsys.readouterr().out)
    assert app_out["mode"] == "applied"
    assert len(app_out["applied_transactions"]) == 1
    tx_id = app_out["applied_transactions"][0]["tx_id"]
    assert app_out["static_verification"]["static_verified"] is True
    assert app_out["static_verification"]["render_verified"] is False
    assert "RWStructuredBuffer" in ini.read_text(encoding="utf-8")

    # 4. rollback restores original byte-for-byte
    rc_rb = cli_main(["rollback", tx_id, "--state-root", str(state_dir)])
    assert rc_rb == 0
    rb_out = json.loads(capsys.readouterr().out)
    assert rb_out["verified_sha256_match"] is True
    assert hashlib.sha256(ini.read_bytes()).hexdigest() == orig_sha


def test_cli_batch_harvest_render_preview_and_tools_check(tmp_path: Path, capsys) -> None:
    state_dir = tmp_path / ".modfix"
    mods_root = tmp_path / "Mods"
    m1 = mods_root / "GoodMod"
    m1.mkdir(parents=True)
    (m1 / "mod.ini").write_text("[TextureOverrideA]\nhash = abcd1234\n", encoding="utf-8")

    # 1. harvest
    out_cat = tmp_path / "gimi_local.json"
    rc_h = cli_main(
        ["harvest", str(mods_root), "--game", "gimi", "--output", str(out_cat)]
    )
    assert rc_h == 0
    h_out = json.loads(capsys.readouterr().out)
    assert h_out["verified_hash_count"] == 1
    assert out_cat.exists()

    # 2. batch
    rc_b = cli_main(
        [
            "batch",
            str(mods_root),
            "--game",
            "gimi",
            "--catalog",
            str(out_cat),
            "--state-root",
            str(state_dir),
        ]
    )
    assert rc_b == 0
    b_out = json.loads(capsys.readouterr().out)
    assert b_out["mod_count"] == 1
    assert b_out["mods"][0]["verdict"] == "healthy"

    # 3. render-preview
    pos = tmp_path / "p.buf"
    ib = tmp_path / "i.ib"
    pos.write_bytes(
        struct.pack("<fff", 0.0, 0.0, 0.0) + b"\x00" * 28
        + struct.pack("<fff", 1.0, 0.0, 0.0) + b"\x00" * 28
        + struct.pack("<fff", 0.0, 1.0, 0.0) + b"\x00" * 28
    )
    ib.write_bytes(struct.pack("<III", 0, 1, 2))
    out_prev = tmp_path / "previews"
    rc_r = cli_main(
        ["render-preview", str(pos), str(ib), "--out-dir", str(out_prev), "--size", "48"]
    )
    assert rc_r == 0
    r_out = json.loads(capsys.readouterr().out)
    assert r_out["geometry_healthy"] is True
    assert (out_prev / "front.png").exists()

    # 4. tools-check (read-only, never creates .modfix)
    clean_cwd = tmp_path / "clean_cwd"
    clean_cwd.mkdir()
    rc_t = cli_main(["tools-check"])
    assert rc_t == 0
    t_out = json.loads(capsys.readouterr().out)
    assert "texconv" in t_out["tools"]
    assert t_out["tools"]["texconv"]["license"] == "MIT"

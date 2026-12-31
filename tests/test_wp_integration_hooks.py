"""Integration tests for the hooks that wire the WP modules into the existing tools."""

from __future__ import annotations

import json
from pathlib import Path


def test_cli_keybinds_mod_verified_allows_safe_remap(tmp_path: Path, capsys) -> None:
    from modfix_mcp.cli import main as cli_main

    mod_dir = tmp_path / "VerifiedMod"
    mod_dir.mkdir()
    ini_p = mod_dir / "mod.ini"
    ini_p.write_text(
        "[KeyToggle]\n"
        "condition = $active == 1\n"
        "key = ctrl 0\n"
        "type = cycle\n"
        "$v = 0,1\n",
        encoding="utf-8",
    )
    state_root = tmp_path / ".modfix"
    rc = cli_main(
        [
            "keybinds",
            str(mod_dir),
            "--game",
            "zzmi",
            "--auto-adapt",
            "--apply",
            "--mod-verified",
            "--state-root",
            str(state_root),
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "applied"
    txt = ini_p.read_text(encoding="utf-8")
    assert "key = ctrl 0" not in txt
    key_line = next(ln for ln in txt.splitlines() if ln.startswith("key ="))
    assert key_line.split("=", 1)[1].strip().startswith("no_modifiers")
    assert "alt" not in key_line.lower().replace("no_alt", "")


def _ctx(tmp_path: Path):
    from modfix_mcp.server import ModfixContext

    return ModfixContext(state_root=tmp_path / ".modfix", session_id="s_hooks")


def test_efmi_merged_skeleton_buffer_type_closed_loop(tmp_path: Path) -> None:
    """`type = Buffer` (missed by the old Intel-only rule) is linted, planned, applied, then NO_OP."""
    mod_dir = tmp_path / "EFMI_Buf"
    mod_dir.mkdir()
    ini_path = mod_dir / "mod.ini"
    ini_path.write_text(
        "[ResourceMergedSkeletonDataRW]\r\ntype = Buffer\r\nformat = R32G32B32A32_FLOAT\r\n",
        encoding="utf-8",
        newline="",
    )
    ctx = _ctx(tmp_path)
    cst_h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    lint = ctx.invoke("ini_lint_static", {"cst_handle": cst_h, "game_id": "efmi", "gpu_vendor": "nvidia"})
    errs = [d for d in lint["data"]["diagnostics"] if d["severity"] == "error"]
    assert [d["rule_id"] for d in errs] == ["EFMI_MERGED_SKELETON_LEGACY_BUFFER"]

    plan = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": cst_h, "game_id": "efmi", "operations": ["fix_efmi_merged_skeleton_buffer"]},
    )["data"]
    assert plan["status"] == "ready"
    assert ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]["status"] == "committed"
    raw = ini_path.read_bytes()
    assert b"type = RWStructuredBuffer\r\n" in raw and b"stride = 16\r\n" in raw
    assert b"format" not in raw

    cst2 = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    again = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": cst2, "game_id": "efmi", "operations": ["fix_efmi_merged_skeleton_buffer"]},
    )["data"]
    assert again["status"] == "no_op"

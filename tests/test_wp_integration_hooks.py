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

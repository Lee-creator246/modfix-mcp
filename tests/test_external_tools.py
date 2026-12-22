"""TDD tests for open-source external toolchain discovery (.tools, tools_config.json, env, multi-version Blender)."""

from __future__ import annotations

import json
from pathlib import Path

from modfix_mcp.server import ModfixContext


def test_external_tool_discovery_priority_config_portable_and_env(
    tmp_path: Path, monkeypatch
) -> None:
    from modfix_mcp.external_tools import build_tools_inventory, resolve_external_tool

    repo_dir = tmp_path / "repo"
    state_dir = tmp_path / ".modfix"
    (repo_dir / ".tools" / "directxtex").mkdir(parents=True)
    state_dir.mkdir(parents=True)

    # 1. Portable .tools/ discovery finds texconv without PATH
    portable_texconv = repo_dir / ".tools" / "directxtex" / "texconv.exe"
    portable_texconv.write_bytes(b"MZ")
    found = resolve_external_tool("texconv", state_root=state_dir, repo_root=repo_dir)
    assert found is not None
    assert Path(found).resolve() == portable_texconv.resolve()

    # 2. tools_config.json overrides portable .tools/
    cfg_texconv = tmp_path / "custom_texconv.exe"
    cfg_texconv.write_bytes(b"MZ")
    (state_dir / "tools_config.json").write_text(
        json.dumps({"texconv": str(cfg_texconv)}), encoding="utf-8"
    )
    found_cfg = resolve_external_tool("texconv", state_root=state_dir, repo_root=repo_dir)
    assert found_cfg is not None
    assert Path(found_cfg).resolve() == cfg_texconv.resolve()

    # 3. MODFIX_TOOL_TEXCONV env var overrides tools_config.json
    env_texconv = tmp_path / "env_texconv.exe"
    env_texconv.write_bytes(b"MZ")
    monkeypatch.setenv("MODFIX_TOOL_TEXCONV", str(env_texconv))
    found_env = resolve_external_tool("texconv", state_root=state_dir, repo_root=repo_dir)
    assert found_env is not None
    assert Path(found_env).resolve() == env_texconv.resolve()

    # 4. Inventory includes MIT/BSD open-source metadata & install hints
    inv = build_tools_inventory(state_root=state_dir, repo_root=repo_dir)
    assert inv["texconv"]["license"] == "MIT"
    assert "winget" in inv["texconv"]["install_hint"]
    assert inv["flip"]["license"] == "BSD-3-Clause"
    assert inv["texconv"]["detected"] is True


def test_blender_multi_version_discovery_skips_disallowed_4_2_for_wwmi(tmp_path: Path) -> None:
    from modfix_mcp.external_tools import discover_blender_installations

    repo_dir = tmp_path / "repo"
    b42 = repo_dir / ".tools" / "Blender 4.2" / "blender.exe"
    b41 = repo_dir / ".tools" / "Blender 4.1" / "blender.exe"
    b42.parent.mkdir(parents=True)
    b41.parent.mkdir(parents=True)
    b42.write_bytes(b"MZ")
    b41.write_bytes(b"MZ")

    disc = discover_blender_installations(
        state_root=tmp_path / ".modfix",
        repo_root=repo_dir,
        disallowed_versions=["4.2"],
    )
    assert disc["selected"] is not None
    assert Path(disc["selected"]["path"]).resolve() == b41.resolve()
    assert disc["selected"]["version"].startswith("4.1")
    assert any(inst["version"].startswith("4.2") and inst["disallowed"] for inst in disc["installations"])

    # Also verify patch_plan_mesh_blender uses portable tools_config seamlessly
    state_dir = tmp_path / ".modfix"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "tools_config.json").write_text(json.dumps({"blender": str(b41)}), encoding="utf-8")
    mod_dir = tmp_path / "WWMIMod"
    mod_dir.mkdir()
    ctx = ModfixContext(state_root=state_dir, session_id="s_ext_bl")
    res = ctx.invoke(
        "patch_plan_mesh_blender",
        {"mod_root": str(mod_dir), "game_id": "wwmi", "operation": "reexport_validate"},
    )
    assert res["ok"] is True
    assert res["data"]["blender_detected"] is True
    assert Path(res["data"]["blender_path"]).resolve() == b41.resolve()

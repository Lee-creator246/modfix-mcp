"""TDD tests for patch_plan_mesh_blender multi-version headless script templates and safety guards."""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

from modfix_mcp.server import ModfixContext


def test_blender_planner_blocks_wwmi_4_2_and_suggests_safe_versions(tmp_path: Path) -> None:
    mod_dir = tmp_path / "WWMI_Rover"
    mod_dir.mkdir()

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_bl_wwmi")
    res = ctx.invoke(
        "patch_plan_mesh_blender",
        {
            "mod_root": str(mod_dir),
            "game_id": "wwmi",
            "operation": "reexport_validate",
            "blender_version": "4.2.3",
        },
    )
    assert res["ok"] is True
    data = res["data"]
    assert data["status"] == "blocked_disallowed_blender_version"
    assert "4.2" in data["disallowed_versions"]
    assert data["staged_script_path"] is None
    assert data["requires_human_confirm"] is True
    assert len(data["blender_profile"]["recommended_versions"]) >= 1
    assert all(not v.startswith("4.2") for v in data["blender_profile"]["recommended_versions"])


def test_blender_planner_adapts_api_across_3_6_and_4_1_plus_and_stages_safely(
    tmp_path: Path,
) -> None:
    mod_dir = tmp_path / "GIMI_Char"
    mod_dir.mkdir()
    blend_file = mod_dir / "char.blend"
    blend_file.write_bytes(b"BLENDER-v306")

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_bl_api")

    # 1. Blender 3.6 LTS: transfer_uv_and_normals uses use_auto_smooth / calc_normals_split
    res_36 = ctx.invoke(
        "patch_plan_mesh_blender",
        {
            "mod_root": str(mod_dir),
            "game_id": "gimi",
            "operation": "transfer_uv_and_normals",
            "blender_version": "3.6.12",
            "input_mesh_rel": "char.blend",
        },
    )
    assert res_36["ok"] is True
    d36 = res_36["data"]
    assert d36["status"] == "external_tool_plan"
    assert d36["blender_profile"]["api_tier"] == "blender_3_6"
    assert d36["script_ast_verified"] is True
    assert d36["timers_free_verified"] is True
    p36 = Path(d36["staged_script_path"])
    assert p36.exists()
    # Must be staged inside .modfix/sessions/, NEVER inside user mod_dir
    assert mod_dir.resolve() not in p36.resolve().parents
    src_36 = p36.read_text(encoding="utf-8")
    assert hashlib.sha256(src_36.encode("utf-8")).hexdigest() == d36["staged_script_sha256"]
    assert "use_auto_smooth" in src_36
    assert "bpy.app.timers" not in src_36
    ast.parse(src_36)

    # 2. Blender 4.3+: transfer_uv_and_normals must NOT reference removed use_auto_smooth
    res_43 = ctx.invoke(
        "patch_plan_mesh_blender",
        {
            "mod_root": str(mod_dir),
            "game_id": "gimi",
            "operation": "transfer_uv_and_normals",
            "blender_version": "4.3.2",
            "input_mesh_rel": "char.blend",
        },
    )
    assert res_43["ok"] is True
    d43 = res_43["data"]
    assert d43["blender_profile"]["api_tier"] == "blender_4_1_plus"
    src_43 = Path(d43["staged_script_path"]).read_text(encoding="utf-8")
    assert "use_auto_smooth" not in src_43
    assert "normals_split_custom_set" in src_43
    assert "bpy.app.timers" not in src_43
    ast.parse(src_43)

    # Verify CLI invocation includes headless isolation flags and --python-exit-code 1
    cmd = d43["planned_command"]
    assert "-b" in cmd
    assert "--factory-startup" in cmd
    assert "--python-exit-code" in cmd
    assert "--python" in cmd
    assert "--" in cmd


def test_blender_planner_supports_all_five_operations_and_game_contracts(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_bl_ops")

    # 1. EFMI Unity left-handed X mirror operation
    efmi_dir = tmp_path / "EFMI_Char"
    efmi_dir.mkdir()
    res_efmi = ctx.invoke(
        "patch_plan_mesh_blender",
        {
            "mod_root": str(efmi_dir),
            "game_id": "efmi",
            "operation": "mirror_x_unity_efmi",
            "blender_version": "4.1.1",
        },
    )
    assert res_efmi["ok"] is True
    efmi_data = res_efmi["data"]
    assert efmi_data["blender_profile"]["coordinate_system"] == "unity_left_handed_x_mirror_for_blender"
    efmi_src = Path(efmi_data["staged_script_path"]).read_text(encoding="utf-8")
    assert "scale.x" in efmi_src
    assert "flip_normals" in efmi_src
    ast.parse(efmi_src)

    # 2. WWMI 8-VG weight normalization (on safe version 4.1.1)
    wwmi_dir = tmp_path / "WWMI_Safe"
    wwmi_dir.mkdir()
    res_wwmi = ctx.invoke(
        "patch_plan_mesh_blender",
        {
            "mod_root": str(wwmi_dir),
            "game_id": "wwmi",
            "operation": "normalize_weights",
            "blender_version": "4.1.1",
        },
    )
    assert res_wwmi["ok"] is True
    assert res_wwmi["data"]["blender_profile"]["max_influences"] == 8
    wwmi_src = Path(res_wwmi["data"]["staged_script_path"]).read_text(encoding="utf-8")
    assert "MAX_INFLUENCES = 8" in wwmi_src
    assert "MAX_BONE_PALETTE = 256" in wwmi_src
    ast.parse(wwmi_src)

    # 3. GIMI vertex color outline channel A vs ZZMI channel R
    gimi_dir = tmp_path / "GIMI_VC"
    gimi_dir.mkdir()
    res_vc_gimi = ctx.invoke(
        "patch_plan_mesh_blender",
        {
            "mod_root": str(gimi_dir),
            "game_id": "gimi",
            "operation": "fix_vertex_color_outline",
            "blender_version": "4.0.2",
        },
    )
    assert res_vc_gimi["ok"] is True
    src_vc_gimi = Path(res_vc_gimi["data"]["staged_script_path"]).read_text(encoding="utf-8")
    assert 'OUTLINE_CHANNEL = "A"' in src_vc_gimi
    assert "color_attributes" in src_vc_gimi
    ast.parse(src_vc_gimi)

    res_vc_zzmi = ctx.invoke(
        "patch_plan_mesh_blender",
        {
            "mod_root": str(gimi_dir),
            "game_id": "zzmi",
            "operation": "fix_vertex_color_outline",
            "blender_version": "3.6.10",
            "outline_value": 128,
        },
    )
    assert res_vc_zzmi["ok"] is True
    src_vc_zzmi = Path(res_vc_zzmi["data"]["staged_script_path"]).read_text(encoding="utf-8")
    assert 'OUTLINE_CHANNEL = "R"' in src_vc_zzmi
    assert "OUTLINE_VALUE_U8 = 128" in src_vc_zzmi
    ast.parse(src_vc_zzmi)

    # 4. Unsupported operation raises clean error envelope
    bad_op = ctx.invoke(
        "patch_plan_mesh_blender",
        {
            "mod_root": str(gimi_dir),
            "game_id": "gimi",
            "operation": "delete_everything",
            "blender_version": "4.1.1",
        },
    )
    assert bad_op["ok"] is False


def test_blender_ast_guard_rejects_timers_and_blocking_input() -> None:
    from modfix_mcp.blender_templates import verify_headless_script_safety

    ok, issues = verify_headless_script_safety("import bpy\nprint(bpy.app.version)\n")
    assert ok is True
    assert issues == []

    bad_timers, issues_t = verify_headless_script_safety(
        "import bpy\nbpy.app.timers.register(lambda: None)\n"
    )
    assert bad_timers is False
    assert any("bpy.app.timers" in msg for msg in issues_t)

    bad_input, issues_i = verify_headless_script_safety("ans = input('continue?')\n")
    assert bad_input is False
    assert any("input()" in msg for msg in issues_i)

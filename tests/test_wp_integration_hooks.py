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


def test_registry_canonical_remap_through_patch_plan_and_tx(tmp_path: Path) -> None:
    """fi=9301 on a registry hash is flagged even with overrule, and remapped to 2300.2 in every INI."""
    mod_dir = tmp_path / "Fluorite_Recolor"
    mod_dir.mkdir()
    (mod_dir / "main.ini").write_text(
        "[ShaderOverrideBodyVS]\n"
        "hash = 784e51029d4eee9c\n"
        "filter_index = 9301\n"
        "allow_duplicate_hash = overrule\n"
        "[TextureOverrideBody]\n"
        "hash = 0badc0de\n"
        "if vs == 9301\n"
        "    handling = skip\n"
        "endif\n",
        encoding="utf-8",
    )
    (mod_dir / "extra.ini").write_text(
        "[TextureOverrideFace]\nhash = 0badc0df\nif ps != 9301\n    handling = skip\nendif\n",
        encoding="utf-8",
    )
    ctx = _ctx(tmp_path)
    cst_h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "main.ini"})["data"]["cst_handle"]
    lint = ctx.invoke("ini_lint_static", {"cst_handle": cst_h, "game_id": "efmi"})
    assert "SHADER_FI_NONCANONICAL" in {d["rule_id"] for d in lint["data"]["diagnostics"]}

    plan = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": cst_h, "game_id": "efmi", "operations": ["link_shader_filter_index"]},
    )["data"]
    assert plan["status"] == "ready"
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"], "human_confirmed": True})["data"]
    assert tx["status"] == "committed", tx
    main_txt = (mod_dir / "main.ini").read_text(encoding="utf-8")
    extra_txt = (mod_dir / "extra.ini").read_text(encoding="utf-8")
    assert "filter_index = 2300.2" in main_txt and "if vs == 2300.2" in main_txt
    assert "if ps != 2300.2" in extra_txt
    assert "9301" not in main_txt + extra_txt

    cst2 = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "main.ini"})["data"]["cst_handle"]
    lint2 = ctx.invoke("ini_lint_static", {"cst_handle": cst2, "game_id": "efmi"})
    assert "SHADER_FI_NONCANONICAL" not in {d["rule_id"] for d in lint2["data"]["diagnostics"]}


def test_nrmm_overrule_downgrade_lint_plan_requires_confirm(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    mod_dir = mods / "_MANAGED_" / "group_1" / "ModA"
    mod_dir.mkdir(parents=True)
    backup = "[ShaderOverrideX]\nhash = 1111222233334444\nfilter_index = 202\nallow_duplicate_hash = overrule\n"
    (mod_dir / "mod.ini_managed_backup").write_text(backup, encoding="utf-8")
    (mod_dir / "mod.ini").write_text(backup.replace("= overrule", "= true"), encoding="utf-8")
    ctx = _ctx(tmp_path)
    cst_h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    lint = ctx.invoke("ini_lint_static", {"cst_handle": cst_h, "game_id": "efmi"})
    assert "NRMM_OVERRULE_DOWNGRADE" in {d["rule_id"] for d in lint["data"]["diagnostics"]}
    plan = ctx.invoke(
        "patch_plan_ini", {"cst_handle": cst_h, "game_id": "efmi", "operations": ["restore_nrmm_overrule"]}
    )["data"]
    assert plan["status"] == "ready" and plan["requires_human_confirm"] is True
    refused = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]
    assert refused["status"] != "committed"
    assert "= true" in (mod_dir / "mod.ini").read_text(encoding="utf-8")
    ok = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"], "human_confirmed": True})["data"]
    assert ok["status"] == "committed"
    assert "allow_duplicate_hash = overrule" in (mod_dir / "mod.ini").read_text(encoding="utf-8")
    assert (mod_dir / "mod.ini_managed_backup").read_text(encoding="utf-8") == backup


def test_structure_hooks_candidates_scan_and_namespace(tmp_path: Path) -> None:
    mod_dir = tmp_path / "Mods" / "QiuLi"
    (mod_dir / "Texture").mkdir(parents=True)
    (mod_dir / "Texture" / "Body.dds").write_bytes(b"DDS ")
    (mod_dir / "mod.ini").write_text(
        "[TextureOverrideBody]\nhash = 12345678\nps-t0 = ResourceBody\n"
        "[ResourceBody]\nfilename = Buffer/Body.dds\n",
        encoding="utf-8",
    )
    ctx = _ctx(tmp_path)
    scan = ctx.invoke("mod_scan_workspace", {"mod_root": str(mod_dir)})["data"]
    codes = {d.get("rule_id") or d.get("code") for d in scan["structure_diagnostics"]}
    assert "MISSING_PREVIEW" in codes

    cst_h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    lint = ctx.invoke("ini_lint_static", {"cst_handle": cst_h, "game_id": "efmi"})["data"]["diagnostics"]
    missing = next(d for d in lint if d["rule_id"] == "INI_MISSING_REFERENCED_FILE")
    assert any("Texture/Body.dds" in str(c) for c in missing.get("candidates", []))
    assert "MISSING_NAMESPACE" in {d["rule_id"] for d in lint}

    plan = ctx.invoke(
        "patch_plan_ini", {"cst_handle": cst_h, "game_id": "efmi", "operations": ["inject_namespace"]}
    )["data"]
    assert plan["status"] == "ready"
    assert "+namespace = batchfix\\" in plan["unified_diff"]


def test_batch_audit_hash_risk_classes_and_duplicate_copies(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    shared = "namespace = fake\\{n}\n[TextureOverrideBody]\nhash = 29122995\nmatch_index_count = 13692\n"
    for rel in ("_MANAGED_/group_1/SkinA", "_MANAGED_/group_1/SkinB", "_MANAGED_/group_2/OtherChar"):
        d = mods / rel
        d.mkdir(parents=True)
        (d / "mod.ini").write_text(shared.format(n=d.name), encoding="utf-8")
    for name in ("HUDControl_v1.0", "HUDControl_v1.3"):
        d = mods / name
        d.mkdir(parents=True)
        (d / "plugin.ini").write_text(f"namespace = fake\\{name.replace('.', '_')}\n[Present]\n", encoding="utf-8")

    ctx = _ctx(tmp_path)
    data = ctx.invoke("mod_batch_audit", {"mods_root": str(mods), "game_id": "efmi"})["data"]
    coll = data["hash_collisions"]["29122995"]
    assert coll["risk_class"] == "co_deploy_risk"
    assert data["hash_risk_summary"]["by_class"]["co_deploy_risk"] >= 1
    assert data["duplicate_copies"]
    assert "HUDControl" in json.dumps(data["duplicate_copies"])


def test_confirm_required_plans_are_not_advertised_as_p1_auto(tmp_path: Path) -> None:
    """Review P2: a staged plan with requires_human_confirm must be a P2_CONFIRM step."""
    from modfix_mcp.orchestrator import diagnose_and_plan_mod

    mod_dir = tmp_path / "Mods" / "_MANAGED_" / "group_1" / "ModA"
    mod_dir.mkdir(parents=True)
    backup = (
        "namespace = fake\\moda\n[ShaderOverrideX]\nhash = 1111222233334444\n"
        "filter_index = 202\nallow_duplicate_hash = overrule\n"
    )
    (mod_dir / "mod.ini_managed_backup").write_text(backup, encoding="utf-8")
    (mod_dir / "mod.ini").write_text(backup.replace("= overrule", "= true"), encoding="utf-8")
    ctx = _ctx(tmp_path)
    for staged in (True, False):
        rep = diagnose_and_plan_mod(ctx, str(mod_dir), game_id="efmi", auto_stage_plans=staged)
        nrmm_steps = [s for s in rep["playbook_steps"] if "restore_nrmm_overrule" in json.dumps(s)]
        assert nrmm_steps, rep["playbook_steps"]
        for s in nrmm_steps:
            assert s["priority"] == "P2_CONFIRM" and s["risk_tier"] == "needs_human_confirm"
            assert "human_confirmed" not in s["recommended_args"]

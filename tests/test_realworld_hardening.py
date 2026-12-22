"""TDD tests for real-world hardening discovered from 2,000+ live EFMI/ZZMI/SRMI mods."""

from __future__ import annotations

import struct
from pathlib import Path

from modfix_mcp.server import ModfixContext


def test_cst_handles_region_arrow_customshader_and_unused_vs_used_missing_files(
    tmp_path: Path,
) -> None:
    mod_dir = tmp_path / "EfmiReal"
    mod_dir.mkdir()
    (mod_dir / "present.buf").write_bytes(b"\x00" * 64)
    (mod_dir / "mod.ini").write_text(
        "[CommandListRestore]\n"
        "vs-cb1 = ref ResourceSavedVSCB1->Region($off, $sz)\n"
        "run = CustomShaderOpaque\n"
        "ib = ResourceActiveMissing\n"
        "[CustomShaderOpaque]\n"
        "drawindexed = auto\n"
        "[ResourceSavedVSCB1]\n"
        "type = Buffer\n"
        "stride = 16\n"
        "filename = present.buf\n"
        "[ResourceActiveMissing]\n"
        "filename = missing_active.ib\n"
        "[ResourceDeadUnused]\n"
        "filename = missing_dead.dds\n",
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_rw1")
    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "mod.ini"})
    assert parsed["ok"] is True
    cst_h = parsed["data"]["cst_handle"]

    lint = ctx.invoke("ini_lint_static", {"cst_handle": cst_h, "game_id": "efmi"})
    diags = lint["data"]["diagnostics"]
    rules = {d["rule_id"] for d in diags}

    # Zero false positives on ->Region() and run = CustomShaderOpaque
    assert "INI_UNDEFINED_RESOURCE" not in rules
    assert "INI_UNDEFINED_COMMANDLIST" not in rules

    # Active missing file is ERROR; dead unused missing file is WARNING
    active_miss = [d for d in diags if d["rule_id"] == "INI_MISSING_REFERENCED_FILE"]
    unused_miss = [d for d in diags if d["rule_id"] == "INI_MISSING_FILE_UNUSED"]
    assert len(active_miss) == 1
    assert active_miss[0]["severity"] == "error"
    assert "missing_active.ib" in active_miss[0]["message"]
    assert len(unused_miss) == 1
    assert unused_miss[0]["severity"] == "warning"
    assert "missing_dead.dds" in unused_miss[0]["message"]


def test_ib_bounds_distinguishes_drawindexed_vs_drawindexedinstanced_and_catches_analyse_nrmm(
    tmp_path: Path,
) -> None:
    mod_dir = tmp_path / "IbCheckMod"
    mod_dir.mkdir()
    # 12 indices (48 bytes R32_UINT)
    (mod_dir / "valid.ib").write_bytes(struct.pack("<12I", *range(12)))
    (mod_dir / "small.ib").write_bytes(struct.pack("<6I", *range(6)))
    (mod_dir / "mod.ini").write_text(
        "[CommandListInstancedOk]\n"
        "ib = ResourceValidIB\n"
        "drawindexedinstanced = 12, 1, 0, 0, 0\n"
        "[TextureOverrideOverflow]\n"
        "hash = 12345678\n"
        "ib = ResourceSmallIB\n"
        "drawindexed = 9, 0, 0\n"
        "analyse_options = dump_rt dump_cb\n"
        ";-; broken nrmm conditional line\n"
        "[ResourceValidIB]\n"
        "type = Buffer\n"
        "format = R32_UINT\n"
        "filename = valid.ib\n"
        "[ResourceSmallIB]\n"
        "type = Buffer\n"
        "format = DXGI_FORMAT_R32_UINT\n"
        "filename = small.ib\n",
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_ib")
    h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    lint = ctx.invoke("ini_lint_static", {"cst_handle": h, "game_id": "efmi"})
    diags = lint["data"]["diagnostics"]
    oob = [d for d in diags if d["rule_id"] == "INI_IB_OUT_OF_BOUNDS"]
    # Only the genuine drawindexed=9 on 6-index small.ib must be flagged — NOT drawindexedinstanced=12,1,0,0,0!
    assert len(oob) == 1
    assert "small.ib" in oob[0]["message"]
    assert any(d["rule_id"] == "INI_ANALYSE_OPTIONS_RESIDUAL" for d in diags)
    assert any(d["rule_id"] == "INI_NRMM_ERROR_MARKER" for d in diags)


def test_nrmm_managed_group_discovery_and_same_group_mutual_exclusion(tmp_path: Path) -> None:
    mods_root = tmp_path / "Mods"
    # Same NRMM group_1: two skins sharing hash aaaa1111 -> mutually exclusive, NOT a conflict!
    g1_a = mods_root / "_MANAGED_" / "group_1" / "01_SkinA"
    g1_b = mods_root / "_MANAGED_" / "group_1" / "02_SkinB"
    # Different NRMM group_2: shares hash bbbb2222 with group_1 -> REAL cross-group conflict!
    g2_a = mods_root / "_MANAGED_" / "group_2" / "01_OtherChar"
    for d in (g1_a, g1_b, g2_a):
        d.mkdir(parents=True)

    (g1_a / "a.ini").write_text(
        "[Constants]\nglobal $managed_slot_id = 1\n"
        "[TextureOverrideChar1]\nhash = aaaa1111\nmatch_first_index = 0\n"
        "[TextureOverrideShared]\nhash = bbbb2222\nmatch_first_index = 0\n",
        encoding="utf-8",
    )
    (g1_b / "b.ini").write_text(
        "[Constants]\nglobal $managed_slot_id = 2\n"
        "[TextureOverrideChar1]\nhash = aaaa1111\nmatch_first_index = 0\n",
        encoding="utf-8",
    )
    (g2_a / "c.ini").write_text(
        "[Constants]\nglobal $managed_slot_id = 1\n"
        "[TextureOverrideOtherShared]\nhash = bbbb2222\nmatch_first_index = 0\n",
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_nrmm")
    audit = ctx.invoke("ini_audit_conflicts", {"mods_root": str(mods_root), "game_id": "efmi"})
    assert audit["ok"] is True
    collisions = audit["data"]["hash_collisions"]
    assert "aaaa1111" not in collisions
    assert "bbbb2222" in collisions

    batch = ctx.invoke("mod_batch_audit", {"mods_root": str(mods_root), "game_id": "efmi"})
    assert batch["ok"] is True
    # Must discover the 3 individual managed mods instead of collapsing _MANAGED_ into 1!
    assert batch["data"]["mod_count"] == 3
    names = {m["mod_name"] for m in batch["data"]["mods"]}
    assert names == {"01_SkinA", "02_SkinB", "01_OtherChar"}


def test_large_ini_budget_truncation_still_preserves_cst_handle_for_ai_agents(tmp_path: Path) -> None:
    mod_dir = tmp_path / "HugeIniMod"
    mod_dir.mkdir()
    sections = [
        f"[ResourceItem{i:03d}]\ntype = Buffer\nstride = 16\nfilename = f{i:03d}.buf\n"
        for i in range(220)
    ]
    (mod_dir / "huge.ini").write_text("\n".join(sections), encoding="utf-8")

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_huge_ini")
    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "huge.ini"})
    assert parsed["ok"] is True
    assert parsed["truncated"] is True
    assert parsed["data"]["resource_constraint"] == "response_budget_exceeded"
    # Critical: AI agent still gets cst_handle immediately without an extra evidence_query roundtrip!
    assert parsed["data"]["cst_handle"].startswith("cst_")
    assert parsed["data"]["section_count"] == 220


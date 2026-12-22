"""Verify all 37 atomic/orchestrator tools, Tool Family Scoping, and read/write destructive boundaries."""

from pathlib import Path

from modfix_mcp.contracts import ToolFamily
from modfix_mcp.server import ModfixContext


def test_registered_tool_count_and_single_write_gate(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    all_tools = ctx.registry.list_all_tools()
    assert len(all_tools) == 37

    destructive_names = sorted(t.name for t in all_tools if t.destructive)
    assert destructive_names == ["tx_apply_patch", "tx_rollback"]


def test_tool_family_scoping_keeps_dump_off_by_default_and_protects_env(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    default_active = {t.name for t in ctx.registry.list_active_tools()}
    assert "dump_parse_frame_analysis" not in default_active
    assert "ini_parse_cst" in default_active

    # Enable P1 dump family on demand
    res = ctx.invoke("mcp_scope_tools", {"enable_families": [ToolFamily.DUMP.value]})
    assert res["ok"] is True
    assert "dump_parse_frame_analysis" in res["data"]["exposed_tools"]

    # Attempting to disable ENV meta-router must keep ENV active
    res2 = ctx.invoke("mcp_scope_tools", {"disable_families": [ToolFamily.ENV.value, ToolFamily.DUMP.value]})
    assert res2["ok"] is True
    assert ToolFamily.ENV.value in res2["data"]["active_families"]
    assert ToolFamily.DUMP.value not in res2["data"]["active_families"]

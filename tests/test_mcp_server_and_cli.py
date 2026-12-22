"""End-to-end integration tests for MCP Server handlers, runtime scoping enforcement, 16KB budget projection, and CLI doctor."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest
from modfix_mcp.cli import main as cli_main
from modfix_mcp.server import ModfixContext, create_mcp_server


def test_mcp_server_list_and_call_tools_enforce_scoping_and_unknown_tool_envelope(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_mcp")
    server = create_mcp_server(ctx)

    async def _run() -> None:
        list_handler = server.request_handlers[ListToolsRequest]
        call_handler = server.request_handlers[CallToolRequest]

        # 1. Default active tools exclude P1 dump family
        res_list = await list_handler(ListToolsRequest())
        tool_names = {t.name for t in res_list.root.tools}
        assert len(tool_names) == 30
        assert "dump_parse_frame_analysis" not in tool_names

        # 2. Calling a disabled family tool returns structured error envelope
        disabled_call = await call_handler(
            CallToolRequest(
                params=CallToolRequestParams(
                    name="dump_parse_frame_analysis",
                    arguments={"dump_dir": str(tmp_path)},
                )
            )
        )
        payload = json.loads(disabled_call.root.content[0].text)
        assert payload["ok"] is False
        assert "disabled" in payload["error"].lower()

        # 3. Calling an unknown tool returns structured error envelope (never crashes server)
        unknown_call = await call_handler(
            CallToolRequest(
                params=CallToolRequestParams(name="nonexistent_tool", arguments={})
            )
        )
        u_payload = json.loads(unknown_call.root.content[0].text)
        assert u_payload["ok"] is False
        assert "unknown tool" in u_payload["error"].lower()

        # 4. Enabling dump via mcp_scope_tools exposes all 34 tools immediately
        scope_call = await call_handler(
            CallToolRequest(
                params=CallToolRequestParams(
                    name="mcp_scope_tools",
                    arguments={"enable_families": ["dump"]},
                )
            )
        )
        s_payload = json.loads(scope_call.root.content[0].text)
        assert s_payload["ok"] is True
        assert s_payload["data"]["exposed_count"] == 34

        res_list2 = await list_handler(ListToolsRequest())
        assert len(res_list2.root.tools) == 34

    asyncio.run(_run())


def test_oversized_frame_analysis_triggers_16kb_budget_and_evidence_query_pagination(tmp_path: Path) -> None:
    dump_dir = tmp_path / "HugeFA"
    dump_dir.mkdir()
    lines = [
        json.dumps(
            {
                "draw_id": f"{i:06d}",
                "ib": f"{i:08x}",
                "vb0": f"{(i + 1000):08x}",
                "note": "x" * 120,
            }
        )
        for i in range(250)
    ]
    (dump_dir / "log.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_huge")
    ctx.invoke("mcp_scope_tools", {"enable_families": ["dump"]})

    res = ctx.invoke("dump_parse_frame_analysis", {"dump_dir": str(dump_dir)})
    assert res["ok"] is True
    assert res["truncated"] is True
    assert res["data"]["resource_constraint"] == "response_budget_exceeded"
    ev_id = res["evidence"]["evidence_id"]

    page = ctx.invoke(
        "evidence_query",
        {
            "evidence_id": ev_id,
            "list_key": "draw_calls",
            "fields": ["draw_id", "ib"],
            "offset": 5,
            "limit": 3,
        },
    )
    assert page["ok"] is True
    assert page["data"]["total_rows"] == 250
    assert len(page["data"]["items"]) == 3
    assert page["data"]["items"][0] == {"draw_id": "000005", "ib": "00000005"}


def test_cli_doctor_reports_rules_and_does_not_create_stray_state_dir(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    code = cli_main(["doctor"])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["registered_tools_total"] == 34
    assert out["default_active_tools"] == 30
    assert sorted(out["game_rule_packs"]) == ["efmi", "gimi", "srmi", "wwmi", "zzmi"]
    # Running read-only doctor must NOT leave behind an empty .modfix folder in CWD
    assert not (tmp_path / ".modfix").exists()

"""End-to-end integration tests for MCP Server handlers, runtime scoping enforcement, 16KB budget projection, and CLI doctor."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Self

from modfix_mcp.cli import main as cli_main
from modfix_mcp.server import MCP_SDK_HAS_DECORATORS, ModfixContext, create_mcp_server


class _ToolClient:
    """Drive list_tools / call_tool against an in-process server on either mcp SDK major.

    mcp 1.x: call the registered request handlers directly.
    mcp 2.x: use the SDK's in-process ``mcp.Client`` (the 1.x handler map no longer exists).
    """

    def __init__(self, server) -> None:
        self._server = server
        self._client = None

    async def __aenter__(self) -> Self:
        if not MCP_SDK_HAS_DECORATORS:
            from mcp import Client

            self._client = Client(self._server)
            await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc) -> None:
        if self._client is not None:
            await self._client.__aexit__(*exc)

    async def list_tool_names(self) -> set[str]:
        if self._client is not None:
            result = await self._client.list_tools()
            return {t.name for t in result.tools}
        from mcp.types import ListToolsRequest

        handler = self._server.request_handlers[ListToolsRequest]
        res = await handler(ListToolsRequest(method="tools/list"))
        return {t.name for t in res.root.tools}

    async def call(self, name: str, arguments: dict) -> dict:
        if self._client is not None:
            result = await self._client.call_tool(name, arguments)
            return json.loads(result.content[0].text)
        from mcp.types import CallToolRequest, CallToolRequestParams

        handler = self._server.request_handlers[CallToolRequest]
        res = await handler(
            CallToolRequest(
                method="tools/call",
                params=CallToolRequestParams(name=name, arguments=arguments),
            )
        )
        return json.loads(res.root.content[0].text)


def test_mcp_server_list_and_call_tools_enforce_scoping_and_unknown_tool_envelope(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_mcp")
    server = create_mcp_server(ctx)

    async def _run() -> None:
        async with _ToolClient(server) as client:
            # 1. Default active tools exclude P1 dump family
            tool_names = await client.list_tool_names()
            assert len(tool_names) == 33
            assert "dump_parse_frame_analysis" not in tool_names

            # 2. Calling a disabled family tool returns structured error envelope
            payload = await client.call("dump_parse_frame_analysis", {"dump_dir": str(tmp_path)})
            assert payload["ok"] is False
            assert "disabled" in payload["error"].lower()

            # 3. Calling an unknown tool returns structured error envelope (never crashes server)
            u_payload = await client.call("nonexistent_tool", {})
            assert u_payload["ok"] is False
            assert "unknown tool" in u_payload["error"].lower()

            # 4. Enabling dump via mcp_scope_tools exposes all 37 tools immediately
            s_payload = await client.call("mcp_scope_tools", {"enable_families": ["dump"]})
            assert s_payload["ok"] is True
            assert s_payload["data"]["exposed_count"] == 37

            assert len(await client.list_tool_names()) == 37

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
    assert out["registered_tools_total"] == 37
    assert out["default_active_tools"] == 33
    assert sorted(out["game_rule_packs"]) == ["efmi", "gimi", "srmi", "wwmi", "zzmi"]
    # Running read-only doctor must NOT leave behind an empty .modfix folder in CWD
    assert not (tmp_path / ".modfix").exists()

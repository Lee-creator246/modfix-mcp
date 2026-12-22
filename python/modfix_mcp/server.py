"""MCP stdio server wiring Tool Family Scoping, Evidence Store, and Transaction State."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from .contracts import DEFAULT_BUDGET_BYTES, ToolEnvelope, ToolFamily
from .evidence import EvidenceStore
from .registry import ScopedToolRegistry
from .tools import (
    f0_env,
    f1_scan,
    f2_ini,
    f3_static,
    f4_dump,
    f5_patch,
    f6_tx,
    f7_verify,
)


class ModfixContext:
    """Shared per-session state for CST handles, dry-run PatchPlans, Evidence, and Tx ledger."""

    def __init__(self, state_root: Path | None = None, session_id: str | None = None) -> None:
        self.state_root = (state_root or (Path.cwd() / ".modfix")).resolve()
        self.evidence = EvidenceStore(self.state_root, session_id=session_id)
        self.registry = ScopedToolRegistry()
        self.cst_cache: dict[str, dict[str, Any]] = {}
        self.plan_cache: dict[str, dict[str, Any]] = {}
        self.rules_root = Path(__file__).resolve().parents[2] / "rules"
        self._register_all_tools()

    def _register_all_tools(self) -> None:
        f0_env.register(self)
        f1_scan.register(self)
        f2_ini.register(self)
        f3_static.register(self)
        f4_dump.register(self)
        f5_patch.register(self)
        f6_tx.register(self)
        f7_verify.register(self)

    def invoke(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            spec = self.registry.get(name)
        except KeyError as exc:
            env = ToolEnvelope(
                ok=False,
                tool=name,
                family=ToolFamily.ENV,
                destructive=False,
                error=f"KeyError: {exc}",
            )
            return env.model_dump(mode="json")

        if spec.family not in self.registry.active_families:
            env = ToolEnvelope(
                ok=False,
                tool=spec.name,
                family=spec.family,
                destructive=spec.destructive,
                error=(
                    f"Tool family '{spec.family.value}' is currently disabled. "
                    f"Call mcp_scope_tools(enable_families=['{spec.family.value}']) first."
                ),
            )
            return env.model_dump(mode="json")

        args = arguments or {}
        try:
            raw_data = spec.handler(**args)
            ref, projected, truncated = self.evidence.project_or_budget(
                tool_name=spec.name,
                payload=raw_data,
                budget_bytes=DEFAULT_BUDGET_BYTES,
            )
            env = ToolEnvelope(
                ok=True,
                tool=spec.name,
                family=spec.family,
                destructive=spec.destructive,
                evidence=ref,
                data=projected,
                truncated=truncated,
            )
        except Exception as exc:  # noqa: BLE001
            env = ToolEnvelope(
                ok=False,
                tool=spec.name,
                family=spec.family,
                destructive=spec.destructive,
                error=f"{type(exc).__name__}: {exc}",
            )
        return env.model_dump(mode="json")


def _list_tools(context: ModfixContext) -> list[Tool]:
    return [
        Tool(
            name=spec.name,
            description=f"[{spec.stage}/{spec.family.value}] {spec.description}",
            inputSchema=spec.input_schema,
        )
        for spec in context.registry.list_active_tools()
    ]


def _call_tool(
    context: ModfixContext, name: str, arguments: dict[str, Any] | None
) -> list[TextContent]:
    result = context.invoke(name, arguments)
    return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, indent=2))]


# The mcp SDK 2.x lowlevel Server dropped the ``@server.list_tools()`` /
# ``@server.call_tool()`` decorators in favour of ``on_*`` constructor callbacks
# that take ``(ctx, params)`` and return full result models. Detect which API the
# installed SDK exposes so one code path serves both mcp 1.x and 2.x.
MCP_SDK_HAS_DECORATORS = hasattr(Server, "list_tools") and hasattr(Server, "call_tool")


def create_mcp_server(ctx: ModfixContext | None = None) -> Server:
    context = ctx or ModfixContext()

    if MCP_SDK_HAS_DECORATORS:  # mcp 1.x
        server = Server("modfix-mcp")

        @server.list_tools()
        async def handle_list_tools() -> list[Tool]:
            return _list_tools(context)

        @server.call_tool()
        async def handle_call_tool(
            name: str, arguments: dict[str, Any] | None
        ) -> list[TextContent]:
            return _call_tool(context, name, arguments)

        return server

    # mcp 2.x
    from mcp.types import CallToolResult, ListToolsResult

    async def on_list_tools(_ctx: Any, _params: Any) -> ListToolsResult:
        return ListToolsResult(tools=_list_tools(context))

    async def on_call_tool(_ctx: Any, params: Any) -> CallToolResult:
        return CallToolResult(content=_call_tool(context, params.name, params.arguments))

    return Server("modfix-mcp", on_list_tools=on_list_tools, on_call_tool=on_call_tool)


async def run_stdio(state_root: Path | None = None) -> None:
    ctx = ModfixContext(state_root=state_root)
    server = create_mcp_server(ctx)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def serve_blocking(state_root: Path | None = None) -> None:
    asyncio.run(run_stdio(state_root=state_root))

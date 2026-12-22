"""Tool Family Scoping Registry (mitigates REA Issue #3246 context bloat)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .contracts import ToolFamily

DEFAULT_P0_FAMILIES: set[ToolFamily] = {
    ToolFamily.ENV,
    ToolFamily.SCAN,
    ToolFamily.INI,
    ToolFamily.STATIC_ASSETS,
    ToolFamily.PATCH_PLAN,
    ToolFamily.TX,
    ToolFamily.VERIFY_EXT,
}


@dataclass
class ToolSpec:
    name: str
    family: ToolFamily
    description: str
    input_schema: dict[str, Any]
    destructive: bool
    handler: Callable[..., dict[str, Any]]
    stage: str = "P0"  # P0 | P1 | P2


@dataclass
class ScopedToolRegistry:
    active_families: set[ToolFamily] = field(default_factory=lambda: set(DEFAULT_P0_FAMILIES))
    _tools: dict[str, ToolSpec] = field(default_factory=dict)

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def list_active_tools(self) -> list[ToolSpec]:
        return [
            spec
            for spec in self._tools.values()
            if spec.family in self.active_families
        ]

    def list_all_tools(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def get(self, name: str) -> ToolSpec:
        if name not in self._tools:
            raise KeyError(f"Unknown tool: {name}")
        return self._tools[name]

    def scope(
        self,
        enable_families: list[str] | None = None,
        disable_families: list[str] | None = None,
    ) -> dict[str, Any]:
        for fam in enable_families or []:
            self.active_families.add(ToolFamily(fam))
        for fam in disable_families or []:
            tf = ToolFamily(fam)
            if tf == ToolFamily.ENV:
                continue  # Keep meta-router & env gate always reachable
            self.active_families.discard(tf)
        exposed = [t.name for t in self.list_active_tools()]
        return {
            "active_families": sorted(f.value for f in self.active_families),
            "exposed_tools": exposed,
            "exposed_count": len(exposed),
            "total_registered": len(self._tools),
        }

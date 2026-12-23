"""Family 3: Hash catalog lookup, binary buffer, DDS, and shader static inspection (P0–P1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..binary_inspect import (
    enrich_efmi_shapekeys,
    inspect_blend_buffer,
    inspect_index_buffer,
    inspect_position_buffer,
    inspect_vertex_color_buffer,
)
from ..catalog_store import (
    compose_part_maps,
    harvest_verified_baseline,
    load_game_catalog_bundle,
)
from ..contracts import ToolFamily
from ..dds_inspect import inspect_dds_header_fast
from ..native_bridge import inspect_dds_bytes, inspect_efmi_shapekeys, inspect_stride
from ..registry import ToolSpec
from ..shader_inspect import inspect_shader_bytes

if TYPE_CHECKING:
    from ..server import ModfixContext


def _load_game_rules(rules_root: Path, game_id: str | None) -> dict[str, Any]:
    if not game_id:
        return {}
    p = rules_root / "games" / f"{game_id.lower()}.json"
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def _load_ignored_markers(rules_root: Path) -> list[str]:
    p = rules_root / "managers" / "known_markers.json"
    if not p.exists():
        return [".JASM_", "nhd.json", "_emm_notes.json", "EFMI-MCP", "manager_group.ini"]
    data = json.loads(p.read_text(encoding="utf-8"))
    return list(data.get("ignored_markers", []))


def _resolve_hash_chain(
    old_hash: str,
    migration_map: dict[str, str],
    verified_hashes: dict[str, dict[str, Any]] | None = None,
    migration_meta: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    start = old_hash.lower()
    if start not in migration_map:
        if verified_hashes and start in verified_hashes:
            return {
                "old_hash": old_hash,
                "status": "verified_current",
                "new_hash": start,
                "hops": [start],
                "verified_meta": verified_hashes[start],
            }
        return {
            "old_hash": old_hash,
            "status": "unknown",
            "new_hash": None,
            "hops": [],
        }
    seen: list[str] = [start]
    cur = start
    while cur in migration_map:
        nxt = str(migration_map[cur]).lower()
        if nxt in seen:
            return {
                "old_hash": old_hash,
                "status": "cycle_error",
                "new_hash": None,
                "hops": [*seen, nxt],
            }
        seen.append(nxt)
        cur = nxt
    result: dict[str, Any] = {
        "old_hash": old_hash,
        "status": "outdated",
        "new_hash": cur,
        "hops": seen,
    }
    if migration_meta:
        hop_meta = [
            {"old_hash": a, **migration_meta[a]}
            for a in seen[:-1]
            if a in migration_meta
        ]
        if hop_meta:
            result["hop_meta"] = hop_meta
            steps = [migration_meta.get(a, {}).get("part_map") for a in seen[:-1]]
            if all(steps):
                composed = compose_part_maps(steps)
                if composed is not None:
                    result["part_map"] = composed
            result["auto_unreviewed"] = any(
                m.get("source") == "auto_candidate" and not m.get("reviewed") for m in hop_meta
            )
    return result


def register(ctx: ModfixContext) -> None:
    def hash_lookup_catalog(
        game_id: str,
        hashes: list[str],
        catalog_path: str | None = None,
    ) -> dict[str, Any]:
        bundle = load_game_catalog_bundle(
            ctx.rules_root,
            game_id,
            extra_catalog_path=catalog_path,
            state_root=ctx.state_root,
        )
        known_map = bundle["migrations"]
        verified_hashes = bundle["verified_hashes"]
        meta = bundle["migration_meta"]
        matches = [_resolve_hash_chain(h, known_map, verified_hashes, meta) for h in hashes]
        return {
            "game_id": game_id,
            "catalog_entries": len(known_map),
            "verified_entries": len(verified_hashes),
            "migration_meta_entries": len(meta),
            "catalog_sources": bundle["sources"],
            "matches": matches,
        }

    def catalog_harvest_verified(
        source_dir: str,
        game_id: str,
        include_disabled: bool = False,
        fast_header_only: bool = False,
        anonymize: bool = False,
    ) -> dict[str, Any]:
        markers = _load_ignored_markers(ctx.rules_root)
        catalog = harvest_verified_baseline(
            source_dir=source_dir,
            game_id=game_id,
            ignored_markers=markers,
            include_disabled=include_disabled,
            fast_header_only=fast_header_only,
            anonymize=anonymize,
        )
        cat_dir = ctx.state_root / "sessions" / ctx.evidence.session_id / "catalogs"
        cat_dir.mkdir(parents=True, exist_ok=True)
        staged_path = cat_dir / f"{game_id.lower()}_verified_baseline.json"
        staged_path.write_text(
            json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return {
            **catalog,
            "read_only_source": True,
            "staged_catalog_path": str(staged_path),
        }

    def buf_inspect_binary(
        file_path: str,
        stride: int,
        efmi_shapekey_dir: str | None = None,
        buffer_kind: str = "generic",
        game_id: str | None = None,
        vertex_count: int | None = None,
        color_offset: int = 0,
    ) -> dict[str, Any]:
        p = Path(file_path)
        raw = p.read_bytes()
        report = inspect_stride(raw, stride)
        result: dict[str, Any] = {
            "file_path": str(p.resolve()),
            "buffer_kind": buffer_kind,
            "alignment": report,
        }
        rules = _load_game_rules(ctx.rules_root, game_id)
        kind_low = buffer_kind.lower()

        if kind_low == "position":
            result["position_summary"] = inspect_position_buffer(raw, stride=stride)
        elif kind_low == "blend":
            max_bones = int(
                rules.get("architecture_constraints", {}).get("max_bone_palette_no_truncation", 256)
            )
            result["blend_summary"] = inspect_blend_buffer(raw, stride=stride, max_bones=max_bones)
        elif kind_low == "index":
            result["index_summary"] = inspect_index_buffer(
                raw, stride=stride, vertex_count=vertex_count
            )
        elif kind_low == "vertex_color":
            outline_range = rules.get("vertex_color_outline_range")
            result["vertex_color_summary"] = inspect_vertex_color_buffer(
                raw,
                stride=stride,
                color_offset=color_offset,
                game_id=game_id,
                outline_range=outline_range,
            )

        if efmi_shapekey_dir:
            sd = Path(efmi_shapekey_dir)
            cfg = sd / "ShapeKeyBatchConfigs.buf"
            ids = sd / "ShapeKeyVertexIds.buf"
            off = sd / "ShapeKeyVertexOffsets.buf"
            if cfg.exists() and ids.exists() and off.exists():
                cfg_b, ids_b, off_b = cfg.read_bytes(), ids.read_bytes(), off.read_bytes()
                base_sk = inspect_efmi_shapekeys(cfg_b, ids_b, off_b)
                result["efmi_shapekeys"] = enrich_efmi_shapekeys(cfg_b, ids_b, off_b, base_sk)
        return result

    def tex_inspect_dds(
        file_paths: list[str],
        game_id: str | None = None,
        fast_header_only: bool = False,
    ) -> dict[str, Any]:
        rules = _load_game_rules(ctx.rules_root, game_id)
        contract = rules.get("texture_color_space_contract")
        textures = []
        for fp in file_paths:
            p = Path(fp)
            if fast_header_only:
                info = inspect_dds_header_fast(p, color_space_contract=contract)
            else:
                info = inspect_dds_bytes(
                    p.read_bytes(),
                    filename=p.name,
                    color_space_contract=contract,
                )
            info["path"] = str(p.resolve())
            textures.append(info)
        return {"count": len(textures), "game_id": game_id, "textures": textures}

    def shader_inspect_bytecode(file_paths: list[str]) -> dict[str, Any]:
        reports = []
        for fp in file_paths:
            p = Path(fp)
            reports.append(inspect_shader_bytes(p.read_bytes(), str(p.resolve())))
        return {"count": len(reports), "shaders": reports}

    ctx.registry.register(
        ToolSpec(
            name="hash_lookup_catalog",
            family=ToolFamily.STATIC_ASSETS,
            description="Query declarative read-only game hash/verified baseline catalog (with chained resolution & cycle guard).",
            input_schema={
                "type": "object",
                "required": ["game_id", "hashes"],
                "properties": {
                    "game_id": {"type": "string"},
                    "hashes": {"type": "array", "items": {"type": "string"}},
                    "catalog_path": {"type": "string"},
                },
            },
            destructive=False,
            handler=hash_lookup_catalog,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="catalog_harvest_verified",
            family=ToolFamily.STATIC_ASSETS,
            description="Read-only harvest of verified working Mod(s) or game reference folder into a declarative JSON hash & asset baseline catalog.",
            input_schema={
                "type": "object",
                "required": ["source_dir", "game_id"],
                "properties": {
                    "source_dir": {"type": "string"},
                    "game_id": {"type": "string"},
                    "include_disabled": {"type": "boolean", "default": False},
                    "fast_header_only": {"type": "boolean", "default": False},
                    "anonymize": {"type": "boolean", "default": False},
                },
            },
            destructive=False,
            handler=catalog_harvest_verified,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="buf_inspect_binary",
            family=ToolFamily.STATIC_ASSETS,
            description="Inspect .buf/.ib stride alignment, Position AABB, Blend VG/weights, Index triangles, VertexColor outlines, and EFMI 560B ShapeKeys.",
            input_schema={
                "type": "object",
                "required": ["file_path", "stride"],
                "properties": {
                    "file_path": {"type": "string"},
                    "stride": {"type": "integer"},
                    "efmi_shapekey_dir": {"type": "string"},
                    "buffer_kind": {
                        "type": "string",
                        "enum": ["generic", "position", "blend", "index", "vertex_color"],
                        "default": "generic",
                    },
                    "game_id": {"type": "string"},
                    "vertex_count": {"type": "integer"},
                    "color_offset": {"type": "integer", "default": 0},
                },
            },
            destructive=False,
            handler=buf_inspect_binary,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="tex_inspect_dds",
            family=ToolFamily.STATIC_ASSETS,
            description="Validate DDS DX9/DX10 headers, CRC32C, mip0/1/2 hashes, BC1 alpha, truncation, >32MiB, and per-game sRGB color-space contracts.",
            input_schema={
                "type": "object",
                "required": ["file_paths"],
                "properties": {
                    "file_paths": {"type": "array", "items": {"type": "string"}},
                    "game_id": {"type": "string"},
                    "fast_header_only": {"type": "boolean", "default": False},
                },
            },
            destructive=False,
            handler=tex_inspect_dds,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="shader_inspect_bytecode",
            family=ToolFamily.STATIC_ASSETS,
            description="Parse binary DXBC containers (RDEF CBs/bindings, ISGN/OSGN) and HLSL/ASM BOM (error X3000) & slot declarations.",
            input_schema={
                "type": "object",
                "required": ["file_paths"],
                "properties": {"file_paths": {"type": "array", "items": {"type": "string"}}},
            },
            destructive=False,
            handler=shader_inspect_bytecode,
        )
    )

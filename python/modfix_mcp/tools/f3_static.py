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
from ..catalog_store import harvest_verified_baseline, load_game_catalogs
from ..contracts import ToolFamily
from ..dds_inspect import inspect_dds_header_fast
from ..hash_migration import (
    build_resource_snapshot,
    collect_referenced_hashes,
    promote_migration_candidates,
    propose_hash_migrations,
)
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
    return {
        "old_hash": old_hash,
        "status": "outdated",
        "new_hash": cur,
        "hops": seen,
    }


def register(ctx: ModfixContext) -> None:
    def hash_lookup_catalog(
        game_id: str,
        hashes: list[str],
        catalog_path: str | None = None,
    ) -> dict[str, Any]:
        known_map, verified_hashes, sources = load_game_catalogs(
            ctx.rules_root,
            game_id,
            extra_catalog_path=catalog_path,
            state_root=ctx.state_root,
        )
        matches = [_resolve_hash_chain(h, known_map, verified_hashes) for h in hashes]
        return {
            "game_id": game_id,
            "catalog_entries": len(known_map),
            "verified_entries": len(verified_hashes),
            "catalog_sources": sources,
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

    def _stage_catalog(file_name: str, payload: dict[str, Any]) -> Path:
        cat_dir = ctx.state_root / "sessions" / ctx.evidence.session_id / "catalogs"
        cat_dir.mkdir(parents=True, exist_ok=True)
        staged = cat_dir / file_name
        staged.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
        )
        return staged

    def _safe_label(label: str | None, default: str) -> str:
        raw = (label or default).strip() or default
        return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in raw)

    def catalog_snapshot_resources(
        dump_dir: str,
        game_id: str,
        game_version: str | None = None,
        anonymize: bool = False,
    ) -> dict[str, Any]:
        snap = build_resource_snapshot(
            dump_dir, game_id=game_id, game_version=game_version, anonymize=anonymize
        )
        staged = _stage_catalog(
            f"{game_id.lower()}_snapshot_{_safe_label(game_version, 'unversioned')}.json", snap
        )
        return {
            "game_id": snap["game_id"],
            "game_version": snap["game_version"],
            "resource_counts": snap["resource_counts"],
            "provenance": snap["provenance"],
            "read_only_source": True,
            "staged_snapshot_path": str(staged),
        }

    def catalog_propose_migrations(
        old_source: str,
        new_source: str,
        game_id: str,
        from_version: str | None = None,
        to_version: str | None = None,
        focus_hashes: list[str] | None = None,
        focus_mod_dir: str | None = None,
        focus_only: bool = False,
        count_tolerance_pct: float = 15.0,
        min_score: float = 0.35,
    ) -> dict[str, Any]:
        focus = list(focus_hashes or [])
        if focus_mod_dir:
            focus.extend(collect_referenced_hashes(focus_mod_dir).keys())
        doc = propose_hash_migrations(
            old_source,
            new_source,
            game_id=game_id,
            from_version=from_version,
            to_version=to_version,
            focus_hashes=focus or None,
            focus_only=focus_only,
            count_tolerance_pct=count_tolerance_pct,
            min_score=min_score,
        )
        name = (
            f"{game_id.lower()}_migration_candidates_"
            f"{_safe_label(doc.get('from_version'), 'old')}_to_"
            f"{_safe_label(doc.get('to_version'), 'new')}.json"
        )
        staged = _stage_catalog(name, doc)
        return {**doc, "read_only_source": True, "staged_candidates_path": str(staged)}

    def catalog_promote_migrations(
        candidates_path: str,
        min_confidence: float = 0.85,
        accept_hashes: list[str] | None = None,
        reject_hashes: list[str] | None = None,
        include_ambiguous: bool = False,
    ) -> dict[str, Any]:
        cp = Path(candidates_path)
        if not cp.is_file():
            raise FileNotFoundError(f"candidates_path not found: {candidates_path}")
        doc = json.loads(cp.read_text(encoding="utf-8-sig"))
        catalog = promote_migration_candidates(
            doc,
            min_confidence=min_confidence,
            accept=accept_hashes,
            reject=reject_hashes,
            include_ambiguous=include_ambiguous,
        )
        gid = str(catalog.get("game_id") or "unknown").lower()
        name = (
            f"{gid}_migrations_{_safe_label(doc.get('from_version'), 'old')}_to_"
            f"{_safe_label(doc.get('to_version'), 'new')}.json"
        )
        staged = _stage_catalog(name, catalog)
        return {
            **catalog,
            "promoted_count": len(catalog["migrations"]),
            "staged_catalog_path": str(staged),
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
            name="catalog_snapshot_resources",
            family=ToolFamily.STATIC_ASSETS,
            description="Read-only fingerprint of IB/VB/texture/SRV resources in a FrameAnalysis dump into a reusable JSON snapshot (take one before each game update).",
            input_schema={
                "type": "object",
                "required": ["dump_dir", "game_id"],
                "properties": {
                    "dump_dir": {"type": "string"},
                    "game_id": {"type": "string"},
                    "game_version": {"type": "string"},
                    "anonymize": {"type": "boolean", "default": False},
                },
            },
            destructive=False,
            handler=catalog_snapshot_resources,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="catalog_propose_migrations",
            family=ToolFamily.STATIC_ASSETS,
            description="Propose old->new hash migration candidates (confidence, tier, ambiguity, evidence, IB part map) between two snapshots or dump dirs; output is unreviewed and never auto-loaded.",
            input_schema={
                "type": "object",
                "required": ["old_source", "new_source", "game_id"],
                "properties": {
                    "old_source": {"type": "string"},
                    "new_source": {"type": "string"},
                    "game_id": {"type": "string"},
                    "from_version": {"type": "string"},
                    "to_version": {"type": "string"},
                    "focus_hashes": {"type": "array", "items": {"type": "string"}},
                    "focus_mod_dir": {"type": "string"},
                    "focus_only": {"type": "boolean", "default": False},
                    "count_tolerance_pct": {"type": "number", "default": 15.0},
                    "min_score": {"type": "number", "default": 0.35},
                },
            },
            destructive=False,
            handler=catalog_propose_migrations,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="catalog_promote_migrations",
            family=ToolFamily.STATIC_ASSETS,
            description="Promote reviewed hash migration candidates (confidence threshold + explicit accept/reject lists) into a staged catalog with migrations and migration_meta.",
            input_schema={
                "type": "object",
                "required": ["candidates_path"],
                "properties": {
                    "candidates_path": {"type": "string"},
                    "min_confidence": {"type": "number", "default": 0.85},
                    "accept_hashes": {"type": "array", "items": {"type": "string"}},
                    "reject_hashes": {"type": "array", "items": {"type": "string"}},
                    "include_ambiguous": {"type": "boolean", "default": False},
                },
            },
            destructive=False,
            handler=catalog_promote_migrations,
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

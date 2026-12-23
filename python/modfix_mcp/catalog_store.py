"""Declarative game/mod hash & asset baseline catalog loader and verified-Mod harvester (MIT)."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .dds_inspect import inspect_dds_header_fast
from .native_bridge import inspect_dds_bytes, parse_ini_cst
from .text_codec import decode_text_lenient

_HEX_HASH_RE = re.compile(r"^[0-9a-fA-F]{6,16}$")
_DRM_EXTS = {".enc", ".locked", ".hwid"}
_DRM_DLLS = {"d3d11.dll", "dxgi.dll", "nvapi64.dll"}


def _is_hex_hash(val: Any) -> bool:
    return isinstance(val, str) and bool(_HEX_HASH_RE.match(val.strip()))


_PART_MAP_KEYS = ("old_first_index", "new_first_index", "old_index_count", "new_index_count")
_META_SCALAR_KEYS = (
    "resource_kind",
    "confidence",
    "tier",
    "source",
    "reviewed",
    "from_version",
    "to_version",
)


def clean_part_map(part_map: Any) -> list[dict[str, int]] | None:
    """Validate an IB ``part_map`` (old/new first index + index count per sub-mesh draw).

    Returns a normalized copy, or ``None`` when the value is missing or malformed in any row,
    so a half-valid map can never be used to rewrite ``match_first_index``.
    """
    if not isinstance(part_map, list) or not part_map:
        return None
    rows: list[dict[str, int]] = []
    for entry in part_map:
        if not isinstance(entry, dict):
            return None
        row: dict[str, int] = {}
        for key in _PART_MAP_KEYS:
            val = entry.get(key)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                return None
            row[key] = val
        rows.append(row)
    return rows


def compose_part_maps(maps: list[list[dict[str, int]]]) -> list[dict[str, int]] | None:
    """Chain per-hop part maps (v1->v2, v2->v3, ...) into one v1->vN map.

    Every row must find its successor (same first index and index count); otherwise the
    chain is not trustworthy and ``None`` is returned.
    """
    if not maps:
        return None
    composed = [dict(r) for r in maps[0]]
    for nxt in maps[1:]:
        by_old = {(r["old_first_index"], r["old_index_count"]): r for r in nxt}
        out: list[dict[str, int]] = []
        for row in composed:
            succ = by_old.get((row["new_first_index"], row["new_index_count"]))
            if succ is None:
                return None
            out.append(
                {
                    "old_first_index": row["old_first_index"],
                    "new_first_index": succ["new_first_index"],
                    "old_index_count": row["old_index_count"],
                    "new_index_count": succ["new_index_count"],
                }
            )
        composed = out
    return composed

def _merge_migration_meta(
    payload: dict[str, Any],
    migration_meta: dict[str, dict[str, Any]],
    source: str | None,
) -> None:
    """Ingest ``migration_meta`` entries that agree with the same payload's ``migrations``."""
    meta = payload.get("migration_meta")
    own = payload.get("migrations")
    if not isinstance(meta, dict) or not isinstance(own, dict):
        return
    own_map = {
        str(k).strip().lower(): str(v).strip().lower()
        for k, v in own.items()
        if _is_hex_hash(k) and _is_hex_hash(v)
    }
    for old_h, entry in meta.items():
        if not _is_hex_hash(old_h) or not isinstance(entry, dict):
            continue
        ok = old_h.strip().lower()
        new_h = str(entry.get("new_hash", "")).strip().lower()
        if not new_h or own_map.get(ok) != new_h:
            continue  # meta that does not describe this catalog's own migration is ignored
        clean: dict[str, Any] = {"new_hash": new_h}
        for key in _META_SCALAR_KEYS:
            if key in entry and isinstance(entry[key], str | int | float | bool | type(None)):
                clean[key] = entry[key]
        pm = clean_part_map(entry.get("part_map"))
        if pm is not None:
            clean["part_map"] = pm
        if source:
            clean["catalog_source"] = source
        migration_meta[ok] = clean


def _merge_catalog_payload(
    payload: dict[str, Any],
    migrations: dict[str, str],
    verified_hashes: dict[str, dict[str, Any]],
    migration_meta: dict[str, dict[str, Any]] | None = None,
    source: str | None = None,
) -> None:
    """Ingest declarative JSON catalog in standard, flat {old:new}, or hash_chains format."""
    if not isinstance(payload, dict):
        return
    # Snapshots and unreviewed migration candidates are inputs to `hash_migration`, never truth:
    # only catalogs produced by `promote_migration_candidates` feed the resolver.
    if payload.get("kind") in ("resource_snapshot", "hash_migration_candidates"):
        return

    # 1. Explicit migrations / sample_hash_migrations dict
    for key in ("migrations", "sample_hash_migrations"):
        sub = payload.get(key)
        if isinstance(sub, dict):
            for k, v in sub.items():
                if _is_hex_hash(k) and _is_hex_hash(v):
                    migrations[k.strip().lower()] = v.strip().lower()
    if migration_meta is not None:
        _merge_migration_meta(payload, migration_meta, source)

    # 2. Explicit verified_hashes dict or list
    vh = payload.get("verified_hashes")
    if isinstance(vh, dict):
        for k, meta in vh.items():
            if _is_hex_hash(k):
                hk = k.strip().lower()
                verified_hashes[hk] = meta if isinstance(meta, dict) else {"note": str(meta)}
    elif isinstance(vh, list):
        for k in vh:
            if _is_hex_hash(k):
                verified_hashes.setdefault(k.strip().lower(), {})

    # 3. Multi-version hash chains: [{"label": "...", "history": ["h1", "h2", "h3"]}]
    chains = payload.get("hash_chains")
    if isinstance(chains, list):
        for entry in chains:
            if not isinstance(entry, dict):
                continue
            hist = entry.get("history")
            if not isinstance(hist, list) or len(hist) < 2:
                continue
            clean = [h.strip().lower() for h in hist if _is_hex_hash(h)]
            for prev_h, next_h in itertools.pairwise(clean):
                migrations[prev_h] = next_h
            if clean:
                verified_hashes.setdefault(
                    clean[-1],
                    {"label": str(entry.get("label", "")), "source": "hash_chain_head"},
                )

    # 4. Flat {"old_hash": "new_hash"} community dictionary fallback
    known_meta_keys = {
        "schema_version",
        "game_id",
        "display_name",
        "description",
        "migrations",
        "sample_hash_migrations",
        "verified_hashes",
        "hash_chains",
        "verified_assets",
        "provenance",
        "migration_meta",
        "kind",
    }
    if not any(k in payload for k in ("migrations", "sample_hash_migrations", "verified_hashes", "hash_chains")):
        for k, v in payload.items():
            if k not in known_meta_keys and _is_hex_hash(k) and _is_hex_hash(v):
                migrations[k.strip().lower()] = v.strip().lower()


def _resolve_config_path(raw_path: str, base_dir: Path) -> Path:
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return p


def discover_external_catalog_sources(
    rules_root: Path,
    game_id: str | None = None,
    *,
    state_root: Path | None = None,
) -> dict[str, Any]:
    """Discover external repair database dirs & files from catalogs_config.json and MODFIX_CATALOGS_DIR."""
    repo_root = rules_root.parent
    candidates: list[Path] = [repo_root / "catalogs_config.json"]
    if state_root is not None:
        cfg_state = state_root / "catalogs_config.json"
        if cfg_state.resolve() != candidates[0].resolve():
            candidates.append(cfg_state)

    config_files_found: list[str] = []
    catalog_dirs: list[Path] = []
    game_files: dict[str, list[Path]] = {}
    gid = game_id.lower() if game_id else None

    for cfg in candidates:
        if not cfg.is_file():
            continue
        try:
            data = json.loads(cfg.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        config_files_found.append(str(cfg.resolve()))
        base_dir = cfg.parent

        raw_dirs = data.get("catalogs_dirs")
        if isinstance(raw_dirs, list):
            for item in raw_dirs:
                if isinstance(item, str) and item.strip():
                    catalog_dirs.append(_resolve_config_path(item.strip(), base_dir))

        raw_single_dir = data.get("catalogs_dir")
        if isinstance(raw_single_dir, str) and raw_single_dir.strip():
            catalog_dirs.append(_resolve_config_path(raw_single_dir.strip(), base_dir))

        raw_games = data.get("games")
        if isinstance(raw_games, dict):
            for g_key, g_val in raw_games.items():
                gk = str(g_key).lower().strip()
                items = [g_val] if isinstance(g_val, str) else (g_val if isinstance(g_val, list) else [])
                for item in items:
                    if isinstance(item, str) and item.strip():
                        game_files.setdefault(gk, []).append(_resolve_config_path(item.strip(), base_dir))

    env_dirs_raw = os.environ.get("MODFIX_CATALOGS_DIR", "").strip()
    env_dirs: list[Path] = []
    if env_dirs_raw:
        for chunk in env_dirs_raw.split(os.pathsep):
            if chunk.strip():
                env_dirs.append(Path(chunk.strip()).expanduser())
        catalog_dirs.extend(env_dirs)

    # Deduplicate dirs preserving order
    dedup_dirs: list[Path] = []
    seen_dirs: set[str] = set()
    for d in catalog_dirs:
        key = str(d.resolve()).lower() if d.exists() else str(d).lower()
        if key not in seen_dirs:
            seen_dirs.add(key)
            dedup_dirs.append(d)

    selected_files: dict[str, list[Path]] = {}
    for gk, paths in game_files.items():
        if gid is not None and gk != gid:
            continue
        dedup_files: list[Path] = []
        seen_files: set[str] = set()
        for p in paths:
            key = str(p.resolve()).lower() if p.exists() else str(p).lower()
            if key not in seen_files:
                seen_files.add(key)
                dedup_files.append(p)
        selected_files[gk] = dedup_files

    return {
        "config_files_found": config_files_found,
        "catalog_dirs": dedup_dirs,
        "game_files": selected_files,
        "env_var_set": bool(env_dirs_raw),
    }


def load_game_catalogs(
    rules_root: Path,
    game_id: str,
    extra_catalog_path: str | None = None,
    *,
    state_root: Path | None = None,
) -> tuple[dict[str, str], dict[str, dict[str, Any]], list[str]]:
    """Load merged (migrations, verified_hashes, sources_loaded) from game rules, rules/catalogs/, external config/env, and optional file."""
    bundle = load_game_catalog_bundle(
        rules_root, game_id, extra_catalog_path, state_root=state_root
    )
    return bundle["migrations"], bundle["verified_hashes"], bundle["sources"]


def load_game_catalog_bundle(
    rules_root: Path,
    game_id: str,
    extra_catalog_path: str | None = None,
    *,
    state_root: Path | None = None,
) -> dict[str, Any]:
    """Like :func:`load_game_catalogs`, plus ``migration_meta`` (confidence, tier, IB ``part_map``).

    Meta is kept only while it still describes the merged migration: when a later catalog
    remaps the same old hash to a different new hash, the earlier entry's meta is dropped.
    """
    gid = game_id.lower()
    migrations: dict[str, str] = {}
    verified_hashes: dict[str, dict[str, Any]] = {}
    migration_meta: dict[str, dict[str, Any]] = {}
    sources: list[str] = []
    seen_sources: set[str] = set()

    def _ingest_file(path: Path) -> None:
        resolved = path.resolve()
        key = str(resolved).lower()
        if key in seen_sources:
            return
        _merge_catalog_payload(
            json.loads(resolved.read_text(encoding="utf-8-sig")),
            migrations,
            verified_hashes,
            migration_meta,
            str(resolved),
        )
        seen_sources.add(key)
        sources.append(str(resolved))

    game_rule = rules_root / "games" / f"{gid}.json"
    if game_rule.exists():
        _ingest_file(game_rule)

    catalogs_dir = rules_root / "catalogs"
    if catalogs_dir.exists():
        for cand in sorted(catalogs_dir.glob(f"{gid}*.json")):
            _ingest_file(cand)

    ext = discover_external_catalog_sources(rules_root, game_id=gid, state_root=state_root)
    for ext_dir in ext["catalog_dirs"]:
        if ext_dir.is_dir():
            for cand in sorted(ext_dir.glob(f"{gid}*.json")):
                if cand.is_file():
                    _ingest_file(cand)
    for ext_file in ext["game_files"].get(gid, []):
        if ext_file.is_file():
            _ingest_file(ext_file)

    if extra_catalog_path:
        cp = Path(extra_catalog_path)
        if not cp.exists():
            raise FileNotFoundError(f"Catalog file not found: {extra_catalog_path}")
        _ingest_file(cp)

    migration_meta = {
        old_h: meta
        for old_h, meta in migration_meta.items()
        if migrations.get(old_h) == meta["new_hash"]
    }
    return {
        "migrations": migrations,
        "verified_hashes": verified_hashes,
        "migration_meta": migration_meta,
        "sources": sources,
    }


def _is_drm_dir(mod_dir: Path) -> bool:
    for p in mod_dir.rglob("*"):
        if not p.is_file():
            continue
        if p.suffix.lower() in _DRM_EXTS or p.name.lower() in _DRM_DLLS:
            return True
    return False


def harvest_verified_baseline(
    source_dir: str,
    game_id: str,
    ignored_markers: list[str],
    *,
    include_disabled: bool = False,
    fast_header_only: bool = False,
    anonymize: bool = False,
) -> dict[str, Any]:
    """Read-only harvest of verified working Mod(s) or unpacked reference folder into a declarative baseline catalog."""
    root = Path(source_dir).resolve()
    if not root.exists():
        raise FileNotFoundError(f"source_dir does not exist: {source_dir}")

    # Determine mod units: direct INIs -> root; otherwise expand NRMM `_MANAGED_/<group>/<mod>` or immediate subdirs
    direct_inis = [
        p
        for p in root.iterdir()
        if p.is_file()
        and p.suffix.lower() == ".ini"
        and not any(m.lower() in p.name.lower() for m in ignored_markers)
    ]
    if direct_inis:
        mod_units = [root]
    else:
        mod_units = []
        for child in sorted(root.iterdir()):
            if (
                not child.is_dir()
                or child.name.startswith(".")
                or (not include_disabled and child.name.upper().startswith("DISABLED"))
            ):
                continue
            if child.name.upper() == "_MANAGED_":
                for group_dir in sorted(child.iterdir()):
                    if (
                        not group_dir.is_dir()
                        or group_dir.name.startswith(".")
                        or (not include_disabled and group_dir.name.upper().startswith("DISABLED"))
                    ):
                        continue
                    for mod_dir in sorted(group_dir.iterdir()):
                        if (
                            mod_dir.is_dir()
                            and not mod_dir.name.startswith(".")
                            and (include_disabled or not mod_dir.name.upper().startswith("DISABLED"))
                        ):
                            mod_units.append(mod_dir)
            else:
                mod_units.append(child)
        if not mod_units:
            mod_units = [root]

    verified_hashes: dict[str, dict[str, Any]] = {}
    strides_seen: set[int] = set()
    tex_formats_by_role: dict[str, set[str]] = {}
    mip0_crcs: dict[str, int] = {}
    mods_harvested: list[str] = []
    skipped_drm_mods: list[str] = []
    input_digests: list[str] = []

    for mod_dir in mod_units:
        if _is_drm_dir(mod_dir):
            skipped_drm_mods.append(mod_dir.name)
            continue
        mod_has_signal = False
        for p in sorted(mod_dir.rglob("*")):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(mod_dir).parts
            rel_posix = p.relative_to(mod_dir).as_posix()
            if not include_disabled and any(part.upper().startswith("DISABLED") for part in rel_parts):
                continue
            if any(m.lower() in rel_posix.lower() for m in ignored_markers):
                continue

            ext = p.suffix.lower()
            if ext == ".ini":
                raw = p.read_bytes()
                if b"\x00" in raw and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                    continue
                input_digests.append(hashlib.sha256(raw).hexdigest())
                doc = parse_ini_cst(decode_text_lenient(raw)[0])
                for h_item in doc.get("symbols", {}).get("hashes", []):
                    h_val = str(h_item["hash"]).lower()
                    if not _is_hex_hash(h_val):
                        continue
                    mod_has_signal = True
                    rec = verified_hashes.setdefault(
                        h_val,
                        {
                            "sections": [],
                            "match_first_index": [],
                            "source_mods": [],
                            "observed_count": 0,
                        },
                    )
                    sec = h_item.get("section")
                    if sec and sec not in rec["sections"]:
                        rec["sections"].append(sec)
                    mfi = h_item.get("match_first_index")
                    if mfi is not None and mfi not in rec["match_first_index"]:
                        rec["match_first_index"].append(mfi)
                    if mod_dir.name not in rec["source_mods"]:
                        rec["source_mods"].append(mod_dir.name)
                    rec["observed_count"] += 1

                for ln in doc.get("lines", []):
                    if ln["kind"] == "key_value" and ln["key"].lower() == "stride":
                        tok = ln["value"].split(";")[0].strip()
                        if tok.isdigit():
                            strides_seen.add(int(tok))
                            mod_has_signal = True

            elif ext == ".dds":
                if fast_header_only:
                    info = inspect_dds_header_fast(p)
                else:
                    raw = p.read_bytes()
                    info = inspect_dds_bytes(raw, filename=p.name)
                if info.get("valid_magic"):
                    mod_has_signal = True
                    role = info.get("inferred_role") or "unclassified"
                    fmt = str(info.get("dxgi_format_name", "UNKNOWN"))
                    tex_formats_by_role.setdefault(role, set()).add(fmt)
                    mips = info.get("mip_crc32c")
                    if isinstance(mips, dict) and "mip0" in mips:
                        mip0_crcs[f"{mod_dir.name}/{rel_posix}"] = mips["mip0"]
                    elif isinstance(mips, list) and mips:
                        mip0_crcs[f"{mod_dir.name}/{rel_posix}"] = mips[0]

        if mod_has_signal:
            mods_harvested.append(mod_dir.name)

    combined_sha = hashlib.sha256(
        "\n".join(sorted(input_digests)).encode("utf-8")
    ).hexdigest()

    if anonymize:
        for rec in verified_hashes.values():
            rec.pop("source_mods", None)
        mip0_crcs = {}

    provenance: dict[str, Any] = {
        "harvested_from": "<redacted>" if anonymize else str(root),
        "generated_utc": datetime.now(UTC).isoformat(),
        "mod_count": len(mods_harvested),
        "skipped_drm_count": len(skipped_drm_mods),
        "inputs_sha256": combined_sha,
        "anonymized": anonymize,
    }
    if not anonymize:
        provenance["mods_harvested"] = mods_harvested
        provenance["skipped_drm_mods"] = skipped_drm_mods

    return {
        "schema_version": "1.0",
        "game_id": game_id.lower(),
        "verified_hash_count": len(verified_hashes),
        "verified_hashes": verified_hashes,
        "migrations": {},
        "verified_assets": {
            "buffer_strides": sorted(strides_seen),
            "texture_formats": {k: sorted(v) for k, v in sorted(tex_formats_by_role.items())},
            "mip0_crc32c": mip0_crcs,
        },
        "provenance": provenance,
    }

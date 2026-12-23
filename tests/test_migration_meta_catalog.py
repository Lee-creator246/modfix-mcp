"""Promoted migration catalogs: `migration_meta` / IB `part_map` reach the catalog loader and hash_lookup_catalog.

All hashes are synthetic fixture values.
"""

from __future__ import annotations

import json
from pathlib import Path

from modfix_mcp.catalog_store import (
    clean_part_map,
    compose_part_maps,
    load_game_catalog_bundle,
    load_game_catalogs,
)
from modfix_mcp.server import ModfixContext

_PM_1 = [
    {"old_first_index": 0, "new_first_index": 0, "old_index_count": 600, "new_index_count": 620},
    {"old_first_index": 600, "new_first_index": 620, "old_index_count": 300, "new_index_count": 300},
    {"old_first_index": 900, "new_first_index": 920, "old_index_count": 300, "new_index_count": 300},
]
_PM_2 = [
    {"old_first_index": 0, "new_first_index": 0, "old_index_count": 620, "new_index_count": 640},
    {"old_first_index": 620, "new_first_index": 640, "old_index_count": 300, "new_index_count": 310},
    {"old_first_index": 920, "new_first_index": 950, "old_index_count": 300, "new_index_count": 300},
]


def _meta(new_hash: str, part_map=None, reviewed: bool = False) -> dict:
    m = {
        "new_hash": new_hash,
        "resource_kind": "ib",
        "confidence": 0.93,
        "tier": "high",
        "source": "auto_candidate",
        "reviewed": reviewed,
        "from_version": "1.0",
        "to_version": "1.1",
    }
    if part_map is not None:
        m["part_map"] = part_map
    return m


def _write(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _empty_rules(tmp_path: Path) -> Path:
    rules = tmp_path / "rules"
    (rules / "games").mkdir(parents=True)
    (rules / "catalogs").mkdir()
    return rules


def test_clean_and_compose_part_maps() -> None:
    assert clean_part_map(_PM_1) == _PM_1
    assert clean_part_map([]) is None
    assert clean_part_map([{"old_first_index": 0}]) is None
    assert clean_part_map([{**_PM_1[0], "new_index_count": -1}]) is None
    assert clean_part_map([{**_PM_1[0], "new_index_count": True}]) is None

    composed = compose_part_maps([_PM_1, _PM_2])
    assert composed == [
        {"old_first_index": 0, "new_first_index": 0, "old_index_count": 600, "new_index_count": 640},
        {"old_first_index": 600, "new_first_index": 640, "old_index_count": 300, "new_index_count": 310},
        {"old_first_index": 900, "new_first_index": 950, "old_index_count": 300, "new_index_count": 300},
    ]
    broken = [dict(r) for r in _PM_2]
    broken[1]["old_first_index"] = 999
    assert compose_part_maps([_PM_1, broken]) is None


def test_bundle_keeps_meta_only_for_matching_migrations(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MODFIX_CATALOGS_DIR", raising=False)
    rules = _empty_rules(tmp_path)
    _write(
        rules / "catalogs" / "gimi_a.json",
        {
            "game_id": "gimi",
            "migrations": {"a0000001": "d0000001", "a0000002": "d0000002", "a0000005": "d0000005"},
            "migration_meta": {
                "a0000001": _meta("d0000001", _PM_1),
                # meta disagreeing with this catalog's own migration is ignored
                "a0000002": _meta("ffffffff"),
                # malformed part map is dropped, the rest of the meta is kept
                "a0000005": _meta("d0000005", [{"old_first_index": "x"}]),
                # meta without a migration is ignored
                "a0000003": _meta("d0000003"),
            },
        },
    )
    # A later catalog remaps a0000001 elsewhere -> the stale meta must disappear.
    _write(rules / "catalogs" / "gimi_b.json", {"game_id": "gimi", "migrations": {"a0000001": "e0000001"}})

    bundle = load_game_catalog_bundle(rules, "gimi", state_root=tmp_path / "state")
    assert bundle["migrations"]["a0000001"] == "e0000001"
    assert set(bundle["migration_meta"]) == {"a0000005"}
    assert "part_map" not in bundle["migration_meta"]["a0000005"]
    assert bundle["migration_meta"]["a0000005"]["catalog_source"].endswith("gimi_a.json")

    # The legacy 3-tuple API is unchanged.
    migrations, _verified, sources = load_game_catalogs(rules, "gimi", state_root=tmp_path / "state")
    assert migrations == bundle["migrations"]
    assert len(sources) == 2


def test_hash_lookup_returns_hop_meta_and_composed_part_map(tmp_path: Path) -> None:
    cat = _write(
        tmp_path / "gimi_migrations.json",
        {
            "game_id": "gimi",
            "migrations": {"a0000001": "b0000001", "b0000001": "c0000001", "a0000009": "c0000009"},
            "migration_meta": {
                "a0000001": _meta("b0000001", _PM_1, reviewed=True),
                "b0000001": _meta("c0000001", _PM_2),
            },
        },
    )
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    res = ctx.invoke(
        "hash_lookup_catalog",
        {"game_id": "gimi", "hashes": ["a0000001", "a0000009"], "catalog_path": str(cat)},
    )
    assert res["ok"] is True
    data = res["data"]
    assert data["migration_meta_entries"] == 2
    by_h = {m["old_hash"]: m for m in data["matches"]}
    chained = by_h["a0000001"]
    assert chained["new_hash"] == "c0000001"
    assert [m["old_hash"] for m in chained["hop_meta"]] == ["a0000001", "b0000001"]
    assert chained["part_map"][1] == {
        "old_first_index": 600,
        "new_first_index": 640,
        "old_index_count": 300,
        "new_index_count": 310,
    }
    assert chained["auto_unreviewed"] is True  # second hop was never reviewed
    # Hand-written migrations without meta look exactly as before.
    assert "hop_meta" not in by_h["a0000009"]
    assert "part_map" not in by_h["a0000009"]

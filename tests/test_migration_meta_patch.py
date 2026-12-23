"""INI planner consumes migration `part_map` to remap match_first_index / match_index_count.

All hashes are synthetic fixture values.
"""

from __future__ import annotations

import json
from pathlib import Path

from modfix_mcp.server import ModfixContext

_PM_1 = [
    {"old_first_index": 0, "new_first_index": 0, "old_index_count": 600, "new_index_count": 620},
    {"old_first_index": 600, "new_first_index": 620, "old_index_count": 300, "new_index_count": 300},
    {"old_first_index": 900, "new_first_index": 920, "old_index_count": 300, "new_index_count": 300},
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


def _ini_plan(ctx: ModfixContext, mod: Path, src: str, **kwargs) -> dict:
    (mod / "mod.ini").write_text(src, encoding="utf-8", newline="")
    h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    res = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": h, "game_id": "gimi", "operations": ["migrate_hashes"], **kwargs},
    )
    assert res["ok"] is True
    return res["data"]


_INI = (
    "[TextureOverrideBodyA]\n"
    "hash = a0000001\n"
    "match_first_index = 600 ; arms\n"
    "match_index_count = 300\n"
    "ib = ResourceBodyA\n"
    "[TextureOverrideBodyB]\n"
    "hash = a0000001\n"
    "match_first_index = 900\n"
    "ib = ResourceBodyB\n"
    "[TextureOverrideOther]\n"
    "hash = 12345678\n"
    "match_first_index = 600\n"
)


def test_patch_plan_ini_remaps_match_first_index_with_part_map(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod = tmp_path / "mod"
    mod.mkdir()

    plain = _ini_plan(ctx, mod, _INI, hash_map={"a0000001": "d0000001"})
    plain_text = plain["operations"][0]["new_content_utf8"]
    assert "match_first_index = 600 ; arms\n" in plain_text  # no meta -> unchanged behaviour

    plan = _ini_plan(
        ctx,
        mod,
        _INI,
        hash_map={"a0000001": "d0000001"},
        migration_meta={"A0000001": {"part_map": _PM_1, "source": "catalog", "reviewed": True}},
    )
    text = plan["operations"][0]["new_content_utf8"]
    assert "hash = d0000001\nmatch_first_index = 620 ; arms\nmatch_index_count = 300\n" in text
    assert "hash = d0000001\nmatch_first_index = 920\n" in text
    # A section whose hash did not migrate keeps its draw range.
    assert "hash = 12345678\nmatch_first_index = 600\n" in text
    assert plan["requires_human_confirm"] is False
    assert "IB part_map" in plan["operations"][0]["description"]
    assert plan["idempotency_key"] != plain["idempotency_key"]


def test_patch_plan_ini_unmapped_draw_range_requires_confirm(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod = tmp_path / "mod"
    mod.mkdir()
    src = "[TextureOverrideBody]\nhash = a0000001\nmatch_first_index = 777\n"
    plan = _ini_plan(
        ctx,
        mod,
        src,
        hash_map={"a0000001": "d0000001"},
        migration_meta={"a0000001": {"part_map": _PM_1, "source": "auto_candidate", "reviewed": False}},
    )
    text = plan["operations"][0]["new_content_utf8"]
    assert "hash = d0000001\nmatch_first_index = 777\n" in text
    assert plan["requires_human_confirm"] is True
    desc = plan["operations"][0]["description"]
    assert "human check required" in desc
    assert "auto-proposed and unreviewed" in desc


def test_diagnose_stages_hash_migration_with_part_map(tmp_path: Path) -> None:
    cat = _write(
        tmp_path / "gimi_migrations_1.0_to_1.1.json",
        {
            "game_id": "gimi",
            "migrations": {"a0000001": "d0000001"},
            "migration_meta": {"a0000001": _meta("d0000001", _PM_1, reviewed=True)},
        },
    )
    mod = tmp_path / "mod"
    mod.mkdir()
    (mod / "mod.ini").write_text(_INI, encoding="utf-8", newline="")
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    diag = ctx.invoke(
        "mod_diagnose_and_plan",
        {"mod_root": str(mod), "game_id": "gimi", "catalog_path": str(cat)},
    )
    assert diag["ok"] is True
    plans = [p for p in diag["data"]["staged_plans"] if "migrate_hashes" in p["operations"]]
    assert len(plans) == 1
    full = ctx.plan_cache[plans[0]["plan_id"]]
    text = full["operations"][0]["new_content_utf8"]
    assert "match_first_index = 620 ; arms\n" in text
    assert "match_first_index = 920\n" in text

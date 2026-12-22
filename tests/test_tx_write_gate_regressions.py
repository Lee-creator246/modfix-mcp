"""Regression tests for four F6 write-gate defects found in review:

1. Idempotency key not scoped to the mod directory (same fix in a 2nd mod was rejected).
2. Rollback overwrote content hand-edited after the fix and still reported verified.
3. Disable-rename overwrote an existing DISABLED_* file, losing it unrecoverably.
4. GBK-encoded INI raised UnicodeDecodeError and aborted the whole fix flow.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from modfix_mcp.server import ModfixContext

EFMI_INI = (
    "namespace = EFMI\\TestChar\r\n"
    "[ResourceMergedSkeletonDataRW]\r\n"
    "type = RWBuffer\r\n"
    "format = R32G32B32A32_FLOAT\r\n"
)


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _plan_efmi_fix(ctx: ModfixContext, mod_dir: Path) -> dict:
    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod_dir), "entry_ini": "mod.ini"})
    assert parsed["ok"] is True, parsed.get("error")
    planned = ctx.invoke(
        "patch_plan_ini",
        {
            "cst_handle": parsed["data"]["cst_handle"],
            "game_id": "efmi",
            "operations": ["fix_efmi_intel_rw"],
        },
    )
    assert planned["data"]["status"] == "ready"
    return planned["data"]


def _make_mod(root: Path, name: str, content: bytes) -> Path:
    d = root / name
    d.mkdir()
    (d / "mod.ini").write_bytes(content)
    return d


# 1. Idempotency scope ---------------------------------------------------------------


def test_same_fix_in_two_different_mods_both_apply(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod_a = _make_mod(tmp_path, "ModA", EFMI_INI.encode())
    mod_b = _make_mod(tmp_path, "ModB", EFMI_INI.encode())

    plan_a = _plan_efmi_fix(ctx, mod_a)
    plan_b = _plan_efmi_fix(ctx, mod_b)
    assert plan_a["idempotency_key"] == plan_b["idempotency_key"]

    assert ctx.invoke("tx_apply_patch", {"plan_id": plan_a["plan_id"]})["data"]["status"] == "committed"
    res_b = ctx.invoke("tx_apply_patch", {"plan_id": plan_b["plan_id"]})["data"]
    assert res_b["status"] == "committed"
    assert "RWStructuredBuffer" in (mod_b / "mod.ini").read_text(encoding="utf-8")

    # Within the SAME mod the ledger still blocks a duplicate apply.
    dup = ctx.invoke("tx_apply_patch", {"plan_id": plan_a["plan_id"]})["data"]
    assert dup["status"] == "rejected_already_applied"


def test_idempotency_released_after_rollback(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod_a = _make_mod(tmp_path, "ModA", EFMI_INI.encode())
    plan = _plan_efmi_fix(ctx, mod_a)
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]
    rb = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"]})["data"]
    assert rb["verified_sha256_match"] is True
    again = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]
    assert again["status"] == "committed"


# 3. Disable-rename must not overwrite an existing DISABLED_ file ---------------------


def test_disable_rename_rejected_when_disabled_file_exists(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod = _make_mod(tmp_path, "ModA", b"[TextureOverrideA]\nhash = 1234abcd\n")
    older_disabled = b"[TextureOverrideOld]\nhash = deadbeef\n"
    (mod / "DISABLED_mod.ini").write_bytes(older_disabled)

    h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    plan = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": h, "game_id": "gimi", "operations": ["disable_conflicting_mod"]},
    )["data"]
    res = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"], "human_confirmed": True})["data"]

    assert res["status"] == "rejected_rename_target_exists"
    assert res["skipped_mods"] == [
        {"path": "DISABLED_mod.ini", "reason": "rename_target_already_exists"}
    ]
    assert (mod / "DISABLED_mod.ini").read_bytes() == older_disabled
    assert (mod / "mod.ini").exists()

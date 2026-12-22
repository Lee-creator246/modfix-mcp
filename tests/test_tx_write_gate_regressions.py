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


# 2. Rollback must not clobber later hand edits --------------------------------------


def test_rollback_refuses_when_file_edited_after_apply(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod = _make_mod(tmp_path, "ModA", EFMI_INI.encode())
    ini = mod / "mod.ini"
    plan = _plan_efmi_fix(ctx, mod)
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]

    hand_edited = ini.read_bytes() + b"; my manual tweak\r\n"
    ini.write_bytes(hand_edited)

    rb = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"]})["data"]
    assert rb["status"] == "rejected_modified_since_apply"
    assert rb["verified_sha256_match"] is False
    assert rb["restored_files"] == []
    assert rb["conflicts"] == [{"path": "mod.ini", "reason": "modified_since_apply"}]
    assert ini.read_bytes() == hand_edited  # untouched

    # Ledger entry stays active, so the fix still counts as applied.
    hist = ctx.invoke("tx_list_history", {})["data"]["transactions"]
    assert hist[-1]["rolled_back"] is False


def test_forced_rollback_backs_up_hand_edits_first(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    original = EFMI_INI.encode()
    mod = _make_mod(tmp_path, "ModA", original)
    ini = mod / "mod.ini"
    plan = _plan_efmi_fix(ctx, mod)
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]
    hand_edited = ini.read_bytes() + b"; my manual tweak\r\n"
    ini.write_bytes(hand_edited)

    rb = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"], "force": True})["data"]
    assert rb["status"] == "rolled_back_with_overrides"
    assert ini.read_bytes() == original
    # Hand edits were overridden, so the result is honest about it.
    assert rb["verified_sha256_match"] is False
    assert len(rb["overwritten_backups"]) == 1
    assert Path(rb["overwritten_backups"][0]["backup"]).read_bytes() == hand_edited

    second = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"]})["data"]
    assert second["status"] == "already_rolled_back"
    assert ini.read_bytes() == original


def test_clean_rollback_still_verified(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    original = EFMI_INI.encode()
    mod = _make_mod(tmp_path, "ModA", original)
    plan = _plan_efmi_fix(ctx, mod)
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]
    rb = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"]})["data"]
    assert rb["status"] == "rolled_back"
    assert rb["verified_sha256_match"] is True
    assert rb["conflicts"] == []
    assert (mod / "mod.ini").read_bytes() == original


def test_rollback_of_rename_refuses_when_original_path_reoccupied(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod = _make_mod(tmp_path, "ModA", b"[TextureOverrideA]\nhash = 1234abcd\n")
    h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    plan = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": h, "game_id": "gimi", "operations": ["disable_conflicting_mod"]},
    )["data"]
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"], "human_confirmed": True})["data"]
    assert tx["status"] == "committed"

    new_ini = b"[TextureOverrideNew]\nhash = cafebabe\n"
    (mod / "mod.ini").write_bytes(new_ini)  # user dropped in a new mod.ini meanwhile

    rb = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"]})["data"]
    assert rb["status"] == "rejected_modified_since_apply"
    assert {"path": "mod.ini", "reason": "original_path_reoccupied"} in rb["conflicts"]
    assert (mod / "mod.ini").read_bytes() == new_ini
    assert (mod / "DISABLED_mod.ini").exists()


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

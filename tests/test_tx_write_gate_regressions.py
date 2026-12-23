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
from modfix_mcp.text_codec import decode_text_bytes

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


def test_forced_rollback_of_hand_edited_disabled_file_restores_snapshot(tmp_path: Path) -> None:
    """Review case: DISABLED_mod.ini edited after the disable-rename, then force rollback.

    The edited bytes must be backed up and mod.ini must come back as the snapshot
    original, not as the hand-edited DISABLED_ file moved back.
    """
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    original = b"[TextureOverrideA]\nhash = 1234abcd\n"
    mod = _make_mod(tmp_path, "ModA", original)
    h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    plan = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": h, "game_id": "gimi", "operations": ["disable_conflicting_mod"]},
    )["data"]
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"], "human_confirmed": True})["data"]
    assert tx["status"] == "committed"

    disabled = mod / "DISABLED_mod.ini"
    hand_edited = original + b"; tweaked while disabled\n"
    disabled.write_bytes(hand_edited)

    refused = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"]})["data"]
    assert refused["status"] == "rejected_modified_since_apply"
    assert disabled.read_bytes() == hand_edited

    rb = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"], "force": True})["data"]
    assert rb["status"] == "rolled_back_with_overrides"
    assert (mod / "mod.ini").read_bytes() == original
    assert not disabled.exists()
    assert len(rb["overwritten_backups"]) == 1
    assert rb["overwritten_backups"][0]["path"] == "DISABLED_mod.ini"
    assert Path(rb["overwritten_backups"][0]["backup"]).read_bytes() == hand_edited
    assert rb["verified_sha256_match"] is False  # hand edits were overridden


def test_forced_rollback_of_rename_backs_up_reoccupied_original_path(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    original = b"[TextureOverrideA]\nhash = 1234abcd\n"
    mod = _make_mod(tmp_path, "ModA", original)
    h = ctx.invoke("ini_parse_cst", {"mod_root": str(mod), "entry_ini": "mod.ini"})["data"]["cst_handle"]
    plan = ctx.invoke(
        "patch_plan_ini",
        {"cst_handle": h, "game_id": "gimi", "operations": ["disable_conflicting_mod"]},
    )["data"]
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"], "human_confirmed": True})["data"]
    new_ini = b"[TextureOverrideNew]\nhash = cafebabe\n"
    (mod / "mod.ini").write_bytes(new_ini)

    rb = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"], "force": True})["data"]
    assert rb["status"] == "rolled_back_with_overrides"
    assert (mod / "mod.ini").read_bytes() == original
    assert not (mod / "DISABLED_mod.ini").exists()
    assert [b["path"] for b in rb["overwritten_backups"]] == ["mod.ini"]
    assert Path(rb["overwritten_backups"][0]["backup"]).read_bytes() == new_ini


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


# 4. Non-UTF-8 INI files -------------------------------------------------------------

GBK_INI = (
    "; 角色模组 中文注释\r\n"
    "[ResourceMergedSkeletonDataRW]\r\n"
    "type = RWBuffer\r\n"
    "format = R32G32B32A32_FLOAT\r\n"
).encode("gbk")


def test_decode_text_bytes_round_trips_supported_encodings() -> None:
    for raw, enc in [
        (GBK_INI, "gbk"),
        ("\ufeff[A]\r\nx = 1\r\n".encode(), "utf-8"),
        ("\ufeff[A]\r\n; 注释\r\n".encode("utf-16-le"), "utf-16-le"),
        ("\ufeff[A]\r\n; 注释\r\n".encode("utf-16-be"), "utf-16-be"),
    ]:
        text, detected = decode_text_bytes(raw)
        assert detected == enc
        assert text.encode(detected) == raw


def test_gbk_ini_full_fix_flow_preserves_encoding(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod = _make_mod(tmp_path, "GbkMod", GBK_INI)
    ini = mod / "mod.ini"
    orig_sha = _sha(ini)

    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod), "entry_ini": "mod.ini"})
    assert parsed["ok"] is True, parsed.get("error")
    assert parsed["data"]["source_encoding"] == "gbk"
    assert parsed["data"]["roundtrip_byte_identical"] is True

    plan = _plan_efmi_fix(ctx, mod)
    assert plan["precondition_hashes"]["mod.ini"] == orig_sha
    assert plan["operations"][0]["text_encoding"] == "gbk"

    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]
    assert tx["status"] == "committed"
    patched = ini.read_bytes()
    # Still GBK: the Chinese comment bytes are unchanged, only the fixed line differs.
    assert patched.startswith("; 角色模组 中文注释\r\n".encode("gbk"))
    assert "RWStructuredBuffer" in patched.decode("gbk")

    verified = ctx.invoke(
        "verify_static_gate",
        {"mod_root": str(mod), "entry_ini": "mod.ini", "tx_id": tx["tx_id"], "game_id": "efmi"},
    )
    assert verified["ok"] is True, verified.get("error")

    rb = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"]})["data"]
    assert rb["verified_sha256_match"] is True
    assert _sha(ini) == orig_sha


def test_unencodable_edit_is_rejected_before_touching_disk(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod = _make_mod(tmp_path, "GbkMod", GBK_INI)
    ini = mod / "mod.ini"
    plan = _plan_efmi_fix(ctx, mod)
    # Simulate an edit that introduces a character GBK cannot represent.
    cached = ctx.plan_cache[plan["plan_id"]]
    cached["operations"][0]["new_content_utf8"] += "; emoji \U0001f600\r\n"

    res = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]
    assert res["status"] == "rejected_text_encoding"
    assert ini.read_bytes() == GBK_INI


def test_forced_rollback_refuses_edited_rename_without_snapshot(tmp_path: Path) -> None:
    """A rename with no snapshot of its source cannot be force-restored; nothing may change."""
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    mod = _make_mod(tmp_path, "ModA", b"[TextureOverrideA]\nhash = 1234abcd\n")
    ctx.plan_cache["plan_nosnap"] = {
        "plan_id": "plan_nosnap",
        "mod_root": str(mod),
        "status": "ready",
        "idempotency_key": "idem_nosnap",
        "requires_human_confirm": False,
        "precondition_hashes": {},
        "operations": [
            {"op": "rename_disable", "rel_path": "mod.ini", "rename_to": "DISABLED_mod.ini"}
        ],
    }
    tx = ctx.invoke("tx_apply_patch", {"plan_id": "plan_nosnap"})["data"]
    assert tx["status"] == "committed"
    disabled = mod / "DISABLED_mod.ini"
    disabled.write_bytes(b"edited\n")

    rb = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"], "force": True})["data"]
    assert rb["status"] == "rejected_cannot_restore"
    assert {"path": "DISABLED_mod.ini", "reason": "renamed_file_modified_no_snapshot"} in rb["conflicts"]
    assert disabled.read_bytes() == b"edited\n"
    assert not (mod / "mod.ini").exists()


def test_cli_rollback_force_flag(tmp_path: Path, capsys) -> None:
    import json

    from modfix_mcp.cli import main as cli_main

    state = tmp_path / ".modfix"
    ctx = ModfixContext(state_root=state)
    original = EFMI_INI.encode()
    mod = _make_mod(tmp_path, "ModA", original)
    ini = mod / "mod.ini"
    plan = _plan_efmi_fix(ctx, mod)
    tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]
    hand_edited = ini.read_bytes() + b"; my manual tweak\r\n"
    ini.write_bytes(hand_edited)

    assert cli_main(["rollback", tx["tx_id"], "--state-root", str(state)]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "rejected_modified_since_apply"
    assert ini.read_bytes() == hand_edited

    assert cli_main(["rollback", tx["tx_id"], "--state-root", str(state), "--force"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "rolled_back_with_overrides"
    assert ini.read_bytes() == original
    assert Path(out["overwritten_backups"][0]["backup"]).read_bytes() == hand_edited

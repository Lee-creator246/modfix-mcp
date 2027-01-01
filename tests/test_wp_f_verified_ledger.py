"""WP-F: incremental verified-mods ledger for mod_batch_audit + before/after status summary."""

from __future__ import annotations

import json
import os
from pathlib import Path

from modfix_mcp.cli import main as cli_main
from modfix_mcp.server import ModfixContext
from modfix_mcp.verified_ledger import (
    LEDGER_FILENAME,
    LEVEL_VERIFIED,
    build_status_summary,
    classify_mod,
    compute_ini_sig,
    ledger_key,
    load_ledger,
    save_ledger_atomic,
    status_for,
)

HEALTHY_INI = "[TextureOverrideFakeA]\nhash = aaaa1111\n"
COLLIDE_INI = "[TextureOverrideFakeShared]\nhash = 0badf00d\nmatch_first_index = 0\n"


def _mk_mod(root: Path, rel: str, ini_text: str, name: str = "mod.ini") -> Path:
    d = root / rel
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(ini_text, encoding="utf-8")
    return d


def _library(tmp_path: Path) -> Path:
    mods = tmp_path / "Mods"
    _mk_mod(mods, "FakeHealthyA", HEALTHY_INI)
    _mk_mod(mods, "FakeHealthyB", "[TextureOverrideFakeB]\nhash = bbbb2222\n")
    _mk_mod(mods, "_MANAGED_/group_1/FakeManaged", "[TextureOverrideFakeC]\nhash = cccc3333\n")
    drm = _mk_mod(mods, "FakeLocked", "[TextureOverrideFakeD]\nhash = dddd4444\n")
    (drm / "payload.enc").write_bytes(b"\x00\x01")
    return mods


def _batch(ctx: ModfixContext, mods: Path, **kw: object) -> dict:
    res = ctx.invoke("mod_batch_audit", {"mods_root": str(mods), "game_id": "zzmi", **kw})
    assert res["ok"] is True, res.get("error")
    assert res["truncated"] is False
    return res["data"]


# ---------------------------------------------------------------- signature


def test_ini_sig_changes_on_size_and_mtime_and_ignores_disabled(tmp_path: Path) -> None:
    mod = _mk_mod(tmp_path, "FakeSig", HEALTHY_INI)
    ini = mod / "mod.ini"
    sig0, n0 = compute_ini_sig(mod)
    assert n0 == 1
    assert compute_ini_sig(mod)[0] == sig0  # stable

    st = ini.stat()
    os.utime(ini, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    sig_mtime, _ = compute_ini_sig(mod)
    assert sig_mtime != sig0

    st = ini.stat()
    ini.write_text(HEALTHY_INI + "; extra comment\n", encoding="utf-8")
    os.utime(ini, ns=(st.st_atime_ns, st.st_mtime_ns))  # same mtime, different size
    sig_size, _ = compute_ini_sig(mod)
    assert sig_size != sig_mtime

    (mod / "DISABLED_old.ini").write_text("[X]\n", encoding="utf-8")
    (mod / "notes.txt").write_text("not an ini", encoding="utf-8")
    assert compute_ini_sig(mod) == (sig_size, 1)


def test_ledger_key_uses_group_or_root(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    a = mods / "_MANAGED_" / "group_7" / "FakeSkin"
    b = mods / "FakeRootMod"
    assert ledger_key("efmi", mods, a) == "efmi/group_7/FakeSkin"
    assert ledger_key("efmi", mods, b) == "efmi/ROOT/FakeRootMod"


def test_classify_and_atomic_roundtrip_and_corrupt_is_moved_aside(tmp_path: Path) -> None:
    from modfix_mcp.verified_ledger import tool_version

    root = "/fake/Mods"
    assert classify_mod(None, ini_sig="s", context_sig="c", mods_root=root) == "new"
    e = {"mods_root": root, "ini_sig": "s", "context_sig": "c", "doctor_ver": tool_version(), "verified": True}
    assert classify_mod(e, ini_sig="s", context_sig="c", mods_root=root) == "unchanged"
    assert classify_mod(e, ini_sig="s2", context_sig="c", mods_root=root) == "changed"
    assert classify_mod(e, ini_sig="s", context_sig="c2", mods_root=root) == "context_changed"
    assert classify_mod({**e, "verified": False}, ini_sig="s", context_sig="c", mods_root=root) == "unverified"
    assert classify_mod(e, ini_sig="s", context_sig="c", mods_root="/other") == "new"

    p = tmp_path / "state" / LEDGER_FILENAME
    save_ledger_atomic(p, {"schema": 1, "entries": {"k": e}, "runs": {}})
    data, note = load_ledger(p)
    assert note is None and data["entries"]["k"]["ini_sig"] == "s"
    assert [x.name for x in p.parent.iterdir()] == [LEDGER_FILENAME]  # no temp leftovers

    p.write_text("{not json", encoding="utf-8")
    data, note = load_ledger(p)
    assert data["entries"] == {} and note and "moved aside" in note
    assert not p.exists()
    assert len(list(p.parent.glob("verified_mods_ledger.corrupt-*.json"))) == 1  # never deleted


# ---------------------------------------------------------------- batch tool


def test_default_batch_unchanged_and_writes_no_ledger(tmp_path: Path) -> None:
    mods = _library(tmp_path)
    state = tmp_path / ".modfix"
    ctx = ModfixContext(state_root=state, session_id="s_default")
    data = _batch(ctx, mods)
    assert set(data) == {
        "mods_root",
        "game_id",
        "freeze_mod_writes",
        "major_patch_cooldown",
        "core_lib_audit",
        "hash_collision_count",
        "hash_collisions",
        "hash_risk_summary",  # Pass 8 risk classes (shared-hash audit)
        "duplicate_copies",  # duplicate mod/plugin copies
        "mod_count",
        "verdict_counts",
        "mods",
    }
    assert set(data["mods"][0]) == {
        "mod_name",
        "mod_root",
        "game_id",
        "verdict",
        "step_count",
        "conflict_count",
        "colliding_hashes",
        "collision_risk_classes",
        "top_issue",
    }
    assert not (state / LEDGER_FILENAME).exists()


def test_incremental_skips_unchanged_and_reaudits_changed(tmp_path: Path) -> None:
    mods = _library(tmp_path)
    state = tmp_path / ".modfix"
    ctx = ModfixContext(state_root=state, session_id="s_inc")

    first = _batch(ctx, mods, incremental=True)
    assert first["mod_count"] == 4
    assert first["incremental"]["counts"] == {"new": 4}
    assert first["ledger"]["write"] == "written"
    ledger = json.loads((state / LEDGER_FILENAME).read_text(encoding="utf-8"))
    keys = set(ledger["entries"])
    assert "zzmi/group_1/FakeManaged" in keys and "zzmi/ROOT/FakeHealthyA" in keys
    ok = ledger["entries"]["zzmi/ROOT/FakeHealthyA"]
    assert ok["verified"] is True and ok["level"] == LEVEL_VERIFIED and ok["verified_at"]
    assert ok["doctor_ver"] and len(ok["ini_sig"]) == 32
    locked = ledger["entries"]["zzmi/ROOT/FakeLocked"]
    assert locked["verified"] is False  # DRM -> error-level, never verified

    # Nothing changed: 3 verified mods skipped, DRM one re-audited.
    second = _batch(ctx, mods, incremental=True)
    inc = second["incremental"]
    assert inc["skipped_unchanged_count"] == 3
    assert inc["counts"] == {"skipped_unchanged": 3, "unverified": 1}
    skipped = {s["ledger_key"]: s for s in inc["skipped_unchanged"]}
    assert skipped["zzmi/ROOT/FakeHealthyA"]["verdict"] == "healthy"
    assert skipped["zzmi/ROOT/FakeHealthyA"]["verified_at"] == ok["verified_at"]
    by_key = {m["ledger_key"]: m for m in second["mods"]}
    assert by_key["zzmi/ROOT/FakeLocked"]["status"] == "CRIT"
    assert by_key["zzmi/ROOT/FakeHealthyB"]["status"] == "OK"

    # Touch one INI (size change) -> only that mod is re-reviewed.
    ini = mods / "FakeHealthyB" / "mod.ini"
    ini.write_text(ini.read_text(encoding="utf-8") + "; edited\n", encoding="utf-8")
    third = _batch(ctx, mods, incremental=True)
    assert third["incremental"]["counts"] == {"skipped_unchanged": 2, "changed": 1, "unverified": 1}

    # force re-audits everything.
    forced = _batch(ctx, mods, force=True)
    assert forced["incremental"]["counts"] == {"forced": 4}
    assert forced["incremental"]["skipped_unchanged_count"] == 0


def test_skipped_mod_still_picks_up_new_cross_mod_collision(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _mk_mod(mods, "FakeA", COLLIDE_INI)
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_coll")
    first = _batch(ctx, mods, incremental=True)
    assert first["mods"][0]["status"] == "OK"

    _mk_mod(mods, "FakeB", COLLIDE_INI.replace("FakeShared", "FakeShared2"))
    second = _batch(ctx, mods, incremental=True)
    by_name = {m["mod_name"]: m for m in second["mods"]}
    assert by_name["FakeA"]["audit"] == "skipped_unchanged"
    assert by_name["FakeA"]["verdict"] == "needs_human_confirm"
    assert "HASH_COLLISION" in by_name["FakeA"]["issue_codes"]
    assert by_name["FakeA"]["status"] == "WARN"


def test_summary_deltas_vs_previous_run(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _mk_mod(mods, "FakeA", COLLIDE_INI)
    _mk_mod(mods, "FakeB", COLLIDE_INI.replace("FakeShared", "FakeShared2"))
    _mk_mod(mods, "FakeC", HEALTHY_INI)
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_delta")

    first = _batch(ctx, mods, incremental=True)
    s1 = first["batch_summary"]
    assert s1["has_previous_run"] is False
    assert s1["status"]["OK"]["count"] == 1 and s1["status"]["WARN"]["count"] == 2
    assert s1["status"]["OK"]["pct"] == 33.3

    # "Fix" the collision by giving FakeB its own hash.
    ini = mods / "FakeB" / "mod.ini"
    ini.write_text("[TextureOverrideFakeOwn]\nhash = eeee5555\nmatch_first_index = 0\n", encoding="utf-8")
    second = _batch(ctx, mods, incremental=True)
    s2 = second["batch_summary"]
    assert s2["has_previous_run"] is True
    assert s2["status"]["OK"] == {"count": 3, "pct": 100.0, "before": 1, "before_pct": 33.3, "delta": 2}
    assert s2["status"]["WARN"]["delta"] == -2
    assert "OK 1 (33.3%) -> 3 (100.0%) [+2]" in s2["status_line"]
    row = next(r for r in s2["issue_table"] if r["code"] == "HASH_COLLISION")
    assert row == {"code": "HASH_COLLISION", "after": 0, "before": 2, "delta": -2, "fix_rate_pct": 100.0}


def test_build_status_summary_pure_and_status_mapping() -> None:
    assert status_for("healthy", False) == "OK"
    assert status_for("auto_fixable", False) == "WARN"
    assert status_for("healthy", True) == "CRIT"
    assert status_for("blocked_drm", False) == "CRIT"
    mods = [{"status": "OK", "issue_codes": []}, {"status": "CRIT", "issue_codes": ["INI_ERROR"]}]
    prev = {"mod_count": 2, "status_counts": {"CRIT": 2}, "issue_code_counts": {"INI_ERROR": 2}}
    s = build_status_summary(mods, prev)
    assert s["status"]["CRIT"]["delta"] == -1
    assert s["issue_table"][0]["fix_rate_pct"] == 50.0


def test_ledger_never_written_inside_mods_root(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _mk_mod(mods, "FakeA", HEALTHY_INI)
    inner_state = mods / ".modfix"
    ctx = ModfixContext(state_root=inner_state, session_id="s_inside")
    data = _batch(ctx, mods, incremental=True)
    assert data["ledger"]["write"] == "skipped_state_root_inside_mods_root"
    assert not (inner_state / LEDGER_FILENAME).exists()
    assert not list(mods.rglob(LEDGER_FILENAME))

    outer = tmp_path / "state_outside"
    ctx2 = ModfixContext(state_root=outer, session_id="s_out")
    _batch(ctx2, mods, incremental=True)
    assert (outer / LEDGER_FILENAME).exists()
    assert not list(mods.rglob(LEDGER_FILENAME))
    # user mod file untouched (read-only)
    assert (mods / "FakeA" / "mod.ini").read_text(encoding="utf-8") == HEALTHY_INI


def test_large_library_stays_within_budget(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    for i in range(90):
        _mk_mod(mods, f"_MANAGED_/group_{i % 5}/FakeBulkMod_{i:03d}", f"namespace = fake\\bulk{i:03d}\n[TextureOverrideFake{i}]\nhash = {i:08x}\n")
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_big")
    res = ctx.invoke("mod_batch_audit", {"mods_root": str(mods), "game_id": "efmi", "incremental": True})
    assert res["ok"] is True and res["truncated"] is False
    assert len(json.dumps(res["data"]).encode("utf-8")) <= 16 * 1024
    data = res["data"]
    assert data["mods_total"] == 90 and data["mods_truncated"] is True
    assert data["batch_summary"]["status"]["OK"]["count"] == 90
    q = ctx.invoke(
        "evidence_query",
        {"evidence_id": data["full_report_evidence_id"], "list_key": "mods", "offset": 0, "limit": 5},
    )
    assert q["ok"] is True and q["data"]["total_rows"] == 90


def test_cli_batch_incremental_and_force(tmp_path: Path, capsys) -> None:
    mods = tmp_path / "Mods"
    _mk_mod(mods, "FakeA", HEALTHY_INI)
    state = tmp_path / "st"
    base = ["batch", str(mods), "--game", "gimi", "--state-root", str(state)]

    assert cli_main(base) == 0
    out0 = json.loads(capsys.readouterr().out)
    assert "batch_summary" not in out0 and not (state / LEDGER_FILENAME).exists()

    assert cli_main([*base, "--incremental"]) == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["incremental"]["counts"] == {"new": 1}

    assert cli_main([*base, "--incremental"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["incremental"]["skipped_unchanged_count"] == 1

    assert cli_main([*base, "--incremental", "--force"]) == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["incremental"]["counts"] == {"forced": 1}


# ---------------------------------------------------------------- review-fix: parity + 16 KB budget


def _colliding_library(tmp_path: Path, n_mods: int = 200, n_hashes: int = 150) -> Path:
    """n_mods synthetic mods; hashes 0..n_hashes-1 are each shared by two mods."""
    mods = tmp_path / "Mods"
    for i in range(n_mods):
        secs = []
        for k in range(3):
            slot = (i * 3 + k) % (n_mods * 3 - n_hashes)
            secs.append(f"[TextureOverrideFakeBulk{i}_{k}]\nhash = {slot:08x}\nmatch_first_index = 0\n")
        _mk_mod(mods, f"FakeBulkMod_{i:03d}", "".join(secs))
    return mods


def test_incremental_rows_match_default_path_blocks(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _mk_mod(mods, "FakeA", COLLIDE_INI)
    _mk_mod(mods, "FakeB", COLLIDE_INI.replace("FakeShared", "FakeShared2"))
    _mk_mod(mods, "FakeA - Copy", COLLIDE_INI)  # exact duplicate folder of FakeA
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_parity")

    default = _batch(ctx, mods)
    inc = _batch(ctx, mods, incremental=True)
    assert "duplicate_copies" in inc
    assert inc["duplicate_copies"] == default["duplicate_copies"]
    d_rows = {m["mod_name"]: m for m in default["mods"]}
    for row in inc["mods"]:
        assert row["collision_risk_classes"] == d_rows[row["mod_name"]]["collision_risk_classes"]
    assert any(r["collision_risk_classes"] for r in inc["mods"])

    # Skipped (unchanged) mods still carry the fresh per-run risk classes.
    again = _batch(ctx, mods, incremental=True)
    for row in again["mods"]:
        assert row["collision_risk_classes"] == d_rows[row["mod_name"]]["collision_risk_classes"]


def test_default_batch_large_library_is_compacted_not_envelope_truncated(tmp_path: Path) -> None:
    mods = _colliding_library(tmp_path)
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_big_default")
    res = ctx.invoke("mod_batch_audit", {"mods_root": str(mods), "game_id": "zzmi"})
    assert res["ok"] is True
    assert res["truncated"] is False  # no blind envelope projection
    data = res["data"]
    assert len(json.dumps(data, ensure_ascii=False).encode("utf-8")) <= 16 * 1024
    assert "resource_constraint" not in data
    assert data["mod_count"] == 200 and data["mods_total"] == 200 and data["mods_truncated"] is True
    assert data["hash_collision_count"] == 150
    assert sum(data["verdict_counts"].values()) == 200
    assert data["hash_risk_summary"]["collision_count"] == 150
    assert "duplicate_copies" in data
    assert 0 < len(data["hash_collisions_top"]) <= 20
    assert data["hash_collisions_truncated"] is True
    assert {"mod_name", "verdict", "collision_risk_classes"} <= set(data["mods"][0])
    ev = data["full_report_evidence_id"]
    q = ctx.invoke("evidence_query", {"evidence_id": ev, "list_key": "mods", "offset": 0, "limit": 5})
    assert q["ok"] is True and q["data"]["total_rows"] == 200
    q2 = ctx.invoke(
        "evidence_query",
        {"evidence_id": ev, "list_key": "hash_collision_rows", "offset": 0, "limit": 3, "fields": ["hash", "files"]},
    )
    assert q2["ok"] is True and q2["data"]["total_rows"] == 150


def test_incremental_large_colliding_library_stays_within_budget(tmp_path: Path) -> None:
    mods = _colliding_library(tmp_path)
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_big_inc")
    for _ in range(2):  # first run audits, second skips
        res = ctx.invoke("mod_batch_audit", {"mods_root": str(mods), "game_id": "zzmi", "incremental": True})
        assert res["ok"] is True and res["truncated"] is False
        data = res["data"]
        assert len(json.dumps(data, ensure_ascii=False).encode("utf-8")) <= 16 * 1024
        assert data["mods_total"] == 200 and "duplicate_copies" in data
        assert data["hash_collision_count"] == 150 and data["hash_collisions_truncated"] is True


def test_compact_ranks_collisions_by_severity_then_mod_count() -> None:
    from modfix_mcp.verified_ledger import rank_collision_hashes

    coll = {
        "aaaa0001": {"files": ["a", "b"], "severity": "ignore", "mod_count": 9},
        "aaaa0002": {"files": ["a", "b"], "severity": "medium", "mod_count": 2},
        "aaaa0003": {"files": ["a", "b", "c"], "severity": "medium", "mod_count": 3},
        "aaaa0004": {"files": ["a", "b", "c", "d"]},  # unclassified -> by file count
    }
    assert rank_collision_hashes(coll) == ["aaaa0003", "aaaa0002", "aaaa0004", "aaaa0001"]

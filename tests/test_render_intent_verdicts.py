"""Intent-aware render verification: the verdict depends on what the fix was supposed to do.

Regression target: auto preview used the pre-fix snapshot as the reference and only passed when the
post-fix render looked unchanged, which is backwards for fixes meant to change appearance.
"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest
from modfix_mcp.render_judgment import FIX_INTENTS, resolve_fix_intent
from modfix_mcp.server import ModfixContext

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * width
    idat = zlib.compress(row * height)
    return (
        b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    )


def _cube(spike: bool = False) -> tuple[bytes, bytes]:
    s = 0.5
    verts = [(-s, -s, -s), (s, -s, -s), (s, s, -s), (-s, s, -s),
             (-s, -s, s), (s, -s, s), (s, s, s), (-s, s, s)]  # fmt: skip
    if spike:
        verts[0] = (-s * 12.0, -s * 12.0, -s * 12.0)
    pos = b"".join(struct.pack("<fff", *v) + b"\x00" * 28 for v in verts)
    tris = [(4, 5, 6), (4, 6, 7), (1, 0, 3), (1, 3, 2), (5, 1, 2), (5, 2, 6),
            (0, 4, 7), (0, 7, 3), (7, 6, 2), (7, 2, 3), (0, 1, 5), (0, 5, 4)]  # fmt: skip
    ib = b"".join(struct.pack("<III", *t) for t in tris)
    return pos, ib


def _images(tmp: Path, name: str, rgb: tuple[int, int, int], n: int = 2) -> list[str]:
    out = []
    for i in range(n):
        p = tmp / f"{name}_{i}.png"
        p.write_bytes(_png(8, 8, rgb))
        out.append(str(p))
    return out


def _visual(ctx: ModfixContext, **kw: object) -> dict:
    res = ctx.invoke("verify_visual_offline", {"tx_id": "tx-x", "prefer_flip_cli": False, **kw})
    assert res["ok"] is True, res
    return res["data"]


def _fake_tx(state_root: Path, tx_id: str, mod_root: Path, snapshot: dict[str, bytes]) -> None:
    """Write a minimal tx ledger entry whose snapshot holds the given pre-fix files."""
    snap = state_root / "snapshots" / tx_id
    for rel, data in snapshot.items():
        (snap / rel).parent.mkdir(parents=True, exist_ok=True)
        (snap / rel).write_bytes(data)
    snap.mkdir(parents=True, exist_ok=True)
    state_root.mkdir(parents=True, exist_ok=True)
    ledger = state_root / "tx_ledger.json"
    entries = json.loads(ledger.read_text(encoding="utf-8")) if ledger.exists() else []
    entries.append({"tx_id": tx_id, "snapshot_dir": str(snap), "mod_root": str(mod_root.resolve())})
    ledger.write_text(json.dumps(entries), encoding="utf-8")


GREY = (120, 120, 120)
WHITE = (250, 250, 250)

# ---------------------------------------------------------------------------
# intent resolution
# ---------------------------------------------------------------------------


def test_resolve_fix_intent_explicit_inferred_missing_and_invalid() -> None:
    assert FIX_INTENTS == ("restore_to_reference", "expected_change", "no_visual_change")
    assert resolve_fix_intent("expected_change", has_reference=False, has_baseline=True) == (
        "expected_change",
        "explicit",
    )
    # A target with no baseline can only mean "should look like this".
    assert resolve_fix_intent(None, has_reference=True, has_baseline=False) == (
        "restore_to_reference",
        "inferred",
    )
    # A pre-fix baseline alone is ambiguous: never guess.
    assert resolve_fix_intent(None, has_reference=False, has_baseline=True) == (None, "missing")
    with pytest.raises(ValueError):
        resolve_fix_intent("looks_fine", has_reference=True, has_baseline=False)


# ---------------------------------------------------------------------------
# verify_visual_offline
# ---------------------------------------------------------------------------


def test_expected_change_against_baseline_only_is_inconclusive_not_pass(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    data = _visual(
        ctx,
        fix_intent="expected_change",
        baseline_images=_images(tmp_path, "before", GREY),
        candidate_images=_images(tmp_path, "after", WHITE),
    )
    assert data["render_outcome"] == "inconclusive"
    assert data["status"] == "change_detected_unconfirmed"
    assert data["render_verified"] is False
    assert all(v["changed_from_baseline"] for v in data["views"])


def test_expected_change_with_no_visible_change_fails(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    data = _visual(
        ctx,
        fix_intent="expected_change",
        baseline_images=_images(tmp_path, "before", GREY),
        candidate_images=_images(tmp_path, "after", GREY),
    )
    assert data["render_outcome"] == "fail"
    assert data["status"] == "expected_change_not_observed"
    assert data["render_verified"] is False


def test_expected_change_confirmed_by_target_reference_passes(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    data = _visual(
        ctx,
        fix_intent="expected_change",
        reference_images=_images(tmp_path, "target", WHITE),
        baseline_images=_images(tmp_path, "before", GREY),
        candidate_images=_images(tmp_path, "after", WHITE),
    )
    assert data["render_outcome"] == "pass"
    assert data["status"] == "verified"
    assert data["render_verified"] is True
    assert data["verdict"]["changed_views"] == 2

    wrong = _visual(
        ctx,
        fix_intent="expected_change",
        reference_images=_images(tmp_path, "target", WHITE),
        baseline_images=_images(tmp_path, "before", GREY),
        candidate_images=_images(tmp_path, "wrong", (10, 10, 10)),
    )
    assert wrong["render_outcome"] == "fail"
    assert wrong["status"] == "visual_regression_failed"


def test_no_visual_change_passes_when_unchanged_and_fails_when_changed(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    before = _images(tmp_path, "before", GREY)
    same = _visual(
        ctx,
        fix_intent="no_visual_change",
        baseline_images=before,
        candidate_images=_images(tmp_path, "same", GREY),
    )
    assert same["render_outcome"] == "pass"
    assert same["render_verified"] is True

    changed = _visual(
        ctx,
        fix_intent="no_visual_change",
        baseline_images=before,
        candidate_images=_images(tmp_path, "changed", WHITE),
    )
    assert changed["render_outcome"] == "fail"
    assert changed["status"] == "unexpected_visual_change"
    assert changed["render_verified"] is False


def test_baseline_never_stands_in_for_the_target(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    before = _images(tmp_path, "before", GREY)

    restore = _visual(
        ctx,
        fix_intent="restore_to_reference",
        baseline_images=before,
        candidate_images=_images(tmp_path, "after", GREY),
    )
    assert restore["render_outcome"] == "inconclusive"
    assert restore["status"] == "target_reference_missing"
    assert restore["render_verified"] is False

    no_intent = _visual(
        ctx, baseline_images=before, candidate_images=_images(tmp_path, "after2", GREY)
    )
    assert no_intent["render_outcome"] == "inconclusive"
    assert no_intent["status"] == "fix_intent_required"
    assert no_intent["render_verified"] is False


def test_comparison_errors_and_bad_intent_never_pass(tmp_path: Path) -> None:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    small = tmp_path / "small.png"
    small.write_bytes(_png(2, 2, GREY))
    dim = _visual(
        ctx,
        fix_intent="no_visual_change",
        baseline_images=[_images(tmp_path, "before", GREY, n=1)[0]],
        candidate_images=[str(small)],
    )
    assert dim["render_outcome"] == "inconclusive"
    assert dim["status"] == "comparison_error"
    assert dim["views"][0]["reason"] == "dimension_mismatch"

    bad = ctx.invoke(
        "verify_visual_offline",
        {
            "tx_id": "tx-x",
            "prefer_flip_cli": False,
            "fix_intent": "whatever",
            "reference_images": [str(small)],
            "candidate_images": [str(small)],
        },
    )
    assert bad["ok"] is False

    vlm = _visual(
        ctx,
        fix_intent="expected_change",
        reference_images=_images(tmp_path, "t", WHITE),
        baseline_images=_images(tmp_path, "b", GREY),
        candidate_images=_images(tmp_path, "c", WHITE),
        vlm_defect_notes=["texture seam on the collar"],
    )
    assert vlm["render_outcome"] == "fail"
    assert vlm["status"] == "vlm_defects_reported"


# ---------------------------------------------------------------------------
# verify_render_preview (end-to-end with a tx snapshot)
# ---------------------------------------------------------------------------


def _mod_with_fixed_mesh(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Mod whose Position.buf was repaired by tx 'tx_fix' (snapshot holds the spiked pre-fix mesh)."""
    state = tmp_path / ".modfix"
    mod = tmp_path / "Mod"
    mod.mkdir()
    good_pos, ib = _cube()
    bad_pos, _ = _cube(spike=True)
    (mod / "BodyPosition.buf").write_bytes(good_pos)
    (mod / "Body.ib").write_bytes(ib)
    _fake_tx(state, "tx_fix", mod, {"BodyPosition.buf": bad_pos})
    target = tmp_path / "target_pos.buf"
    target.write_bytes(good_pos)
    return state, mod, target, tmp_path / "unused"


def _preview(ctx: ModfixContext, mod: Path, **kw: object) -> dict:
    res = ctx.invoke(
        "verify_render_preview",
        {
            "position_buf": str(mod / "BodyPosition.buf"),
            "index_buf": str(mod / "Body.ib"),
            "width": 48,
            "height": 48,
            **kw,
        },
    )
    assert res["ok"] is True, res
    return res["data"]


def test_preview_tx_snapshot_is_baseline_not_reference(tmp_path: Path) -> None:
    state, mod, target, _ = _mod_with_fixed_mesh(tmp_path)
    ctx = ModfixContext(state_root=state, session_id="s_intent")

    # No intent: the old code compared against the broken pre-fix mesh and failed a good fix.
    no_intent = _preview(ctx, mod, tx_id="tx_fix")
    assert no_intent["baseline_source"] == "tx_snapshot"
    assert no_intent["render_outcome"] == "inconclusive"
    assert no_intent["status"] == "fix_intent_required"
    assert no_intent["render_verified"] is False

    # Appearance-changing fix without a target: change seen, correctness not provable.
    changed = _preview(ctx, mod, tx_id="tx_fix", fix_intent="expected_change")
    assert changed["render_outcome"] == "inconclusive"
    assert changed["status"] == "change_detected_unconfirmed"
    assert changed["render_verified"] is False

    # Same fix with a known-good target: pass.
    confirmed = _preview(
        ctx, mod, tx_id="tx_fix", fix_intent="expected_change", reference_position_buf=str(target)
    )
    assert confirmed["render_outcome"] == "pass"
    assert confirmed["render_verified"] is True

    # Declaring "no visual impact" for a fix that changed the mesh must fail.
    wrong_claim = _preview(ctx, mod, tx_id="tx_fix", fix_intent="no_visual_change")
    assert wrong_claim["render_outcome"] == "fail"
    assert wrong_claim["status"] == "unexpected_visual_change"


def test_preview_untouched_buffers_cannot_observe_the_fix(tmp_path: Path) -> None:
    state = tmp_path / ".modfix"
    mod = tmp_path / "Mod"
    mod.mkdir()
    pos, ib = _cube()
    (mod / "BodyPosition.buf").write_bytes(pos)
    (mod / "Body.ib").write_bytes(ib)
    # INI-only tx: the snapshot holds the INI, not the buffers.
    _fake_tx(state, "tx_ini", mod, {"mod.ini": b"[TextureOverrideBody]\nhash = 1\n"})
    ctx = ModfixContext(state_root=state, session_id="s_ini")

    for intent in ("expected_change", "no_visual_change"):
        data = _preview(ctx, mod, tx_id="tx_ini", fix_intent=intent)
        assert data["baseline_source"] == "tx_untouched"
        assert data["render_outcome"] == "inconclusive"
        assert data["status"] == "baseline_identical_to_candidate"
        assert data["render_verified"] is False


def test_preview_unhealthy_candidate_geometry_always_fails(tmp_path: Path) -> None:
    state, mod, target, _ = _mod_with_fixed_mesh(tmp_path)
    nan_pos = bytearray((mod / "BodyPosition.buf").read_bytes())
    nan_pos[0:4] = struct.pack("<f", float("nan"))
    (mod / "BodyPosition.buf").write_bytes(bytes(nan_pos))
    ctx = ModfixContext(state_root=state, session_id="s_nan")
    data = _preview(
        ctx, mod, tx_id="tx_fix", fix_intent="expected_change", reference_position_buf=str(target)
    )
    assert data["render_outcome"] == "fail"
    assert data["status"] == "candidate_geometry_unhealthy"
    assert data["render_verified"] is False

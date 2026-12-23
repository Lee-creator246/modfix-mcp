"""Tests for old->new hash migration candidates (snapshot -> propose -> promote -> catalog lookup).

All hashes below are synthetic fixture values (a000…/d000… etc.), not real game hashes.
"""

from __future__ import annotations

import json
import math
import struct
from pathlib import Path

import pytest
from modfix_mcp.hash_migration import (
    CANDIDATES_KIND,
    _guess_index_stride,
    _parse_txt_header,
    build_resource_snapshot,
    collect_referenced_hashes,
    parse_dump_filename,
    promote_migration_candidates,
    propose_hash_migrations,
)
from modfix_mcp.server import ModfixContext

_SHADERS = "vs=11111111-ps=22222222"
_VB_LAYOUT = (
    "element[0]:\n  SemanticName: POSITION\n  SemanticIndex: 0\n  Format: R32G32B32_FLOAT\n"
    "  InputSlot: 0\n  AlignedByteOffset: 0\n"
    "element[1]:\n  SemanticName: NORMAL\n  SemanticIndex: 0\n  Format: R32G32B32_FLOAT\n"
    "  InputSlot: 0\n  AlignedByteOffset: 12\n"
    "element[2]:\n  SemanticName: TANGENT\n  SemanticIndex: 0\n  Format: R32G32B32A32_FLOAT\n"
    "  InputSlot: 0\n  AlignedByteOffset: 24\n"
)


def _dds_bc7(seed: int, size: int = 64) -> bytes:
    hdr = bytearray(148)
    hdr[0:4] = b"DDS "
    struct.pack_into("<I", hdr, 4, 124)
    struct.pack_into("<II", hdr, 12, size, size)
    struct.pack_into("<I", hdr, 28, 1)
    struct.pack_into("<I", hdr, 80, 0x4)
    hdr[84:88] = b"DX10"
    struct.pack_into("<I", hdr, 128, 98)  # BC7_UNORM
    payload = bytes((seed + i * 31) % 256 for i in range((size // 4) * (size // 4) * 16))
    return bytes(hdr) + payload


def _positions(count: int, scale: tuple[float, float, float]) -> bytes:
    out = bytearray()
    golden = math.pi * (3.0 - math.sqrt(5.0))
    for i in range(count):
        y = 1.0 - 2.0 * (i + 0.5) / count
        r = math.sqrt(max(0.0, 1.0 - y * y))
        x, z = math.cos(golden * i) * r, math.sin(golden * i) * r
        out += struct.pack("<fff", x * scale[0], y * scale[1], z * scale[2]) + b"\x00" * 28
    return bytes(out)


def _write_mesh(
    root: Path,
    *,
    draw_start: int,
    ib: str,
    vb: str,
    textures: dict[str, tuple[str, bytes]],
    parts: list[tuple[int, int]],
    vertex_range: int,
    index_seed: int,
    vb_bytes: bytes,
) -> None:
    total = max(fi + c for fi, c in parts)
    idx = struct.pack(f"<{total}H", *[(i * index_seed) % vertex_range for i in range(total)])
    vcount = len(vb_bytes) // 40
    for n, (fi, cnt) in enumerate(parts):
        d = f"{draw_start + n:06d}"
        (root / f"{d}-ib={ib}-{_SHADERS}.txt").write_text(
            f"byte offset: 0\nfirst index: {fi}\nindex count: {cnt}\n"
            "topology: trianglelist\nformat: DXGI_FORMAT_R16_UINT\n\n0 1 2\n",
            encoding="utf-8",
        )
        (root / f"{d}-ib={ib}-{_SHADERS}.buf").write_bytes(idx)
        (root / f"{d}-vb0={vb}-{_SHADERS}.txt").write_text(
            f"stride: 40\nfirst vertex: 0\nvertex count: {vcount}\ntopology: trianglelist\n"
            + _VB_LAYOUT
            + "\nvb0[0]+000 POSITION: 0, 0, 0\n",
            encoding="utf-8",
        )
        (root / f"{d}-vb0={vb}-{_SHADERS}.buf").write_bytes(vb_bytes)
        for slot, (th, data) in textures.items():
            (root / f"{d}-{slot}={th}-{_SHADERS}.dds").write_bytes(data)


def _make_dumps(tmp_path: Path) -> tuple[Path, Path]:
    old = tmp_path / "FA_old"
    new = tmp_path / "FA_new"
    old.mkdir()
    new.mkdir()
    # Body: 3 sub-mesh parts, grows slightly in the new version.
    _write_mesh(
        old,
        draw_start=10,
        ib="a0000001",
        vb="b0000001",
        textures={"ps-t0": ("c0000001", _dds_bc7(1)), "ps-t1": ("c0000009", _dds_bc7(9))},
        parts=[(0, 600), (600, 300), (900, 300)],
        vertex_range=400,
        index_seed=1,
        vb_bytes=_positions(400, (1.0, 2.0, 0.5)),
    )
    _write_mesh(
        new,
        draw_start=20,
        ib="d0000001",
        vb="e0000001",
        # ps-t1 keeps identical bytes under a new hash -> "exact".
        textures={"ps-t0": ("f0000001", _dds_bc7(101)), "ps-t1": ("f0000009", _dds_bc7(9))},
        parts=[(0, 620), (620, 300), (920, 300)],
        vertex_range=410,
        index_seed=1,
        vb_bytes=_positions(410, (1.0, 2.0, 0.5)),
    )
    # Face: same counts as before, different content; same texture format/size as body ps-t0.
    _write_mesh(
        old,
        draw_start=30,
        ib="a0000002",
        vb="b0000002",
        textures={"ps-t0": ("c0000002", _dds_bc7(2))},
        parts=[(0, 240)],
        vertex_range=80,
        index_seed=1,
        vb_bytes=_positions(80, (1.0, 1.0, 1.0)),
    )
    _write_mesh(
        new,
        draw_start=40,
        ib="d0000002",
        vb="e0000002",
        textures={"ps-t0": ("f0000002", _dds_bc7(102))},
        parts=[(0, 240)],
        vertex_range=80,
        index_seed=7,
        vb_bytes=_positions(80, (1.0, 1.0, 1.0)),
    )
    # Weapon: unchanged across versions (same hash on both sides).
    for root, start in ((old, 50), (new, 60)):
        _write_mesh(
            root,
            draw_start=start,
            ib="a0000003",
            vb="b0000003",
            textures={},
            parts=[(0, 96)],
            vertex_range=40,
            index_seed=3,
            vb_bytes=_positions(40, (0.2, 0.2, 3.0)),
        )
    return old, new


def _by_old(doc: dict) -> dict[str, dict]:
    return {c["old_hash"]: c for c in doc["candidates"]}


def test_parse_dump_filename_splits_own_slot_and_shader_context() -> None:
    meta = parse_dump_filename("000123-ps-t0=c0000001-vs=11111111-ps=22222222.dds")
    assert meta == {
        "draw_id": "000123",
        "slot": "ps-t0",
        "hash": "c0000001",
        "shaders": {"vs": "11111111", "ps": "22222222"},
        "ext": ".dds",
    }
    assert parse_dump_filename("000001-ib=A0000001-vs=11111111.txt")["slot"] == "ib"
    assert parse_dump_filename("log.txt") is None


def test_snapshot_fingerprints_buffers_textures_and_draw_context(tmp_path: Path) -> None:
    old, _ = _make_dumps(tmp_path)
    snap = build_resource_snapshot(old, game_id="GIMI", game_version="1.0")
    assert snap["kind"] == "resource_snapshot"
    assert snap["game_id"] == "gimi"
    assert snap["resource_counts"] == {"ib": 3, "texture": 3, "vb": 3}
    body = snap["resources"]["a0000001"]
    assert body["ib"]["index_count"] == 1200
    assert body["ib"]["vertex_range"] == 400
    assert body["ib"]["parts"] == [[0, 600], [600, 300], [900, 300]]
    vb = snap["resources"]["b0000001"]["vb"]
    assert vb["stride"] == 40 and vb["vertex_count"] == 400
    assert vb["layout"][0] == "POSITION0:R32G32B32_FLOAT"
    assert "geometry" in vb
    tex = snap["resources"]["c0000001"]
    assert tex["texture"]["format"] == "BC7_UNORM"
    assert ["a0000001", "ps-t0"] in tex["contexts"]
    # Snapshot must be JSON-serializable (no raw bytes or sets leak out).
    json.dumps(snap)


def test_propose_matches_by_layout_and_context_and_reports_unchanged(tmp_path: Path) -> None:
    old, new = _make_dumps(tmp_path)
    doc = propose_hash_migrations(old, new, game_id="gimi", from_version="1.0", to_version="1.1")
    assert doc["kind"] == CANDIDATES_KIND
    cands = _by_old(doc)

    assert cands["a0000001"]["new_hash"] == "d0000001"
    assert cands["a0000001"]["tier"] == "high"
    assert cands["a0000002"]["new_hash"] == "d0000002"
    assert cands["b0000001"]["new_hash"] == "e0000001"
    assert cands["b0000002"]["new_hash"] == "e0000002"
    # Same format/size textures are told apart only by draw context.
    assert cands["c0000001"]["new_hash"] == "f0000001"
    assert cands["c0000002"]["new_hash"] == "f0000002"
    assert cands["c0000001"]["evidence"]["draw_context"] == 1.0
    assert not cands["c0000001"]["ambiguous"]
    # Identical bytes under a new hash.
    assert cands["c0000009"]["new_hash"] == "f0000009"
    assert cands["c0000009"]["tier"] == "exact"
    assert cands["c0000009"]["confidence"] == 1.0
    # Unchanged resources are never remapped.
    assert {"a0000003", "b0000003"} <= set(doc["unchanged"])
    assert "a0000003" not in cands
    # Sub-mesh part map for match_first_index updates.
    assert cands["a0000001"]["part_map"][1] == {
        "old_first_index": 600,
        "new_first_index": 620,
        "old_index_count": 300,
        "new_index_count": 300,
    }
    assert doc["summary"]["unmatched_old_count"] == 0
    json.dumps(doc)


def test_textures_without_context_are_capped_and_flagged_ambiguous(tmp_path: Path) -> None:
    old, new = _make_dumps(tmp_path)
    old_snap = build_resource_snapshot(old)
    new_snap = build_resource_snapshot(new)
    for snap in (old_snap, new_snap):
        for rec in snap["resources"].values():
            rec.pop("contexts", None)
    doc = propose_hash_migrations(old_snap, new_snap)
    cands = _by_old(doc)
    for h in ("c0000001", "c0000002"):
        assert cands[h]["ambiguous"] is True
        assert cands[h]["tier"] != "high"
        assert cands[h]["evidence"].get("capped_no_context") is True


def test_focus_report_from_mod_ini(tmp_path: Path) -> None:
    old, new = _make_dumps(tmp_path)
    mod = tmp_path / "Mods" / "BodyMod"
    mod.mkdir(parents=True)
    (mod / "mod.ini").write_text(
        "[TextureOverrideBody]\nhash = a0000001\nmatch_first_index = 600\n"
        "[TextureOverrideWeapon]\nhash = a0000003\n"
        "[TextureOverrideGhost]\nhash = 99990000\n",
        encoding="utf-8",
    )
    # GBK-encoded INI with Chinese comment must not crash collection.
    (mod / "extra.ini").write_bytes(
        "; 中文注释\n[TextureOverrideFace]\nhash = a0000002\n".encode("gbk")
    )
    refs = collect_referenced_hashes(mod)
    assert set(refs) == {"a0000001", "a0000002", "a0000003", "99990000"}

    doc = propose_hash_migrations(old, new, focus_hashes=list(refs))
    items = {i["hash"]: i for i in doc["focus_report"]["items"]}
    assert items["a0000001"]["status"] == "candidate"
    assert items["a0000001"]["new_hash"] == "d0000001"
    assert items["a0000003"]["status"] == "unchanged"
    assert items["99990000"]["status"] == "not_in_old_snapshot"


def test_promote_filters_by_confidence_review_lists_and_feeds_lookup(tmp_path: Path) -> None:
    old, new = _make_dumps(tmp_path)
    doc = propose_hash_migrations(old, new, game_id="gimi", from_version="1.0", to_version="1.1")
    # Make one candidate weak and one ambiguous to exercise filtering.
    for c in doc["candidates"]:
        if c["old_hash"] == "b0000002":
            c["confidence"], c["tier"] = 0.5, "low"
        if c["old_hash"] == "c0000002":
            c["ambiguous"] = True

    cat = promote_migration_candidates(doc, reject=["a0000002"])
    assert cat["migrations"]["a0000001"] == "d0000001"
    assert cat["migrations"]["c0000009"] == "f0000009"
    assert "a0000002" not in cat["migrations"]  # rejected
    assert "b0000002" not in cat["migrations"]  # below threshold
    assert "c0000002" not in cat["migrations"]  # ambiguous
    meta = cat["migration_meta"]["a0000001"]
    assert meta["source"] == "auto_candidate" and meta["reviewed"] is False
    assert meta["part_map"][0]["old_first_index"] == 0

    reviewed = promote_migration_candidates(doc, accept=["b0000002", "c0000002"])
    assert reviewed["migrations"]["b0000002"] == "e0000002"
    assert reviewed["migration_meta"]["c0000002"]["reviewed"] is True

    with pytest.raises(ValueError):
        promote_migration_candidates(doc, accept=["a0000001"], reject=["a0000001"])
    with pytest.raises(ValueError):
        promote_migration_candidates({"kind": "resource_snapshot"})

    # Promoted catalog resolves through the normal loader; raw candidates do not.
    promoted_path = tmp_path / "gimi_migrations_1.0_to_1.1.json"
    promoted_path.write_text(json.dumps(cat), encoding="utf-8")
    cand_path = tmp_path / "gimi_candidates.json"
    cand_path.write_text(json.dumps(doc), encoding="utf-8")
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_mig")
    hit = ctx.invoke(
        "hash_lookup_catalog",
        {"game_id": "gimi", "hashes": ["a0000001"], "catalog_path": str(promoted_path)},
    )
    assert hit["data"]["matches"][0]["status"] == "outdated"
    assert hit["data"]["matches"][0]["new_hash"] == "d0000001"
    miss = ctx.invoke(
        "hash_lookup_catalog",
        {"game_id": "gimi", "hashes": ["a0000001"], "catalog_path": str(cand_path)},
    )
    assert miss["data"]["matches"][0]["status"] == "unknown"


def test_mcp_tools_snapshot_propose_promote_roundtrip(tmp_path: Path) -> None:
    old, new = _make_dumps(tmp_path)
    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_mig_tools")

    # The dump-migration tools live in the on-demand F4 (dump) family.
    blocked = ctx.invoke("catalog_snapshot_resources", {"dump_dir": str(old), "game_id": "gimi"})
    assert blocked["ok"] is False
    assert "disabled" in blocked["error"].lower()
    ctx.registry.scope(enable_families=["dump"])

    snap = ctx.invoke(
        "catalog_snapshot_resources",
        {"dump_dir": str(old), "game_id": "gimi", "game_version": "1.0", "anonymize": True},
    )
    assert snap["ok"] is True
    snap_path = Path(snap["data"]["staged_snapshot_path"])
    assert snap_path.is_file()
    assert json.loads(snap_path.read_text(encoding="utf-8"))["provenance"]["source_dir"] == (
        "<redacted>"
    )

    prop = ctx.invoke(
        "catalog_propose_migrations",
        {
            "old_source": str(snap_path),  # reuse the pre-update snapshot
            "new_source": str(new),
            "game_id": "gimi",
            "to_version": "1.1",
        },
    )
    assert prop["ok"] is True
    cand_path = prop["data"]["staged_candidates_path"]
    assert Path(cand_path).name == "gimi_migration_candidates_1.0_to_1.1.json"

    promo = ctx.invoke("catalog_promote_migrations", {"candidates_path": cand_path})
    assert promo["ok"] is True
    assert promo["data"]["migrations"]["a0000001"] == "d0000001"
    assert Path(promo["data"]["staged_catalog_path"]).name == "gimi_migrations_1.0_to_1.1.json"
    # Nothing was written into the dump folders.
    assert not any(p.suffix == ".json" for p in old.iterdir())


def test_collect_referenced_hashes_reads_even_length_gbk_ini(tmp_path: Path) -> None:
    # Without a BOM, Python's utf-16 codec decodes any even-length byte string without error,
    # so a hand-rolled utf-8-sig/utf-16/gb18030 loop turned even-length GBK files into garbage.
    text = "; 中文注释\n[TextureOverrideBody]\nhash = a0000001\n"
    raw = text.encode("gbk")
    if len(raw) % 2:
        raw = ("; 中文注释 \n[TextureOverrideBody]\nhash = a0000001\n").encode("gbk")
    assert len(raw) % 2 == 0
    (tmp_path / "mod.ini").write_bytes(raw)
    refs = collect_referenced_hashes(tmp_path)
    assert refs == {"a0000001": ["TextureOverrideBody"]}


def test_guess_index_stride_small_r16_buffer_is_not_read_as_r32() -> None:
    # 200-vertex R16_UINT buffer: every u16 pair packs into a u32 below 2^24, which used to be
    # misread as R32_UINT (index count halved, vertex range wrong).
    idx = [(i * 7) % 200 for i in range(600)]
    assert _guess_index_stride(struct.pack(f"<{len(idx)}H", *idx)) == 2
    # Real R32 buffers still detected: small mesh (high halves all zero) and a >65536-vertex mesh.
    assert _guess_index_stride(struct.pack("<6I", 0, 1, 2, 2, 1, 3)) == 4
    big = [(i * 7919) % 70000 for i in range(600)]
    assert _guess_index_stride(struct.pack(f"<{len(big)}I", *big)) == 4
    # Odd number of u16 values can only be R16.
    assert _guess_index_stride(struct.pack("<3H", 0, 1, 2)) == 2


def test_snapshot_small_r16_ib_without_txt_header(tmp_path: Path) -> None:
    idx = [(i * 7) % 200 for i in range(600)]
    (tmp_path / f"000001-ib=a0000001-{_SHADERS}.buf").write_bytes(
        struct.pack(f"<{len(idx)}H", *idx)
    )
    ib = build_resource_snapshot(tmp_path)["resources"]["a0000001"]["ib"]
    assert ib["index_stride"] == 2
    assert ib["index_count"] == 600
    assert ib["vertex_range"] == 200


def test_focus_only_keeps_ib_anchors_for_draw_context(tmp_path: Path) -> None:
    # A texture-only Mod focuses on texture hashes; the IBs those textures are drawn with must
    # still be matched, otherwise the draw-context anchor vanishes and confidence collapses.
    old, new = _make_dumps(tmp_path)
    full = _by_old(propose_hash_migrations(old, new, focus_hashes=["c0000001"]))["c0000001"]
    doc = propose_hash_migrations(old, new, focus_hashes=["c0000001"], focus_only=True)
    focused = _by_old(doc)
    assert set(focused) == {"c0000001"}  # output stays restricted to the focus
    c = focused["c0000001"]
    assert c["new_hash"] == "f0000001"
    assert c["evidence"]["draw_context"] == 1.0
    assert (c["confidence"], c["tier"]) == (full["confidence"], full["tier"])
    assert c["tier"] == "high"
    assert doc["unmatched_old"] == []
    assert doc["summary"]["candidate_count"] == 1


def test_identical_bytes_with_several_new_targets_uses_context_and_is_not_auto_promoted(
    tmp_path: Path,
) -> None:
    # Placeholder textures (flat black/white/normal) often share identical bytes. Here the new
    # version binds the same bytes under two hashes; the alphabetically first one (f0000000) is
    # drawn with the face, the right one (f0000009) with the body like the old c0000009.
    old, new = _make_dumps(tmp_path)
    (new / f"000040-ps-t1=f0000000-{_SHADERS}.dds").write_bytes(_dds_bc7(9))
    doc = propose_hash_migrations(old, new)
    c = _by_old(doc)["c0000009"]
    assert c["new_hash"] == "f0000009"  # picked by draw context, not by alphabetical order
    assert c["tier"] != "exact"
    assert c["ambiguous"] is True
    assert c["evidence"]["content_crc32c"] == "identical_shared"
    assert c["evidence"]["identical_new_targets"] == 2
    assert c["evidence"]["draw_context"] == 1.0
    cat = promote_migration_candidates(doc)
    assert "c0000009" not in cat["migrations"]
    assert {"old_hash": "c0000009", "reason": "ambiguous"} in cat["provenance"]["skipped"]
    # A human review can still accept it.
    assert promote_migration_candidates(doc, accept=["c0000009"])["migrations"]["c0000009"] == (
        "f0000009"
    )


def test_identical_bytes_without_context_is_ambiguous(tmp_path: Path) -> None:
    old, new = _make_dumps(tmp_path)
    (new / f"000040-ps-t1=f0000000-{_SHADERS}.dds").write_bytes(_dds_bc7(9))
    old_snap, new_snap = build_resource_snapshot(old), build_resource_snapshot(new)
    for snap in (old_snap, new_snap):
        for rec in snap["resources"].values():
            rec.pop("contexts", None)
    c = _by_old(propose_hash_migrations(old_snap, new_snap))["c0000009"]
    assert c["ambiguous"] is True
    assert c["tier"] != "exact" and c["confidence"] < 0.85


def test_txt_header_is_streamed_and_stops_at_first_data_row() -> None:
    # VB .txt files run to 10-100 MB; only the header may be read.
    def lines():
        yield "stride: 40\n"
        yield "vertex count: 3\n"
        yield from _VB_LAYOUT.splitlines()
        yield "vb0[0]+000 POSITION: 0, 0, 0\n"
        raise AssertionError("read past the header")

    hdr = _parse_txt_header(lines())
    assert hdr["stride"] == 40 and hdr["vertex count"] == 3
    assert hdr["elements"][0]["semanticname"] == "POSITION"
    # A header-less file is cut off after a bounded number of lines.
    hdr = _parse_txt_header(f"junk line {i}" for i in range(10**7))
    assert hdr == {}


def test_geometry_signature_without_layout_only_for_vb0(tmp_path: Path) -> None:
    # Without a .txt layout, only vb0 is assumed to start with float3 positions; vb1 (UVs) and
    # vb2 (blend indices/weights) would otherwise yield a noisy "geometry" feature.
    data = _positions(64, (1.0, 2.0, 0.5))
    for slot, h in (("vb0", "b0000001"), ("vb1", "b0000002"), ("vb2", "b0000003")):
        (tmp_path / f"000001-{slot}={h}-{_SHADERS}.txt").write_text("stride: 40\n", "utf-8")
        (tmp_path / f"000001-{slot}={h}-{_SHADERS}.buf").write_bytes(data)
    res = build_resource_snapshot(tmp_path)["resources"]
    assert "geometry" in res["b0000001"]["vb"]
    assert "geometry" not in res["b0000002"]["vb"]
    assert "geometry" not in res["b0000003"]["vb"]


def _cand(old: str, new: str) -> dict:
    return {
        "old_hash": old,
        "new_hash": new,
        "resource_kind": "texture",
        "confidence": 0.95,
        "tier": "high",
        "ambiguous": False,
    }


def test_promote_blocks_intra_step_chains() -> None:
    doc = {
        "kind": CANDIDATES_KIND,
        "candidates": [
            _cand("a0000001", "a0000002"),  # target is itself migrated in the same step
            _cand("a0000002", "a0000003"),
            _cand("b0000001", "b0000002"),  # 2-cycle: both ends blocked
            _cand("b0000002", "b0000001"),
            _cand("c0000001", "c0000002"),
        ],
    }
    cat = promote_migration_candidates(doc)
    assert cat["migrations"] == {"a0000002": "a0000003", "c0000001": "c0000002"}
    assert set(cat["migration_meta"]) == set(cat["migrations"])
    assert cat["provenance"]["intra_step_chains"] == ["a0000001", "b0000001", "b0000002"]
    skipped = {s["old_hash"]: s["reason"] for s in cat["provenance"]["skipped"]}
    assert skipped["a0000001"] == "intra_step_chain"
    assert skipped["b0000002"] == "intra_step_chain"

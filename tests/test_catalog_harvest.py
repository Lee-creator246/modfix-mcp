"""TDD tests for harvesting verified Mod/game baselines into declarative JSON catalogs and verified lookup."""

from __future__ import annotations

import json
import struct
from pathlib import Path

from modfix_mcp.server import ModfixContext


def _make_dx10_dds(dxgi_format: int = 99) -> bytes:
    hdr = bytearray(148)
    hdr[0:4] = b"DDS "
    struct.pack_into("<I", hdr, 4, 124)
    struct.pack_into("<II", hdr, 12, 4, 4)
    struct.pack_into("<I", hdr, 28, 1)
    struct.pack_into("<I", hdr, 80, 0x4)
    hdr[84:88] = b"DX10"
    struct.pack_into("<I", hdr, 128, dxgi_format)
    return bytes(hdr) + b"\x12\x34\x56\x78" * 4


def test_catalog_harvest_verified_extracts_hashes_assets_and_feeds_orchestrator(
    tmp_path: Path,
) -> None:
    # Build a folder of verified working GIMI mods (+ a DISABLED and DRM folder that must be excluded)
    verified_root = tmp_path / "VerifiedGimiMods"
    good_mod = verified_root / "VerifiedFurina"
    good_mod.mkdir(parents=True)
    (good_mod / "mod.ini").write_text(
        "[TextureOverrideFurinaBody]\n"
        "hash = aabb1122\n"
        "match_first_index = 0\n"
        "ps-t0 = ResourceNormal\n"
        "ps-t1 = ResourceDiffuse\n"
        "run = CommandList\\global\\ORFix\\ORFix\n"
        "; hash = ffffffff\n"
        "[ShaderRegexSkip.Pattern]\n"
        "hash = eeeeeeee\n"
        "[ResourceBodyPos]\n"
        "type = Buffer\n"
        "stride = 40\n"
        "filename = FurinaPosition.buf\n"
        "[ResourceDiffuse]\n"
        "filename = Furina_Diffuse.dds\n",
        encoding="utf-8",
    )
    (good_mod / "FurinaPosition.buf").write_bytes(b"\x00" * 80)
    (good_mod / "Furina_Diffuse.dds").write_bytes(_make_dx10_dds(99))

    disabled_mod = verified_root / "DISABLED_OldMod"
    disabled_mod.mkdir(parents=True)
    (disabled_mod / "old.ini").write_text("[TextureOverrideOld]\nhash = 99998888\n", encoding="utf-8")

    drm_mod = verified_root / "PaidLockedMod"
    drm_mod.mkdir(parents=True)
    (drm_mod / "d3d11.dll").write_bytes(b"PRIVATE")
    (drm_mod / "locked.ini").write_text("[TextureOverrideLocked]\nhash = 77776666\n", encoding="utf-8")

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_harv")
    harv = ctx.invoke(
        "catalog_harvest_verified",
        {"source_dir": str(verified_root), "game_id": "gimi"},
    )
    assert harv["ok"] is True
    data = harv["data"]
    assert data["game_id"] == "gimi"
    assert data["verified_hash_count"] == 1
    assert "aabb1122" in data["verified_hashes"]
    # Commented, ShaderRegex, DISABLED, and DRM hashes must NOT pollute verified baseline
    assert "ffffffff" not in data["verified_hashes"]
    assert "eeeeeeee" not in data["verified_hashes"]
    assert "99998888" not in data["verified_hashes"]
    assert "77776666" not in data["verified_hashes"]
    assert 40 in data["verified_assets"]["buffer_strides"]
    assert data["staged_catalog_path"] is not None
    staged_cat = Path(data["staged_catalog_path"])
    assert staged_cat.exists()

    # Feed harvested catalog directly into hash_lookup_catalog -> returns verified_current!
    lookup = ctx.invoke(
        "hash_lookup_catalog",
        {
            "game_id": "gimi",
            "hashes": ["AABB1122", "12345678"],
            "catalog_path": str(staged_cat),
        },
    )
    assert lookup["ok"] is True
    by_h = {m["old_hash"]: m for m in lookup["data"]["matches"]}
    assert by_h["AABB1122"]["status"] == "verified_current"
    assert by_h["12345678"]["status"] == "unknown"

    # Feed harvested catalog into mod_diagnose_and_plan -> counts hashes_verified_current
    diag = ctx.invoke(
        "mod_diagnose_and_plan",
        {"mod_root": str(good_mod), "game_id": "gimi", "catalog_path": str(staged_cat)},
    )
    assert diag["ok"] is True
    assert diag["data"]["diagnostics_summary"]["hashes_verified_current"] == 1
    assert diag["data"]["diagnostics_summary"]["hashes_unknown"] == 0


def test_hash_lookup_catalog_accepts_flat_and_history_community_json_formats(tmp_path: Path) -> None:
    # Support flat {"old": "new"} and history chains [{"history": ["a1", "a2", "a3"]}]
    flat_cat = tmp_path / "flat.json"
    flat_cat.write_text(json.dumps({"11110000": "22220000"}), encoding="utf-8")

    chain_cat = tmp_path / "chains.json"
    chain_cat.write_text(
        json.dumps(
            {
                "game_id": "zzmi",
                "hash_chains": [
                    {"label": "EllenBody", "history": ["aaaa0001", "aaaa0002", "aaaa0003"]}
                ],
            }
        ),
        encoding="utf-8",
    )

    ctx = ModfixContext(state_root=tmp_path / ".modfix", session_id="s_fmt")
    r_flat = ctx.invoke(
        "hash_lookup_catalog",
        {"game_id": "gimi", "hashes": ["11110000"], "catalog_path": str(flat_cat)},
    )
    assert r_flat["ok"] is True
    assert r_flat["data"]["matches"][0]["status"] == "outdated"
    assert r_flat["data"]["matches"][0]["new_hash"] == "22220000"

    r_chain = ctx.invoke(
        "hash_lookup_catalog",
        {"game_id": "zzmi", "hashes": ["aaaa0001", "aaaa0003"], "catalog_path": str(chain_cat)},
    )
    assert r_chain["ok"] is True
    by_h = {m["old_hash"]: m for m in r_chain["data"]["matches"]}
    assert by_h["aaaa0001"]["status"] == "outdated"
    assert by_h["aaaa0001"]["new_hash"] == "aaaa0003"
    assert by_h["aaaa0003"]["status"] == "verified_current"


def test_external_catalog_config_and_env_var_loading(tmp_path: Path, monkeypatch) -> None:
    fake_repo = tmp_path / "repo"
    fake_rules = fake_repo / "rules"
    (fake_rules / "games").mkdir(parents=True)
    (fake_rules / "catalogs").mkdir(parents=True)

    ext_dir = tmp_path / "ext_catalogs"
    ext_dir.mkdir()
    (ext_dir / "efmi_shared.json").write_text(
        json.dumps({"verified_hashes": {"deadbeef": {"note": "shared"}}}),
        encoding="utf-8",
    )
    rel_file = fake_repo / "extra_db" / "efmi_extra.json"
    rel_file.parent.mkdir(parents=True)
    rel_file.write_text(
        json.dumps({"migrations": {"1111aaaa": "2222bbbb"}}),
        encoding="utf-8",
    )
    env_dir = tmp_path / "env_catalogs"
    env_dir.mkdir()
    (env_dir / "efmi_env.json").write_text(
        json.dumps({"migrations": {"3333cccc": "4444dddd"}}),
        encoding="utf-8",
    )

    (fake_repo / "catalogs_config.json").write_text(
        json.dumps(
            {
                "catalogs_dirs": [str(ext_dir), str(tmp_path / "nonexistent_dir")],
                "games": {"efmi": ["extra_db/efmi_extra.json"]},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MODFIX_CATALOGS_DIR", str(env_dir))

    from modfix_mcp.catalog_store import load_game_catalogs

    migrations, verified, sources = load_game_catalogs(fake_rules, "efmi")
    assert "deadbeef" in verified
    assert migrations["1111aaaa"] == "2222bbbb"
    assert migrations["3333cccc"] == "4444dddd"
    assert len(sources) == 3


def test_harvest_verified_baseline_anonymize_strips_paths_and_mod_names(tmp_path: Path) -> None:
    mods_root = tmp_path / "PrivateModsRoot"
    mod_a = mods_root / "MyPrivateModName"
    mod_a.mkdir(parents=True)
    (mod_a / "mod.ini").write_text("[TextureOverrideBody]\nhash = cafe1234\n", encoding="utf-8")
    (mod_a / "tex_diffuse.dds").write_bytes(_make_dx10_dds(99))

    from modfix_mcp.catalog_store import harvest_verified_baseline

    cat = harvest_verified_baseline(
        str(mods_root),
        "gimi",
        ignored_markers=[],
        anonymize=True,
    )
    raw = json.dumps(cat)
    assert "PrivateModsRoot" not in raw
    assert "MyPrivateModName" not in raw
    assert cat["provenance"]["harvested_from"] == "<redacted>"
    assert cat["provenance"]["anonymized"] is True
    assert "mods_harvested" not in cat["provenance"]
    assert "source_mods" not in cat["verified_hashes"]["cafe1234"]
    assert cat["verified_assets"]["mip0_crc32c"] == {}
    assert cat["provenance"]["mod_count"] == 1

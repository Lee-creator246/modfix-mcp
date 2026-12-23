"""Read-only INI read points must detect non-UTF-8 encodings instead of decoding as UTF-8.

Covers mod scan (F1), keybind audit, 3D scene assembly and catalog harvest with INI files saved
as UTF-16 with BOM, Shift-JIS (cp932), cp1252 and GBK. Decoding these as UTF-8 with
``errors="replace"`` used to garble them (UTF-16 turned into text full of NUL characters).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from modfix_mcp.catalog_store import harvest_verified_baseline
from modfix_mcp.scene_viewer import assemble_mod_scene
from modfix_mcp.server import ModfixContext

sys.path.insert(0, str(Path(__file__).parent))
from test_visual_viewer import _make_sample_mod

# (encoding, non-ASCII word that is valid in that encoding)
ENCODINGS = [
    pytest.param("utf-16-le", "衣服", id="utf16-bom"),
    pytest.param("cp932", "衣装の上着", id="shift-jis"),
    pytest.param("cp1252", "Française", id="cp1252"),
    pytest.param("gbk", "衣服", id="gbk"),
]


def _encode_ini(text: str, enc: str) -> bytes:
    text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    if enc.startswith("utf-16"):
        text = "\ufeff" + text
    return text.encode(enc)


@pytest.mark.parametrize(("enc", "word"), ENCODINGS)
def test_scan_reads_non_utf8_ini(tmp_path: Path, enc: str, word: str) -> None:
    mod = tmp_path / "ScanMod"
    mod.mkdir()
    (mod / "mod.ini").write_bytes(
        _encode_ini(
            f"; {word}\n"
            f"[TextureOverride{word}]\n"
            "hash = 1234abcd\n"
            "run = CommandList\\ZZMI\\SetTextures\n"
            "$managed_slot_id = 1\n",
            enc,
        )
    )
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    scan = ctx.invoke("mod_scan_workspace", {"mod_root": str(mod)})
    assert scan["ok"] is True
    data = scan["data"]
    assert data["protection_status"] == "clean"
    assert data["inferred_game_id"] == "zzmi"
    assert "$managed_slot_id" in data["intrusive_manager_tags_found"]


@pytest.mark.parametrize(("enc", "word"), ENCODINGS)
def test_keybind_audit_reads_non_utf8_ini(tmp_path: Path, enc: str, word: str) -> None:
    mod = tmp_path / "KeyMod"
    mod.mkdir()
    (mod / "mod.ini").write_bytes(
        _encode_ini(
            "[Constants]\n"
            "global persist $coat = 0\n"
            f"; {word}\n"
            f"[Key{word}]\n"
            "condition = $active == 1\n"
            "key = VK_F6\n"
            "type = cycle\n"
            "$coat = 0,1\n",
            enc,
        )
    )
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    audit = ctx.invoke("ini_audit_keybinds", {"mod_root": str(mod), "game_id": "zzmi"})
    assert audit["ok"] is True
    sections = {k["section"] for k in audit["data"]["keybinds"]}
    assert f"Key{word}" in sections


@pytest.mark.parametrize(("enc", "word"), ENCODINGS)
def test_scene_assembly_reads_non_utf8_ini(tmp_path: Path, enc: str, word: str) -> None:
    mod = tmp_path / "SceneMod"
    _make_sample_mod(mod, ib_oob=False)
    ini = mod / "mod.ini"
    text = ini.read_text(encoding="utf-8").replace(
        "[TextureOverrideBodyA]", f"; {word}\n[TextureOverrideBodyA{word}]"
    )
    ini.write_bytes(_encode_ini(text, enc))
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    scene = assemble_mod_scene(mod, "zzmi", ctx.rules_root)
    assert scene["part_count"] == 1
    assert scene["parts"][0]["section"] == f"TextureOverrideBodyA{word}"


@pytest.mark.parametrize(("enc", "word"), ENCODINGS)
def test_catalog_harvest_reads_non_utf8_ini(tmp_path: Path, enc: str, word: str) -> None:
    mod = tmp_path / "Mods" / "HarvestMod"
    mod.mkdir(parents=True)
    (mod / "mod.ini").write_bytes(
        _encode_ini(
            f"; {word}\n"
            f"[TextureOverride{word}]\n"
            "hash = cafe1234\n"
            "[ResourceBuf]\n"
            "stride = 40\n",
            enc,
        )
    )
    cat = harvest_verified_baseline(str(tmp_path / "Mods"), "gimi", ignored_markers=[])
    rec = cat["verified_hashes"]["cafe1234"]
    assert rec["sections"] == [f"TextureOverride{word}"]


@pytest.mark.parametrize(("enc", "word"), ENCODINGS)
def test_conflict_audit_reads_non_utf8_ini(tmp_path: Path, enc: str, word: str) -> None:
    mods_root = tmp_path / "Mods"
    for name in ("ModA", "ModB"):
        (mods_root / name).mkdir(parents=True)
        (mods_root / name / "mod.ini").write_bytes(
            _encode_ini(
                f"; {word}\n[TextureOverride{name}{word}]\nhash = deadbeef\nmatch_first_index = 0\n",
                enc,
            )
        )
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    audit = ctx.invoke("ini_audit_conflicts", {"mods_root": str(mods_root), "game_id": "gimi"})
    assert audit["ok"] is True
    collisions = audit["data"]["hash_collisions"]
    assert sorted(collisions["deadbeef"]["files"]) == ["ModA/mod.ini", "ModB/mod.ini"]


@pytest.mark.parametrize(("enc", "word"), ENCODINGS)
def test_env_probe_reads_non_utf8_d3dx_ini(tmp_path: Path, enc: str, word: str) -> None:
    loader = tmp_path / "WWMI"
    loader.mkdir()
    (loader / "d3dx.ini").write_bytes(
        _encode_ini(
            f"; {word}\n[Loader]\ndelay = 300\n[Include]\nexclude_recursive = DISABLED*\n",
            enc,
        )
    )
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    res = ctx.invoke("env_probe_host", {"game_id": "wwmi", "loader_root": str(loader)})
    assert res["ok"] is True
    flags = res["data"]["d3dx_flags"]
    assert flags["has_exclude_disabled"] is True
    assert flags["loader_delay_ms"] == 300

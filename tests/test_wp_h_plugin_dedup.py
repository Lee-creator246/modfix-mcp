"""WP-H: duplicate mod / plugin copy detection (read-only) with version keep-best."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest
from modfix_mcp.plugin_dedup import (
    find_duplicate_copies,
    find_nested_duplicate_inis,
    normalise_mod_name,
    parse_version,
    summarize_duplicate_copies,
)

INI_A = (
    "; FakeMod A\n"
    "[TextureOverrideFakeBody]\n"
    "hash = 0000aaaa\n"
    "ib = ResourceFakeIB\n"
    "[TextureOverrideFakeHead]\n"
    "hash = 0000bbbb\n"
    "[ResourceFakeIB]\n"
    "type = Buffer\n"
    "filename = Body.ib\n"
)


def _write(root: Path, files: dict[str, str | bytes]) -> Path:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            # newline="" keeps LF on Windows so folder copies stay byte-identical to zip members.
            p.write_text(content, encoding="utf-8", newline="")
    return root


def _snapshot(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _mod(ini: str = INI_A, ib: bytes = b"\x01\x02\x03\x04") -> dict[str, str | bytes]:
    return {"mod.ini": ini, "Body.ib": ib}


def test_exact_duplicate_folders_ignore_preview_and_markers(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _write(mods / "FakeManager", {**_mod(), "preview.png": b"PNG-ONE"})
    _write(
        mods / "FakeManager - Copy",
        {**_mod(), "preview.jpg": b"JPG-OTHER", "nhd.json": "{}", "DISABLED_old.ini": "x"},
    )
    # Different mod must not group.
    _write(mods / "OtherMod", _mod(ib=b"\x09\x09\x09\x09"))
    before = _snapshot(tmp_path)

    rep = find_duplicate_copies(mods)

    assert rep["read_only"] is True
    assert rep["exact_duplicate_group_count"] == 1
    g = rep["exact_duplicates"][0]
    assert g["keep"]["label"] == "mods:FakeManager"
    assert [c["label"] for c in g["archive_candidates"]] == ["mods:FakeManager - Copy"]
    cand = g["archive_candidates"][0]
    assert cand["suggested_action"] == "move_to_archive_outside_mods"
    assert not cand["suggested_archive_dir"].startswith(str(mods.resolve()) + "/")
    assert cand["disable_ini_rel_paths"] == ["mod.ini"]
    assert g["reclaimable_bytes"] > 0
    assert _snapshot(tmp_path) == before  # strictly read-only


def test_exact_duplicate_across_extra_root_zip_and_wrapper(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _write(mods / "FakeReShadeAddon", _mod())
    tools = tmp_path / "Downloads"
    tools.mkdir()
    with zipfile.ZipFile(tools / "FakeReShadeAddon.zip", "w") as zf:
        # Wrapped one directory deeper + preview inside the archive: still identical content.
        zf.writestr("FakeReShadeAddon/mod.ini", INI_A)
        zf.writestr("FakeReShadeAddon/Body.ib", b"\x01\x02\x03\x04")
        zf.writestr("FakeReShadeAddon/thumb.webp", b"xx")
    _write(
        tools / "FakeReShadeAddon (1)",
        {"inner/mod.ini": INI_A, "inner/Body.ib": b"\x01\x02\x03\x04"},
    )

    rep = find_duplicate_copies(mods, [tools])
    assert rep["exact_duplicate_group_count"] == 1
    g = rep["exact_duplicates"][0]
    assert g["keep"]["location"] == "mods_root"
    labels = sorted(c["label"] for c in g["archive_candidates"])
    assert labels == ["extra[0]:FakeReShadeAddon (1)", "extra[0]:FakeReShadeAddon.zip"]
    # Extra-root candidates are not inside Mods, so no DISABLED_ plan paths are offered.
    assert all("disable_ini_rel_paths" not in c for c in g["archive_candidates"])


def test_version_keep_best_by_name(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _write(mods / "FakeHUDControl_v1.0", _mod(ini=INI_A + "; old\n"))
    _write(mods / "FakeHUDControl_v1.3", _mod(ini=INI_A + "; new\n"))
    _write(mods / "FakeReadableText v1.1.1", _mod(ini=INI_A + "; rt old\n"))
    _write(mods / "FakeReadableText v1.3.0", _mod(ini=INI_A + "; rt new\n"))

    rep = find_duplicate_copies(mods)
    groups = {g["group_key"]["value"]: g for g in rep["version_groups"]}
    hud = groups["fakehudcontrol"]
    assert hud["decision"] == "decided"
    assert hud["confidence"] == "medium"
    assert hud["keep"]["label"] == "mods:FakeHUDControl_v1.3"
    assert hud["keep"]["version"] == "1.3"
    assert [c["label"] for c in hud["archive_candidates"]] == ["mods:FakeHUDControl_v1.0"]
    assert hud["archive_candidates"][0]["reason"] == "older_version"
    rt = groups["fakereadabletext"]
    assert rt["keep"]["version"] == "1.3.0"
    assert rt["archive_candidates"][0]["version"] == "1.1.1"
    assert rep["reclaimable_bytes"] > 0


def test_gamebanana_id_groups_differently_named_folders(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _write(
        mods / "FakeCursorLock",
        {
            **_mod(ini=INI_A + "; a\n"),
            "readme.txt": "Get it at https://gamebanana.com/mods/123456\nVersion: 1.0.4\n",
        },
    )
    _write(mods / "CL_gb123456_v1.1.0", _mod(ini=INI_A + "; b\n"))
    # INI comment carrying the id + an unrelated mod with a different id.
    _write(
        mods / "SomethingElse",
        {"mod.ini": "; https://gamebanana.com/mods/999999 v2.0\n" + INI_A, "Body.ib": b"\x07"},
    )

    rep = find_duplicate_copies(mods)
    gb = [
        g
        for g in rep["version_groups"]
        if g["group_key"] == {"by": "gamebanana_id", "value": "123456"}
    ]
    assert len(gb) == 1
    g = gb[0]
    assert g["confidence"] == "high"
    assert g["decision"] == "decided"
    assert g["keep"]["label"] == "mods:CL_gb123456_v1.1.0"
    cand = g["archive_candidates"][0]
    assert cand["label"] == "mods:FakeCursorLock"
    assert cand["version"] == "1.0.4"  # read from readme "Version:" field
    assert all("999999" != grp["group_key"]["value"] for grp in rep["version_groups"])


def test_undecided_when_version_missing_or_tied(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _write(mods / "FakeOutline", _mod(ini=INI_A + "; x\n"))
    _write(mods / "FakeOutline v1.0.2", _mod(ini=INI_A + "; y\n"))
    _write(mods / "FakeHideUID v1.4.9", _mod(ini=INI_A + "; p\n"))
    _write(mods / "FakeHideUID_v1.4.9 (1)", _mod(ini=INI_A + "; q\n"))

    rep = find_duplicate_copies(mods)
    groups = {g["group_key"]["value"]: g for g in rep["version_groups"]}
    assert groups["fakeoutline"]["decision"] == "undecided"
    assert groups["fakeoutline"]["undecided_reason"] == "version_missing"
    assert groups["fakeoutline"]["versionless_members"] == ["mods:FakeOutline"]
    assert groups["fakehideuid"]["decision"] == "undecided"
    assert groups["fakehideuid"]["undecided_reason"] == "version_tie_different_content"
    assert "keep" not in groups["fakehideuid"]
    assert rep["version_group_undecided_count"] == 2
    assert rep["reclaimable_bytes"] == 0


def test_prerelease_loses_to_stable_same_number(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _write(mods / "FakeTool v2.0-beta", _mod(ini=INI_A + "; beta\n"))
    _write(mods / "FakeTool v2.0", _mod(ini=INI_A + "; stable\n"))
    rep = find_duplicate_copies(mods)
    g = rep["version_groups"][0]
    assert g["keep"]["label"] == "mods:FakeTool v2.0"
    assert g["archive_candidates"][0]["reason"] == "prerelease_of_same_version"


def test_exact_duplicates_collapse_inside_version_group(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _write(mods / "FakeMgr v1.0", _mod())
    _write(mods / "FakeMgr v1.0 - Copy", _mod())  # byte-identical copy
    _write(mods / "FakeMgr v1.2", _mod(ini=INI_A + "; newer\n"))
    rep = find_duplicate_copies(mods)
    assert rep["exact_duplicate_group_count"] == 1
    g = rep["version_groups"][0]
    assert g["decision"] == "decided"
    assert g["keep"]["label"] == "mods:FakeMgr v1.2"
    # The identical copy is reported once (exact group), not twice.
    assert [c["label"] for c in g["archive_candidates"]] == ["mods:FakeMgr v1.0"]


def test_nested_duplicate_parent_directory_inis(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    ui = mods / "FakeZZZUI"
    files: dict[str, str | bytes] = {"deep/a/b/mod.ini": INI_A, "deep/a/b/Body.ib": b"\x01"}
    for rel in ("mod.ini", "deep/mod.ini", "deep/a/mod.ini"):
        files[rel] = INI_A
    files["deep/a/b/DISABLED_mod.ini"] = INI_A  # already disabled: ignored
    _write(ui, files)
    before = _snapshot(tmp_path)

    findings = find_nested_duplicate_inis(ui)
    assert len(findings) == 1
    f = findings[0]
    assert f["relation"] == "nested_parent_child"
    assert f["copy_count"] == 4
    assert f["unique_hash_count"] == 2
    assert f["estimated_duplicate_hash_conflicts"] == 6
    assert f["suggested_keep"] == "deep/a/b/mod.ini"  # the copy whose Body.ib resolves
    assert f["keep_confidence"] == "high"
    disabled = sorted(d["disable_rel_path"] for d in f["suggested_disable"])
    assert disabled == ["deep/a/mod.ini", "deep/mod.ini", "mod.ini"]
    assert all(d["op"] == "disable_conflicting_mod" for d in f["suggested_disable"])

    rep = find_duplicate_copies(mods)
    assert rep["nested_duplicate_ini_count"] == 1
    assert rep["estimated_duplicate_hash_conflicts"] == 6
    assert rep["nested_duplicate_inis"][0]["mod_label"] == "mods:FakeZZZUI"
    assert _snapshot(tmp_path) == before


def test_disabled_folders_and_managed_layout(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _write(mods / "FakeAddon", _mod())
    _write(mods / "DISABLED_FakeAddon", _mod())  # disabled copy must not be grouped
    _write(mods / "DISABLED FakeAddon v0.9", _mod(ini=INI_A + "; old\n"))
    _write(mods / "_MANAGED_" / "GroupA" / "FakeSkin", _mod(ib=b"\x05\x05"))
    _write(mods / "_MANAGED_" / "GroupB" / "FakeSkin", _mod(ib=b"\x05\x05"))
    rep = find_duplicate_copies(mods)
    assert rep["skipped_disabled_count"] == 2
    assert rep["exact_duplicate_group_count"] == 1
    g = rep["exact_duplicates"][0]
    labels = [g["keep"]["label"]] + [c["label"] for c in g["archive_candidates"]]
    assert sorted(labels) == ["mods:_MANAGED_/GroupA/FakeSkin", "mods:_MANAGED_/GroupB/FakeSkin"]
    assert not any("DISABLED" in grp["group_key"]["value"].upper() for grp in rep["version_groups"])
    assert rep["version_group_count"] == 0


def test_summary_is_compact(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    for i in range(8):
        _write(mods / f"FakeDup{i}", _mod(ib=bytes([i, i])))
        _write(mods / f"FakeDup{i} - Copy", _mod(ib=bytes([i, i])))
    _write(mods / "FakeV v1.0", _mod(ini=INI_A + ";1\n"))
    _write(mods / "FakeV v1.1", _mod(ini=INI_A + ";2\n"))
    rep = find_duplicate_copies(mods)
    s = summarize_duplicate_copies(rep, top=3)
    assert s["exact_duplicate_group_count"] == 8
    assert len([g for g in s["top_groups"] if g["kind"] == "exact_duplicate"]) == 3
    vg = [g for g in s["top_groups"] if g["kind"] == "same_mod_different_version"]
    assert vg and vg[0]["keep"] == {"label": "mods:FakeV v1.1", "version": "1.1"}

    assert len(json.dumps(s)) < 16 * 1024


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("HUDControl_v1.3", "1.3"),
        ("HideUID_HUD v1.4.9", "1.4.9"),
        ("Outline-0.3.2", "0.3.2"),
        ("Tool V2", "2"),
        ("Tool v2.0-beta1", "2.0-beta1"),
        ("NoVersionHere", None),
        ("gb123456", None),
    ],
)
def test_parse_version(text: str, expected: str | None) -> None:
    v = parse_version(text)
    assert (v.text if v else None) == expected


def test_version_ordering_and_name_normalisation() -> None:
    assert parse_version("v1.10") > parse_version("v1.9")  # type: ignore[operator]
    assert parse_version("v1.3") > parse_version("v1.3-rc1")  # type: ignore[operator]
    assert parse_version("v1.3-rc1") > parse_version("v1.3-beta")  # type: ignore[operator]
    assert normalise_mod_name("DISABLED_HUDControl_v1.0 - Copy (2)") == "hudcontrol"
    assert normalise_mod_name("CursorLock [GB 123456] v1.1.0") == "cursorlock"
    assert normalise_mod_name("Fake.zip") == "fake"


def test_missing_root_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        find_duplicate_copies(tmp_path / "nope")


# --------------------------------------------------------------- review fix: conservative names


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("FakeOutfit 2", "FakeOutfit 3"),
        ("FakeHair_Fix", "FakeHair"),
        ("Main FakeMenu", "FakeMenu"),
        ("01_FakeJK制服", "02_FakeJK制服"),
        ("Update FakePack", "FakePack"),
        ("FakeHair New", "FakeHair Old"),
        ("FakeSkin Final", "FakeSkin"),
    ],
)
def test_name_normalisation_keeps_meaningful_numbers_and_words(a: str, b: str) -> None:
    assert normalise_mod_name(a) != normalise_mod_name(b)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("FakeHUD_v1.0", "FakeHUD v1.3"),
        ("FakeHUD ver2", "FakeHUD_v3"),
        ("FakeHUD (1)", "FakeHUD"),
        ("FakeHUD - Copy", "FakeHUD"),
        ("FakeHUD - Copy (2)", "FakeHUD"),
        ("FakeHUD - 副本", "FakeHUD"),
        ("FakeHUD backup", "FakeHUD"),
        ("01_FakeJK v1.0", "01_FakeJK v1.2"),
    ],
)
def test_name_normalisation_still_strips_versions_and_copy_markers(a: str, b: str) -> None:
    assert normalise_mod_name(a) == normalise_mod_name(b)


def test_ordinal_prefixed_outfits_not_versioned_against_each_other(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _write(mods / "01_FakeOutfit v1.0", _mod(ini=INI_A + "; jk\n"))
    _write(mods / "02_FakeOutfit v1.2", _mod(ini=INI_A + "; dress\n"))
    _write(mods / "FakeMenu v1.0", _mod(ini=INI_A + "; menu\n"))
    _write(mods / "Main FakeMenu v2.0", _mod(ini=INI_A + "; main menu\n"))
    _write(mods / "FakeOutfit 2 v1.0", _mod(ini=INI_A + "; o2\n"))
    _write(mods / "FakeOutfit 3 v1.1", _mod(ini=INI_A + "; o3\n"))
    rep = find_duplicate_copies(mods)
    assert rep["version_group_count"] == 0
    assert rep["reclaimable_bytes"] == 0


def test_short_name_only_core_is_low_confidence_undecided(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _write(mods / "Abc v1.0", _mod(ini=INI_A + "; 1\n"))
    _write(mods / "Abc v1.1", _mod(ini=INI_A + "; 2\n"))
    rep = find_duplicate_copies(mods)
    g = rep["version_groups"][0]
    assert g["group_key"] == {"by": "normalised_name", "value": "abc"}
    assert g["confidence"] == "low"
    assert g["decision"] == "undecided"
    assert g["undecided_reason"] == "name_only_short_core"
    assert "keep" not in g and rep["reclaimable_bytes"] == 0

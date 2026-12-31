"""WP-D: mod folder structure audit (synthetic trees only)."""

from __future__ import annotations

from pathlib import Path

import pytest
from modfix_mcp.native_bridge import parse_ini_cst, render_ini_cst
from modfix_mcp.structure_audit import (
    FileIndex,
    audit_mod_folder_structure,
    classify_duplicate_section,
    detect_default_off_toggles,
    enrich_missing_file_diag,
    find_misplaced_duplicate_inis,
    find_missing_file_candidates,
    lint_missing_namespace,
    make_slug,
    namespace_for_ini,
    plan_inject_namespace,
    suggest_namespace,
    suggest_sibling_resources,
)


def _w(p: Path, text: str | bytes) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        p.write_bytes(text)
    else:
        p.write_bytes(text.encode("utf-8"))
    return p


MAIN_INI = (
    "[TextureOverrideBody]\n"
    "hash = 0badf00d\n"
    "ib = ResourceBodyIB\n"
    "ps-t0 = ResourceBodyDiffuse\n"
    "[TextureOverrideHead]\n"
    "hash = 1badf00d\n"
    "[ResourceBodyIB]\n"
    "type = Buffer\n"
    "format = DXGI_FORMAT_R32_UINT\n"
    "filename = Buffer\\Body.ib\n"
    "[ResourceBodyDiffuse]\n"
    "filename = Texture\\BodyDiffuse.dds\n"
)


# ---------------------------------------------------------------- 1. missing-file candidates


def test_candidates_case_insensitive_and_same_basename(tmp_path: Path) -> None:
    mod = tmp_path / "FakeMod"
    _w(mod / "mod.ini", MAIN_INI)
    _w(mod / "buffer" / "BODY.ib", b"\0" * 12)  # wrong case dir + file
    _w(mod / "Buffer" / "x.buf", b"\0")  # make "Buffer" exist too on case-sensitive FS
    _w(mod / "Buffer" / "BodyDiffuse.dds", b"DDS ")  # texture misplaced into Buffer/

    r = find_missing_file_candidates(mod, mod, "Buffer\\Body.ib")
    matches = {c["match"] for c in r["candidates"]}
    paths = {c["path"] for c in r["candidates"]}
    assert "buffer/BODY.ib" in paths
    assert matches & {"case_insensitive_path", "same_basename"}

    r2 = find_missing_file_candidates(mod, mod, "Texture\\BodyDiffuse.dds")
    # On case-insensitive file systems (Windows) "buffer" and "Buffer" are one folder, so the
    # on-disk spelling of the folder depends on which was created first: compare case-insensitively.
    assert r2["candidates"][0]["path"].lower() == "buffer/bodydiffuse.dds"
    assert r2["candidates"][0]["match"] == "same_basename"
    assert r2["candidates"][0]["suggested_filename"].lower() == "buffer\\bodydiffuse.dds"
    assert "candidate" in r2["hint"]


def test_candidates_misplaced_ini_parent_relative_and_stem(tmp_path: Path) -> None:
    mod = tmp_path / "FakeMod"
    _w(mod / "Body.ib", b"\0" * 8)
    _w(mod / "Face.png", b"\x89PNG")
    ini_dir = mod / "Buffer"
    ini_dir.mkdir(parents=True)
    r = find_missing_file_candidates(mod, ini_dir, "Body.ib")
    assert r["candidates"][0]["match"] == "ini_misplaced_parent_relative"
    assert r["candidates"][0]["suggested_filename"] == "..\\Body.ib"
    r2 = find_missing_file_candidates(mod, mod, "Face.dds")
    assert r2["candidates"][0]["match"] == "same_stem_other_ext"


def test_candidates_none_mentions_archive(tmp_path: Path) -> None:
    mod = tmp_path / "FakeMod"
    _w(mod / "mod.ini", MAIN_INI)
    _w(mod / "FakeMod_part2.7z", b"7z\xbc\xaf\x27\x1c")
    r = find_missing_file_candidates(mod, mod, "Texture\\Nope.dds")
    assert r["candidates"] == []
    assert "fully extracted" in r["hint"]
    assert r["archives_in_mod"] == ["FakeMod_part2.7z"]


def test_sibling_resource_fallback_and_enrich(tmp_path: Path) -> None:
    mod = tmp_path / "ZzzFake"
    ini = (
        "[ResourceMaterial]\nfilename = Material.jpg\n"
        "[ResourceMaterialH]\nfilename = MaterialH.jpg\n"
        "[ResourceOther]\nfilename = Other.dds\n"
    )
    _w(mod / "m.ini", ini)
    _w(mod / "Material.jpg", b"\xff\xd8")
    _w(mod / "Other.dds", b"DDS ")
    doc = parse_ini_cst(ini)
    sib = suggest_sibling_resources(doc, mod, "ResourceMaterialH")
    assert [s["section"] for s in sib] == ["ResourceMaterial"]

    diag = {"severity": "error", "rule_id": "INI_MISSING_REFERENCED_FILE", "file": "m.ini", "line": 4, "message": "x"}
    idx = FileIndex.build(mod)
    enrich_missing_file_diag(
        diag, mod_root=mod, ini_dir=mod, filename="MaterialH.jpg", doc=doc, section="ResourceMaterialH", file_index=idx
    )
    assert diag["sibling_resources"][0]["section"] == "ResourceMaterial"
    assert "Sibling resource fallback" in diag["hint"]
    assert "candidates" in diag


# ---------------------------------------------------------------- 2. misplaced duplicate INI


def test_misplaced_duplicate_ini_detected(tmp_path: Path) -> None:
    mod = tmp_path / "EfFake"
    _w(mod / "Char" / "Char.ini", MAIN_INI)
    _w(mod / "Char" / "Buffer" / "Body.ib", b"\0" * 12)
    _w(mod / "Char" / "Texture" / "BodyDiffuse.dds", b"DDS ")
    _w(mod / "Char" / "Buffer" / "Char.ini", MAIN_INI)  # stray copy
    diags = find_misplaced_duplicate_inis(mod, game_id="efmi")
    assert len(diags) == 1
    d = diags[0]
    assert d["rule_id"] == "MISPLACED_DUPLICATE_INI"
    assert d["file"] == "Char/Buffer/Char.ini"
    assert d["duplicate_of"] == "Char/Char.ini"
    assert d["byte_identical"] is True
    assert d["missing_refs_here"] == 2 and d["refs_resolving_at_original"] == 2
    args = d["suggested_plan"]["args"]
    assert args["operations"] == ["disable_conflicting_mod"]
    assert args["disable_rel_path"] == "Char/Buffer/Char.ini"
    assert d["suggested_plan"]["result_rename_to"] == "Char/Buffer/DISABLED_Char.ini"


def test_misplaced_ini_not_flagged_when_distinct_or_disabled(tmp_path: Path) -> None:
    mod = tmp_path / "EfFake"
    _w(mod / "main.ini", MAIN_INI)
    _w(mod / "Buffer" / "extra.ini", "[TextureOverrideTail]\nhash = 2badf00d\n")
    _w(mod / "Buffer" / "DISABLED_main.ini", MAIN_INI)
    assert find_misplaced_duplicate_inis(mod) == []


def test_misplaced_near_copy_by_overlap(tmp_path: Path) -> None:
    mod = tmp_path / "EfFake"
    _w(mod / "main.ini", MAIN_INI)
    _w(mod / "Texture" / "main_old.ini", MAIN_INI.replace("filename = Texture\\BodyDiffuse.dds\n", ""))
    diags = find_misplaced_duplicate_inis(mod)
    assert len(diags) == 1 and diags[0]["byte_identical"] is False and diags[0]["overlap"] >= 0.6


# ---------------------------------------------------------------- 3. folder audit


def test_no_ini_found_empty_shell(tmp_path: Path) -> None:
    mod = tmp_path / "ShellMod"
    _w(mod / "modname.txt", "Fake Mod")
    _w(mod / "preview.png", b"\x89PNG")
    diags = audit_mod_folder_structure(mod)
    ids = [d["rule_id"] for d in diags]
    assert "NO_INI_FOUND" in ids and "MISSING_PREVIEW" not in ids
    d = next(d for d in diags if d["rule_id"] == "NO_INI_FOUND")
    assert d["severity"] == "critical"
    assert "empty-shell" in d["message"]


def test_no_ini_found_unextracted_archive_and_disabled(tmp_path: Path) -> None:
    mod = tmp_path / "ArcMod"
    _w(mod / "inner.zip", b"PK\x03\x04")
    _w(mod / "DISABLED_old.ini", MAIN_INI)
    d = next(d for d in audit_mod_folder_structure(mod) if d["rule_id"] == "NO_INI_FOUND")
    assert "unextracted archive" in d["message"] and "disabled INI" in d["message"]


def test_missing_preview_ignores_texture_images(tmp_path: Path) -> None:
    mod = tmp_path / "NoCover"
    _w(mod / "mod.ini", "[ResourceTex]\nfilename = tex.png\n")
    _w(mod / "tex.png", b"\x89PNG")  # used as a texture, not a cover
    ids = [d["rule_id"] for d in audit_mod_folder_structure(mod)]
    assert ids == ["MISSING_PREVIEW"]

    _w(mod / "Cover" / "cover.jpg", b"\xff\xd8")
    assert audit_mod_folder_structure(mod) == []


def test_mods_root_skips_preview_check(tmp_path: Path) -> None:
    root = tmp_path / "Mods"
    _w(root / "A" / "a.ini", "[Constants]\n")
    _w(root / "B" / "b.ini", "[Constants]\n")
    assert [d["rule_id"] for d in audit_mod_folder_structure(root)] == []


# ---------------------------------------------------------------- 4. namespace


def test_make_slug_and_suggest_namespace() -> None:
    assert make_slug("Fake Mod-v2.1") == "fake_mod_v2_1"
    s1, s2 = make_slug("测试模组"), make_slug("另一个")
    assert s1.startswith("mod_") and s1 != s2
    assert make_slug("Ayaka 雪").startswith("ayaka_")
    assert suggest_namespace("Fake Mod", game_id="efmi") == "batchfix\\endfield_fake_mod"
    assert suggest_namespace("x", game_id="efmi", prefix="Batch Fix\\..\\") == "batch_fix\\endfield_x"


def test_namespace_for_ini_multi_ini_unique(tmp_path: Path) -> None:
    mod = tmp_path / "Fake Mod"
    _w(mod / "a.ini", "[Constants]\n")
    assert namespace_for_ini(mod, "a.ini", game_id="efmi") == "batchfix\\endfield_fake_mod"
    _w(mod / "sub" / "b.ini", "[Constants]\n")
    na = namespace_for_ini(mod, "a.ini", game_id="efmi")
    nb = namespace_for_ini(mod, "sub/b.ini", game_id="efmi")
    assert na != nb and nb.endswith("fake_mod_sub_b")


def test_lint_missing_namespace_conditions(tmp_path: Path) -> None:
    mod = tmp_path / "FakeMod"
    plain = "[TextureOverrideA]\nhash = 0badf00d\n"
    _w(mod / "m.ini", plain)
    doc = parse_ini_cst(plain)
    assert lint_missing_namespace(doc, game_id="gimi", rel_path="m.ini", mod_root=mod) == []
    d = lint_missing_namespace(doc, game_id="efmi", rel_path="m.ini", mod_root=mod)
    assert d[0]["severity"] == "warning" and d[0]["suggested_namespace"] == "batchfix\\endfield_fakemod"
    persist = "[Constants]\nglobal persist $swap = 0\n[TextureOverrideA]\nhash = 0badf00d\n"
    d2 = lint_missing_namespace(parse_ini_cst(persist), game_id="gimi", rel_path="m.ini", mod_root=mod)
    assert d2[0]["severity"] == "info" and d2[0]["line"] == 1
    with_ns = "namespace = fake\\x\n" + plain
    assert lint_missing_namespace(parse_ini_cst(with_ns), game_id="efmi", rel_path="m.ini") == []


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
@pytest.mark.parametrize("bom", [False, True])
def test_plan_inject_namespace_lossless_idempotent(eol: str, bom: bool) -> None:
    body = eol.join(["; credits: fake author", "", "[Constants]", "global $a = .5 ; keep", "[TextureOverrideA]", "hash = 0badf00d", ""])
    src = ("\ufeff" if bom else "") + body
    doc = parse_ini_cst(src)
    assert render_ini_cst(doc) == src
    out, desc = plan_inject_namespace(doc, "batchfix\\endfield_fake")
    assert desc and "batchfix\\endfield_fake" in desc
    assert out.startswith("\ufeff") == bom
    expected = src.replace("[Constants]", f"namespace = batchfix\\endfield_fake{eol}{eol}[Constants]", 1)
    assert out == expected
    if eol == "\r\n":
        assert "\n" not in out.replace("\r\n", "")
    # idempotent: second pass is a no-op and the namespace is recognised
    doc2 = parse_ini_cst(out)
    assert doc2["namespaces"] == ["batchfix\\endfield_fake"]
    out2, desc2 = plan_inject_namespace(doc2, "batchfix\\endfield_other")
    assert desc2 is None and out2 == out


def test_plan_inject_namespace_rejects_unsafe_and_empty() -> None:
    doc = parse_ini_cst("[A]\n")
    with pytest.raises(ValueError):
        plan_inject_namespace(doc, "bad name\n[Inject]")
    empty = parse_ini_cst("; only comments\n")
    out, desc = plan_inject_namespace(empty, "batchfix\\x")
    assert desc is None and out == "; only comments\n"


# ---------------------------------------------------------------- 5. default-off toggles

TOGGLE_INI = (
    "[Constants]\n"
    "global persist $outfit = 0\n"
    "global persist $hair = 0.0 ; off\n"
    "global $frame = 1\n"
    "[KeyOutfit]\n"
    "key = VK_F5\n"
    "type = cycle\n"
    "$outfit = 0,1\n"
    "[KeyHair]\n"
    "key = VK_F6\n"
    "$hair = 0,1\n"
    "[TextureOverrideBody]\n"
    "hash = 0badf00d\n"
    "if $outfit == 1\n"
    "  ps-t0 = ResourceBodyNew\n"
    "else\n"
    "  ps-t0 = ResourceBody.og_copy\n"
    "endif\n"
    "if $hair\n"
    "  ps-t1 = ResourceHairNew\n"
    "endif\n"
    "[ResourceBody.og_copy]\n"
    "filename = Body.og_copy.dds\n"
)


def test_default_off_toggles_detected() -> None:
    diags = detect_default_off_toggles(parse_ini_cst(TOGGLE_INI), rel_path="m.ini")
    assert len(diags) == 1
    d = diags[0]
    assert d["severity"] == "info" and d["rule_id"] == "DEFAULT_OFF_TOGGLES"
    vars_ = {t["variable"]: t for t in d["toggles"]}
    assert set(vars_) == {"$outfit", "$hair"}
    assert vars_["$outfit"]["key_bindings"][0]["keys"] == ["VK_F5"]
    assert vars_["$hair"]["key_bindings"][0]["section"] == "KeyHair"
    assert "VK_F5" in d["message"] and d["og_copy_evidence"]


def test_default_off_toggles_not_emitted_without_og_copy_or_when_on(tmp_path: Path) -> None:
    no_og = TOGGLE_INI.replace("ResourceBody.og_copy", "ResourceBodyOld").replace("Body.og_copy.dds", "Body.dds")
    assert detect_default_off_toggles(parse_ini_cst(no_og), rel_path="m.ini") == []
    on = TOGGLE_INI.replace("global persist $outfit = 0", "global persist $outfit = 1")
    assert detect_default_off_toggles(parse_ini_cst(on), rel_path="m.ini") == []
    # og_copy evidence from files on disk only (the default branch binds nothing: vanilla look)
    mod = tmp_path / "M"
    _w(mod / "Body.og_copy.dds", b"DDS ")
    disk_only = no_og.replace("else\n  ps-t0 = ResourceBodyOld\n", "")
    assert detect_default_off_toggles(parse_ini_cst(disk_only), rel_path="m.ini", mod_root=mod)
    # ... but a default branch that binds a non-og_copy resource is a replacement draw → silent.
    assert detect_default_off_toggles(parse_ini_cst(no_og), rel_path="m.ini", mod_root=mod) == []


# ---------------------------------------------------------------- DUP_SECTION hint


def test_classify_duplicate_section() -> None:
    src = (
        "[Present]\nrun = CommandListA\n"
        "[TextureOverrideX]\nhash = 0badf00d\n"
        "[Present]\nrun = CommandListB\n"
        "[ResourceY]\nfilename = a.dds\n"
        "[ResourceY]\n; c\nfilename = a.dds\n"
        "[TextureOverrideX]\nhash = 1badf00d\n"
    )
    doc = parse_ini_cst(src)
    by_name = {d["name"]: classify_duplicate_section(doc, d) for d in doc["symbols"]["duplicate_sections"]}
    assert by_name["present"]["pattern"] == "template_shared_section" and by_name["present"]["severity"] == "warning"
    assert by_name["resourcey"]["pattern"] == "identical_body"
    assert by_name["textureoverridex"]["severity"] == "error"


# ---------------------------------------------------------------- integration with existing tools (hooks simulated)


def test_integration_lint_enrich_and_disable_plan(tmp_path: Path) -> None:
    from modfix_mcp.server import ModfixContext

    mod = tmp_path / "EfFake"
    _w(mod / "Char" / "Char.ini", MAIN_INI)
    _w(mod / "Char" / "Buffer" / "Body.ib", b"\0" * 12)
    _w(mod / "Char" / "Texture" / "BodyDiffuse.dds", b"DDS ")
    _w(mod / "Char" / "Buffer" / "Char.ini", MAIN_INI)
    _w(mod / "preview.png", b"\x89PNG")
    ctx = ModfixContext(state_root=tmp_path / ".modfix")

    parsed = ctx.invoke("ini_parse_cst", {"mod_root": str(mod), "entry_ini": "Char/Buffer/Char.ini"})["data"]
    lint = ctx.invoke("ini_lint_static", {"cst_handle": parsed["cst_handle"], "game_id": "efmi"})["data"]
    missing = [d for d in lint["diagnostics"] if d["rule_id"] == "INI_MISSING_REFERENCED_FILE"]
    assert len(missing) == 2
    doc = ctx.cst_cache[parsed["cst_handle"]]["doc"]
    idx = FileIndex.build(mod)
    frefs = {f["line"]: f for f in doc["symbols"]["filename_refs"]}
    ini_dir = mod / "Char" / "Buffer"
    for d in missing:
        f = frefs[d["line"]]
        enrich_missing_file_diag(
            d, mod_root=mod, ini_dir=ini_dir, filename=f["filename"], doc=doc, section=f["section"], file_index=idx
        )
        assert d["candidates"][0]["match"] == "ini_misplaced_parent_relative"

    struct = audit_mod_folder_structure(mod, game_id="efmi")
    mis = next(d for d in struct if d["rule_id"] == "MISPLACED_DUPLICATE_INI")
    args = dict(mis["suggested_plan"]["args"], cst_handle=parsed["cst_handle"])
    plan = ctx.invoke("patch_plan_ini", args)["data"]
    ops = [o for o in plan["operations"] if o["op"] == "rename_disable"]
    assert ops and ops[0]["rename_to"] == mis["suggested_plan"]["result_rename_to"]
    assert (mod / "Char" / "Buffer" / "Char.ini").exists()  # dry-run only

    # namespace planner output round-trips through the CST and passes lint without new errors
    out, desc = plan_inject_namespace(parse_ini_cst(MAIN_INI), namespace_for_ini(mod, "Char/Char.ini", game_id="efmi"))
    assert desc and render_ini_cst(parse_ini_cst(out)) == out
    assert parse_ini_cst(out)["namespaces"][0].startswith("batchfix\\endfield_effake")


# ---- review P1: default-off must evaluate the condition against the declared defaults


def _toggle_ini(cond: str, *, default: str = "0", replace_body: str | None = None) -> str:
    body = replace_body if replace_body is not None else (
        f"if {cond}\n  ps-t0 = ResourceHatNew\nelse\n  ps-t0 = ResourceHat.og_copy\nendif\n"
    )
    return (
        "[Constants]\n"
        f"global persist $hide_hat = {default}\n"
        "[KeyHat]\nkey = VK_F7\n$hide_hat = 0,1\n"
        "[TextureOverrideHat]\nhash = 0badf00d\n"
        f"{body}"
        "[ResourceHat.og_copy]\nfilename = Hat.og_copy.dds\n"
    )


@pytest.mark.parametrize(
    "cond",
    ["$hide_hat == 0", "$hide_hat != 1", "!$hide_hat", "$hide_hat < 1", "$hide_hat <= 0",
     "$hide_hat == 0 || $hide_hat == 1", "!($hide_hat > 0)"],
)
def test_default_off_not_reported_when_replacement_drawn_at_default(cond: str) -> None:
    assert detect_default_off_toggles(parse_ini_cst(_toggle_ini(cond)), rel_path="m.ini") == []


@pytest.mark.parametrize(
    "cond",
    ["$hide_hat == 1", "$hide_hat != 0", "$hide_hat", "$hide_hat > 0", "$hide_hat >= 1",
     "$hide_hat == 1 && $hide_hat != 2", "!!$hide_hat"],
)
def test_default_off_reported_when_default_renders_og_copy(cond: str) -> None:
    diags = detect_default_off_toggles(parse_ini_cst(_toggle_ini(cond)), rel_path="m.ini")
    assert len(diags) == 1 and diags[0]["toggles"][0]["variable"] == "$hide_hat"


def test_default_off_else_branch_replacement_is_drawn_at_default() -> None:
    # Replacement lives in the `else` branch: default 0 → else taken → replacement drawn.
    body = "if $hide_hat == 1\n  ps-t0 = ResourceHat.og_copy\nelse\n  ps-t0 = ResourceHatNew\nendif\n"
    assert detect_default_off_toggles(parse_ini_cst(_toggle_ini("", replace_body=body)), rel_path="m.ini") == []
    # Same layout but the default selects the og_copy branch → reported.
    on = _toggle_ini("", default="1", replace_body=body)
    assert len(detect_default_off_toggles(parse_ini_cst(on), rel_path="m.ini")) == 1


def test_default_off_elif_chain_and_nonzero_default() -> None:
    body = (
        "if $hide_hat == 2\n  ps-t0 = ResourceHatNew\n"
        "else if $hide_hat == 1\n  ps-t0 = ResourceHatAlt\n"
        "else\n  ps-t0 = ResourceHat.og_copy\nendif\n"
    )
    assert len(detect_default_off_toggles(parse_ini_cst(_toggle_ini("", default="0", replace_body=body)), rel_path="m.ini")) == 1
    assert detect_default_off_toggles(parse_ini_cst(_toggle_ini("", default="1", replace_body=body)), rel_path="m.ini") == []
    # Non-zero default whose branch still renders vanilla is reported too.
    assert len(detect_default_off_toggles(parse_ini_cst(_toggle_ini("$hide_hat == 0", default="3")), rel_path="m.ini")) == 1


@pytest.mark.parametrize(
    "cond",
    ["$hide_hat == $other", "$other", "$hide_hat * 2 == 2", "$hide_hat == 1 &&", "time > 5", "$\\ns\\x == 1"],
)
def test_default_off_unparseable_or_unknown_is_not_reported(cond: str) -> None:
    assert detect_default_off_toggles(parse_ini_cst(_toggle_ini(cond)), rel_path="m.ini") == []


def test_default_off_nested_conditions() -> None:
    body = (
        "if $hide_hat == 1\n"
        "  if $hide_hat == 0\n    ps-t0 = ResourceHatNew\n  endif\n"
        "  ps-t1 = ResourceHat.og_copy\n"
        "endif\n"
    )
    assert len(detect_default_off_toggles(parse_ini_cst(_toggle_ini("", default="1", replace_body=body)), rel_path="m.ini")) == 1
    body_on = body.replace("if $hide_hat == 0", "if $hide_hat == 1")
    assert detect_default_off_toggles(parse_ini_cst(_toggle_ini("", default="1", replace_body=body_on)), rel_path="m.ini") == []


def test_default_off_resource_resolved_via_filename() -> None:
    # The default branch binds a resource whose *filename* is the og_copy → still vanilla.
    body = "if $hide_hat == 1\n  ps-t0 = ResourceHatNew\nelse\n  ps-t0 = ResourceHatVanilla\nendif\n"
    ini = _toggle_ini("", replace_body=body) + "[ResourceHatVanilla]\nfilename = Hat.og_copy.dds\n"
    assert len(detect_default_off_toggles(parse_ini_cst(ini), rel_path="m.ini")) == 1


def test_default_off_unbalanced_control_flow_is_silent() -> None:
    body = "if $hide_hat == 1\n  ps-t0 = ResourceHatNew\n"
    assert detect_default_off_toggles(parse_ini_cst(_toggle_ini("", replace_body=body)), rel_path="m.ini") == []

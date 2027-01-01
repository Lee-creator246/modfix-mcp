"""WP-E: declarative env rules — singleton libs, foreign content in Mods, d3dx silent logs, Core compat."""

from __future__ import annotations

import shutil
from pathlib import Path

from modfix_mcp import env_rules
from modfix_mcp.server import ModfixContext

REPO_RULES = Path(__file__).resolve().parents[1] / "rules"


def _ini(path: Path, text: str = "[Constants]\nglobal $x = 1\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _audit(tmp_path: Path, **args: object) -> dict:
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    res = ctx.invoke("env_audit_core_libs", dict(args))
    assert res["ok"] is True, res
    return res["data"]


# ------------------------------------------------------------------ rules file


def test_env_rules_json_declares_singletons_foreign_and_compat() -> None:
    rules = env_rules.load_env_rules(REPO_RULES)
    assert rules["source"] == "managers/env_rules.json"
    ids = {lib["id"] for lib in rules["singleton_libs"]}
    # legacy ids keep working + new libs
    assert set(env_rules.LEGACY_SINGLETON_PATTERNS) <= ids
    assert {"katfx", "neonrookiefx"} <= ids
    ttl = next(lib for lib in rules["singleton_libs"] if lib["id"] == "efmittl")
    assert "ttlib" in ttl["patterns"]
    slot = next(lib for lib in rules["singleton_libs"] if lib["id"] == "slotfix")
    assert slot["builtin"]["zzmi"] == ["Core/ZZMI/Libraries"]
    assert "dxgi.dll" in rules["foreign_content"]["proxy_dll_names"]
    assert any(c["id"] == "efmi_outlinezero_v102" for c in rules["core_compat_checks"])


def test_env_rules_fallback_to_legacy_tuple_when_json_absent(tmp_path: Path) -> None:
    rules = env_rules.load_env_rules(tmp_path / "no_rules_here")
    assert rules["source"] == "builtin_fallback"
    assert [lib["id"] for lib in rules["singleton_libs"]] == list(
        env_rules.LEGACY_SINGLETON_PATTERNS
    )

    # End-to-end through the tool with a rules_root lacking env_rules.json
    rules_root = tmp_path / "rules"
    (rules_root / "managers").mkdir(parents=True)
    shutil.copy(
        REPO_RULES / "managers" / "known_markers.json",
        rules_root / "managers" / "known_markers.json",
    )
    mods = tmp_path / "Mods"
    _ini(mods / "A" / "RabbitFX.ini")
    _ini(mods / "B" / "RabbitFX.ini")
    _ini(mods / "C" / "KatFX.ini")
    _ini(mods / "D" / "KatFX.ini")
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    ctx.rules_root = rules_root
    res = ctx.invoke("env_audit_core_libs", {"game_id": "gimi", "mods_root": str(mods)})
    data = res["data"]
    assert data["rules_source"] == "builtin_fallback"
    assert "rabbitfx" in data["singleton_violations"]
    assert "katfx" not in data["singleton_violations"]  # unknown to the legacy tuple


# ------------------------------------------------------------------ singletons


def test_singleton_duplicates_case_insensitive_skip_disabled_and_markers(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _ini(mods / "Libs" / "KatFX" / "katfx_matcap.ini")
    _ini(mods / "CharA" / "KATFX.INI")  # bundled second copy, different case
    _ini(mods / "NeonRookieFX" / "NeonRookieFX.ini")
    _ini(mods / "DISABLED_Old" / "NeonRookieFX.ini")  # disabled -> skipped
    _ini(mods / "EFMI-MCP" / "neonrookiefx.ini")  # manager marker -> skipped
    _ini(mods / "TTLib" / "TTLib.ini")
    _ini(mods / "CharB" / "efmi_ttl.ini")
    data = _audit(tmp_path, game_id="efmi", mods_root=str(mods))
    viol = data["singleton_violations"]
    assert "katfx" in viol and len(viol["katfx"]) == 2
    assert "neonrookiefx" not in viol
    assert "efmittl" in viol
    by_id = {f["lib_id"]: f for f in data["singleton_findings"]}
    assert by_id["katfx"]["reason"] == "duplicate_instances"
    assert sorted(by_id["katfx"]["instances"]) == ["CharA", "Libs/KatFX"]
    assert data["freeze_mod_writes"] is True
    assert "singleton_violations" in data["freeze_reasons"]


def test_singleton_multiple_ini_in_one_lib_folder_is_one_instance(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _ini(mods / "RabbitFX" / "RabbitFX.ini")
    _ini(mods / "RabbitFX" / "Modules" / "RabbitFX_Bloom.ini")
    data = _audit(tmp_path, game_id="wwmi", mods_root=str(mods))
    assert data["singleton_violations"] == {}
    assert data["freeze_mod_writes"] is False


def test_legacy_orfix_any_copy_still_violation(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _ini(mods / "Char" / "ORFix.ini")
    data = _audit(tmp_path, game_id="gimi", mods_root=str(mods))
    assert "orfix.ini" in data["singleton_violations"]
    assert data["singleton_findings"][0]["reason"] == "any_copy_forbidden"


def test_zzmi_slotfix_in_mods_is_duplicate_of_builtin(tmp_path: Path) -> None:
    loader = tmp_path / "ZZMI"
    _ini(loader / "Core" / "ZZMI" / "Libraries" / "SlotFix.ini")
    _ini(loader / "Core" / "ZZMI" / "Libraries" / "TTLib.ini")
    mods = loader / "Mods"
    _ini(mods / "EllenMod" / "SlotFix.ini")
    _ini(mods / "TTLibCopy" / "TTLib.ini")
    data = _audit(tmp_path, game_id="zzmi", mods_root=str(mods), loader_root=str(loader))
    by_id = {f["lib_id"]: f for f in data["singleton_findings"]}
    assert by_id["slotfix"]["reason"] == "duplicate_of_builtin"
    assert by_id["slotfix"]["builtin_files_found"][0].endswith("SlotFix.ini")
    assert by_id["efmittl"]["reason"] == "duplicate_of_builtin"
    assert data["freeze_mod_writes"] is True

    # Without loader_root, the rule still flags the copy (builtin assumed)
    data2 = _audit(tmp_path, game_id="zzmi", mods_root=str(mods))
    by_id2 = {f["lib_id"]: f for f in data2["singleton_findings"]}
    assert by_id2["slotfix"]["reason"] == "duplicate_of_builtin_assumed"

    # Other games: a single SlotFix copy is fine
    data3 = _audit(tmp_path, game_id="srmi", mods_root=str(mods))
    assert "slotfix" not in data3["singleton_violations"]


# ------------------------------------------------------------------ foreign content


def test_foreign_content_proxy_zml_repo_tool_folder(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _ini(mods / "GoodMod" / "mod.ini")
    (mods / "GoodMod" / "remap.py").write_text(
        "print(1)\n", encoding="utf-8"
    )  # script next to ini: fine
    (mods / "ReShadePack").mkdir(parents=True)
    (mods / "ReShadePack" / "dxgi.dll").write_bytes(b"MZfake")
    (mods / "vulkan-1.dll").write_bytes(b"MZfake")
    (mods / "ZML" / "plugins").mkdir(parents=True)
    (mods / "ZML" / "plugins" / "outline.dll").write_bytes(b"MZfake")
    repo = mods / "SomeFixerSrc"
    (repo / ".git").mkdir(parents=True)
    (repo / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "main.rs").write_text("fn main(){}\n", encoding="utf-8")
    (repo / "tools").mkdir()
    (repo / "tools" / "build.bat").write_text("@echo off\n", encoding="utf-8")
    (mods / "MyTools").mkdir()
    (mods / "MyTools" / "fix.ps1").write_text("Write-Host 1\n", encoding="utf-8")
    (mods / "run_me.bat").write_text("@echo off\n", encoding="utf-8")
    (mods / "DISABLED_Junk").mkdir()
    (mods / "DISABLED_Junk" / "dxgi.dll").write_bytes(b"MZfake")

    before = {p: p.read_bytes() for p in mods.rglob("*") if p.is_file()}
    data = _audit(tmp_path, game_id="efmi", mods_root=str(mods))
    after = {p: p.read_bytes() for p in mods.rglob("*") if p.is_file()}
    assert before == after  # read-only

    by_rel = {(f["category"], f["rel_path"]) for f in data["foreign_content"]}
    assert ("proxy_dll", "ReShadePack/dxgi.dll") in by_rel
    assert ("proxy_dll", "vulkan-1.dll") in by_rel
    assert ("zml_plugin", "ZML/plugins/outline.dll") in by_rel
    assert ("source_repo", "SomeFixerSrc") in by_rel
    assert ("tool_folder", "MyTools") in by_rel
    assert ("tool_folder", "run_me.bat") in by_rel
    # nested tool folder inside a reported repo is not reported twice; mod scripts are fine
    assert not any(r.startswith("SomeFixerSrc/") for _, r in by_rel)
    assert not any(r.startswith("GoodMod") for _, r in by_rel)
    assert not any("DISABLED" in r for _, r in by_rel)
    for f in data["foreign_content"]:
        assert f["severity"] in ("error", "warning", "info")
        assert f["suggestion"]
        assert f["freeze_mod_writes"] is (f["category"] == "proxy_dll")
    assert data["foreign_content_counts"]["proxy_dll"] == 2
    assert data["freeze_mod_writes"] is True
    assert data["freeze_reasons"] == ["foreign_proxy_dll_in_mods"]


def test_foreign_content_non_proxy_findings_do_not_freeze(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _ini(mods / "GoodMod" / "mod.ini")
    (mods / "ZMLPlugin").mkdir(parents=True)
    (mods / "ZMLPlugin" / "zml_core.dll").write_bytes(b"MZfake")
    (mods / "web").mkdir()
    (mods / "web" / "package.json").write_text("{}", encoding="utf-8")
    data = _audit(tmp_path, game_id="efmi", mods_root=str(mods))
    cats = {f["category"] for f in data["foreign_content"]}
    assert cats == {"zml_plugin", "source_repo"}
    assert data["freeze_mod_writes"] is False


def test_proxy_dll_next_to_mod_ini_is_left_to_drm_gate(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _ini(mods / "PaidMod" / "mod.ini")
    (mods / "PaidMod" / "d3d11.dll").write_bytes(b"PRIVATE")
    data = _audit(tmp_path, game_id="gimi", mods_root=str(mods))
    assert [f["category"] for f in data["foreign_content"]] == ["custom_dll_in_mod"]
    assert data["freeze_mod_writes"] is False


def test_proxy_dll_freeze_only_for_real_mods_dir_and_opt_out(tmp_path: Path) -> None:
    downloads = tmp_path / "Downloads"
    (downloads / "pack").mkdir(parents=True)
    (downloads / "pack" / "dxgi.dll").write_bytes(b"MZfake")
    data = _audit(tmp_path, game_id="gimi", mods_root=str(downloads))
    assert data["foreign_content"][0]["category"] == "proxy_dll"
    assert data["freeze_mod_writes"] is False  # not a loader Mods dir -> report only

    mods = tmp_path / "Mods"
    (mods / "pack").mkdir(parents=True)
    (mods / "pack" / "dxgi.dll").write_bytes(b"MZfake")
    off = _audit(tmp_path, game_id="gimi", mods_root=str(mods), include_foreign_content=False)
    assert off["foreign_content"] == []
    assert off["freeze_mod_writes"] is False


def test_game_exe_dir_inside_mods_root_not_double_reported(tmp_path: Path) -> None:
    root = tmp_path / "Mods"
    game = root / "GameDir"
    game.mkdir(parents=True)
    (game / "d3d11.dll").write_bytes(b"STALE")
    data = _audit(tmp_path, game_id="efmi", mods_root=str(root), game_exe_dir=str(game))
    assert data["stale_game_dir_dlls"]
    assert data["foreign_content"] == []
    assert data["freeze_reasons"] == ["stale_game_dir_dlls"]


# ------------------------------------------------------------------ d3dx silent logs


def _probe(tmp_path: Path, d3dx: str) -> dict:
    loader = tmp_path / "XXMI"
    loader.mkdir(exist_ok=True)
    (loader / "d3dx.ini").write_text(d3dx, encoding="utf-8")
    ctx = ModfixContext(state_root=tmp_path / ".modfix")
    res = ctx.invoke("env_probe_host", {"game_id": "efmi", "loader_root": str(loader)})
    assert res["ok"] is True
    return res["data"]


def test_d3dx_show_warnings_and_log_level_reported_and_warned(tmp_path: Path) -> None:
    data = _probe(
        tmp_path,
        "[Include]\nexclude_recursive = DISABLED*\n[Logging]\n; show_warnings = 0\nshow_warnings = 1\nlog_level = debug\n",
    )
    flags = data["d3dx_flags"]
    assert flags["show_warnings"] == "1"
    assert flags["log_level"] == "debug"
    assert flags["show_warnings_section"].lower() == "logging"
    codes = {w["code"] for w in data["preflight_warnings"]}
    assert {"D3DX_SHOW_WARNINGS_ON", "D3DX_LOG_LEVEL_TOO_VERBOSE"} <= codes


def test_d3dx_silent_logs_ok_and_absent_keys_do_not_warn(tmp_path: Path) -> None:
    data = _probe(
        tmp_path,
        "[Include]\nexclude_recursive = DISABLED*\n[Logging]\nshow_warnings = 0\nlog_level = Warning\n",
    )
    codes = {w["code"] for w in data["preflight_warnings"]}
    assert "D3DX_SHOW_WARNINGS_ON" not in codes and "D3DX_LOG_LEVEL_TOO_VERBOSE" not in codes

    data2 = _probe(tmp_path, "[Include]\nexclude_recursive = DISABLED*\n")
    assert data2["d3dx_flags"]["show_warnings"] is None
    assert data2["d3dx_flags"]["log_level"] is None
    assert not any(
        w["code"].startswith("D3DX_SHOW") or w["code"].startswith("D3DX_LOG")
        for w in data2["preflight_warnings"]
    )


# ------------------------------------------------------------------ EFMI OutlineZero compat


def _efmi_layout(tmp_path: Path, main_ini: str) -> tuple[Path, Path]:
    loader = tmp_path / "EFMI"
    _ini(loader / "Core" / "EFMI" / "main.ini", main_ini)
    mods = loader / "Mods"
    _ini(mods / "OutlineZero" / "OutlineZero.ini")
    return loader, mods


def _compat(data: dict) -> dict:
    return next(c for c in data["core_compat_checks"] if c["id"] == "efmi_outlinezero_v102")


def test_efmi_outlinezero_guard_missing_is_warning(tmp_path: Path) -> None:
    loader, mods = _efmi_layout(
        tmp_path,
        "[ShaderOverrideX]\n; if $current_ps != 100000 && $current_vs != 100000\nif $current_ps != 100000\nendif\n",
    )
    before = (loader / "Core" / "EFMI" / "main.ini").read_bytes()
    data = _audit(tmp_path, game_id="efmi", mods_root=str(mods), loader_root=str(loader))
    chk = _compat(data)
    assert chk["status"] == "missing"
    assert chk["code"] == "EFMI_MAIN_INI_OUTLINEZERO_COMPAT_MISSING"
    assert chk["severity"] == "warning"
    assert chk["triggered_by"]
    assert data["core_compat_warnings"]
    assert data["freeze_mod_writes"] is False  # compat warning never freezes
    assert (loader / "Core" / "EFMI" / "main.ini").read_bytes() == before


def test_efmi_outlinezero_guard_present_ok_and_untriggered(tmp_path: Path) -> None:
    loader, mods = _efmi_layout(
        tmp_path,
        "[CommandListX]\nif   $current_ps!=100000 &&  $current_vs != 100000\n  run = CommandListY\nendif\n",
    )
    data = _audit(tmp_path, game_id="efmi", mods_root=str(mods), loader_root=str(loader))
    assert _compat(data)["status"] == "ok"

    # Mods without OutlineZero -> not applicable (no loader_root: Core found as Mods sibling)
    shutil.rmtree(mods / "OutlineZero")
    _ini(mods / "Char" / "mod.ini")
    data2 = _audit(tmp_path, game_id="efmi", mods_root=str(mods))
    assert _compat(data2)["status"] == "not_applicable"

    # Non-EFMI game without an EFMI core file -> check skipped entirely
    other = tmp_path / "Other" / "Mods"
    _ini(other / "OutlineZero" / "x.ini")
    data3 = _audit(tmp_path, game_id="gimi", mods_root=str(other))
    assert data3["core_compat_checks"] == []


def test_efmi_outlinezero_core_missing_is_unknown(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _ini(mods / "OutlineZero_v1.0.2" / "mod.ini")
    data = _audit(tmp_path, game_id="efmi", mods_root=str(mods))
    assert _compat(data)["status"] == "unknown_core_file_missing"


# ------------------------------------------------------------------ DISABLED* single files (invariant #5)


def test_disabled_proxy_and_foreign_files_are_skipped_any_case_any_depth(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _ini(mods / "GoodMod" / "mod.ini")
    (mods / "ReShadePack").mkdir(parents=True)
    (mods / "ReShadePack" / "DISABLED_dxgi.dll").write_bytes(b"MZfake")  # user-disabled proxy
    (mods / "disabled_vulkan-1.dll").write_bytes(b"MZfake")  # root, lower-case prefix
    (mods / "Deep" / "a" / "b").mkdir(parents=True)
    (mods / "Deep" / "a" / "b" / "Disabled-d3d11.dll").write_bytes(b"MZfake")
    (mods / "Deep" / "a" / "disabled_sub" / "x").mkdir(parents=True)
    (mods / "Deep" / "a" / "disabled_sub" / "x" / "dxgi.dll").write_bytes(b"MZfake")
    (mods / "ZML").mkdir()
    (mods / "ZML" / "DISABLED_zml_core.dll").write_bytes(b"MZfake")
    (mods / "Loose").mkdir()
    (mods / "Loose" / "DISABLED_native.dll").write_bytes(b"MZfake")
    (mods / "DISABLED_run_me.bat").write_text("@echo off\n", encoding="utf-8")
    (mods / "OldTools").mkdir()
    (mods / "OldTools" / "DISABLED_fix.ps1").write_text("Write-Host 1\n", encoding="utf-8")

    before = {p: p.read_bytes() for p in mods.rglob("*") if p.is_file()}
    data = _audit(tmp_path, game_id="efmi", mods_root=str(mods))
    after = {p: p.read_bytes() for p in mods.rglob("*") if p.is_file()}
    assert before == after  # read-only, nothing renamed back

    assert data["foreign_content"] == [], data["foreign_content"]
    assert data["foreign_content_counts"] == {}
    assert data["freeze_mod_writes"] is False
    assert data["freeze_reasons"] == []


def test_disabled_singleton_ini_copies_are_not_counted(tmp_path: Path) -> None:
    mods = tmp_path / "Mods"
    _ini(mods / "A" / "RabbitFX.ini")
    _ini(mods / "B" / "disabled_RabbitFX.ini")  # user disabled the second copy
    _ini(mods / "C" / "lib" / "DISABLED_RabbitFX.ini")
    _ini(mods / "D" / "Disabled_ORFix.ini")  # any-copy lib, but disabled
    _ini(mods / "E" / "x" / "DISABLED_Old" / "ORFix.ini")  # inside a DISABLED folder at depth
    data = _audit(tmp_path, game_id="gimi", mods_root=str(mods))
    assert data["singleton_violations"] == {}, data["singleton_findings"]
    assert data["singleton_findings"] == []
    assert data["freeze_mod_writes"] is False

    # Re-enabling the second copy brings the duplicate back (control).
    _ini(mods / "B" / "RabbitFX.ini")
    data2 = _audit(tmp_path, game_id="gimi", mods_root=str(mods))
    assert set(data2["singleton_violations"]) == {"rabbitfx"}
    files = data2["singleton_violations"]["rabbitfx"]
    assert sorted(Path(f).relative_to(mods).as_posix() for f in files) == [
        "A/RabbitFX.ini",
        "B/RabbitFX.ini",
    ]
    assert "singleton_violations" in data2["freeze_reasons"]


def test_disabled_ini_does_not_trigger_core_compat(tmp_path: Path) -> None:
    loader = tmp_path / "Loader"
    _ini(loader / "Core" / "EFMI" / "main.ini", "[CommandListX]\nif $current_ps != 1\nendif\n")
    mods = loader / "Mods"
    _ini(mods / "Pack" / "DISABLED_OutlineZero.ini")
    data = _audit(tmp_path, game_id="efmi", mods_root=str(mods), loader_root=str(loader))
    chk = next(c for c in data["core_compat_checks"] if c["id"] == "efmi_outlinezero_v102")
    assert chk["status"] == "not_applicable"
    assert chk["triggered_by"] == []


def test_disabled_mod_ini_still_marks_folder_as_mod(tmp_path: Path) -> None:
    """A mod folder whose only INI the user disabled is still a mod folder, not a tool or loose DLL."""
    mods = tmp_path / "Mods"
    (mods / "Char").mkdir(parents=True)
    _ini(mods / "Char" / "DISABLED_Char.ini")
    (mods / "Char" / "dxgi.dll").write_bytes(b"MZfake")
    (mods / "Char" / "helper.dll").write_bytes(b"MZfake")
    (mods / "Char" / "remap.py").write_text("print(1)\n", encoding="utf-8")
    data = _audit(tmp_path, game_id="gimi", mods_root=str(mods))
    by_rel = {(f["category"], f["rel_path"]) for f in data["foreign_content"]}
    assert by_rel == {("custom_dll_in_mod", "Char/dxgi.dll")}
    assert data["freeze_mod_writes"] is False


def test_disabled_builtin_copy_not_listed_as_builtin_file(tmp_path: Path) -> None:
    loader = tmp_path / "ZZMI"
    _ini(loader / "Core" / "ZZMI" / "Libraries" / "DISABLED_SlotFix.ini")
    mods = loader / "Mods"
    _ini(mods / "Lib" / "SlotFix.ini")
    data = _audit(tmp_path, game_id="zzmi", mods_root=str(mods), loader_root=str(loader))
    fnd = next(f for f in data["singleton_findings"] if f["lib_id"] == "slotfix")
    assert fnd["builtin_files_found"] == []

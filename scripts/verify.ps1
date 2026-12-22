<#
.SYNOPSIS
    Quiet backpressure verification gate for modfix-mcp (Python + Ruff + Doctor + optional Rust/Parity).
    Prints compact 1-line PASS summaries to save AI context tokens; dumps concise details only on FAIL.
    Compatible with Windows PowerShell 5.1 and PowerShell 7+.
#>
[CmdletBinding()]
param(
    [switch]$Rust,
    [switch]$Parity,
    [switch]$RebuildNative,
    [switch]$Full
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($Full) {
    $Rust = $true
    $Parity = $true
}
if ($RebuildNative) {
    $Rust = $true
    $Parity = $true
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    throw "venv python.exe not found at '$PythonExe'. Run 'uv sync --extra dev --extra native' first."
}

$pyCode = @'
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

repo = pathlib.Path(sys.argv[1])
do_rust = sys.argv[2] == "1"
do_parity = sys.argv[3] == "1"
do_rebuild = sys.argv[4] == "1"

uv = shutil.which("uv") or "uv"
cargo = shutil.which("cargo")
failures = []

def run(cmd, env=None):
    return subprocess.run(
        cmd,
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )

if do_rebuild:
    # Pre-flight Windows .pyd lock guard: prevent uv pip --force-reinstall from deleting
    # _modfix_native/__init__.py before failing with os error 5 on a locked .pyd.
    pkg_dir = repo / ".venv" / "Lib" / "site-packages" / "_modfix_native"
    locked = []
    if pkg_dir.exists():
        for pyd in pkg_dir.glob("*.pyd"):
            try:
                with open(pyd, "r+b"):
                    pass
            except PermissionError:
                locked.append(pyd.name)
    if locked:
        print(f"[FAIL] maturin develop pre-flight: Windows lock active on {', '.join(locked)}")
        print("[HINT] A running modfix-mcp MCP server (Antigravity / Gemini CLI / Claude) has _modfix_native loaded. Stop that server before running -RebuildNative (aborted early to keep .venv intact).")
        raise SystemExit(1)

    r = run([uv, "run", "maturin", "develop", "--manifest-path", "crates/modfix-py/Cargo.toml"])
    if r.returncode != 0:
        out = (r.stdout + "\n" + r.stderr).strip()
        print("[FAIL] maturin develop")
        print(out[-1800:])
        raise SystemExit(1)
    print("[PASS] maturin develop (_modfix_native rebuilt)")

# 1. Pytest (default backend)
r = run([uv, "run", "--no-sync", "pytest", "-q", "--tb=short"])
combined = (r.stdout + "\n" + r.stderr).strip()
summary = next((ln.strip() for ln in reversed(combined.splitlines()) if ln.strip()), "done")
if r.returncode != 0:
    print(f"[FAIL] pytest: {summary}")
    print(combined[-2000:])
    failures.append("pytest")
else:
    print(f"[PASS] pytest ({summary})")

# 2. Ruff lint
r = run([uv, "run", "--no-sync", "ruff", "check", "python", "tests"])
if r.returncode != 0:
    print("[FAIL] ruff")
    print((r.stdout + "\n" + r.stderr).strip()[-1500:])
    failures.append("ruff")
else:
    print("[PASS] ruff (0 errors)")

# 3. Doctor + stray .modfix guard
modfix_existed = (repo / ".modfix").exists()
r = run([uv, "run", "--no-sync", "modfix-mcp", "doctor"])
if r.returncode != 0:
    print("[FAIL] doctor")
    print((r.stdout + "\n" + r.stderr).strip()[-1000:])
    failures.append("doctor")
else:
    try:
        info = json.loads(r.stdout)
        backend = info.get("native_bridge", {}).get("backend")
        total = info.get("registered_tools_total")
        active = info.get("default_active_tools")
        packs = len(info.get("game_rule_packs", []))
        stray_created = (not modfix_existed) and (repo / ".modfix").exists()
        if total != 34 or active != 30 or packs != 5 or stray_created:
            print(f"[FAIL] doctor invariant: backend={backend} tools={total}/{active} packs={packs} stray_modfix={stray_created}")
            failures.append("doctor")
        else:
            print(f"[PASS] doctor (backend={backend}, tools={total}/{active}, rules={packs}, no stray .modfix)")
    except Exception as exc:
        print(f"[FAIL] doctor invalid JSON: {exc}")
        failures.append("doctor")

# 4. Optional Python-fallback parity check
if do_parity:
    r = run([
        uv, "run", "--no-sync", "python", "-c",
        "import sys; sys.modules['_modfix_native'] = None; import pytest; raise SystemExit(pytest.main(['-q', '--tb=short']))",
    ])
    combined = (r.stdout + "\n" + r.stderr).strip()
    summary = next((ln.strip() for ln in reversed(combined.splitlines()) if ln.strip()), "done")
    if r.returncode != 0:
        print(f"[FAIL] pytest (python_fallback parity): {summary}")
        print(combined[-2000:])
        failures.append("parity")
    else:
        print(f"[PASS] pytest python_fallback parity ({summary})")

# 5. Optional Rust workspace check + test + zero-warning gate
if do_rust:
    if not cargo:
        print("[SKIP] cargo not found in PATH")
    else:
        rc = run([cargo, "check", "--workspace", "--all-targets"])
        c_out = (rc.stdout + "\n" + rc.stderr).strip()
        warnings = [ln for ln in c_out.splitlines() if ln.lstrip().startswith("warning:")]
        if rc.returncode != 0 or warnings:
            print(f"[FAIL] cargo check (rc={rc.returncode}, warnings={len(warnings)})")
            print(c_out[-1800:])
            failures.append("cargo_check")
        else:
            rt = run([cargo, "test", "--workspace", "--quiet"])
            t_out = (rt.stdout + "\n" + rt.stderr).strip()
            passed = sum(int(m) for m in re.findall(r"(\d+)\s+passed", t_out))
            failed = sum(int(m) for m in re.findall(r"(\d+)\s+failed", t_out))
            if rt.returncode != 0 or failed > 0:
                print(f"[FAIL] cargo test ({passed} passed, {failed} failed)")
                print(t_out[-1800:])
                failures.append("cargo_test")
            else:
                print(f"[PASS] cargo workspace ({passed} passed, 0 warnings)")

if failures:
    raise SystemExit(1)
'@

$fRust = if ($Rust) { "1" } else { "0" }
$fParity = if ($Parity) { "1" } else { "0" }
$fRebuild = if ($RebuildNative) { "1" } else { "0" }

& $PythonExe -c $pyCode $RepoRoot $fRust $fParity $fRebuild
exit $LASTEXITCODE

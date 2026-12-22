<#
.SYNOPSIS
    Zero-token local workspace steward audit for modfix-mcp.
    Checks git hygiene, stray files, context-file byte budgets, skill SDO compliance, and license hygiene.
    Compatible with Windows PowerShell 5.1 and PowerShell 7+.
#>
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    throw "venv python.exe not found at '$PythonExe'."
}

$pyCode = @'
import pathlib
import re
import subprocess
import sys

repo = pathlib.Path(sys.argv[1])
issues = []

# 1. Git summary
g = subprocess.run(
    ["git", "status", "--short", "--branch"],
    cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace"
)
lines = g.stdout.splitlines() if g.returncode == 0 else []
branch = lines[0] if lines else "(unknown)"
dirty = [ln for ln in lines[1:] if ln.strip()]
head = subprocess.run(
    ["git", "log", "-1", "--oneline"],
    cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace"
).stdout.strip()
print(f"[GIT] {branch} | HEAD={head} | dirty={len(dirty)}")

# 2. Stray junk scan (excluding .git, .venv, target, caches)
skip_dirs = {".git", ".venv", "target", "__pycache__", ".pytest_cache", ".ruff_cache"}
strays = []
for name in (".modfix", ".gemini-handoff", "skipped-mods.json"):
    if (repo / name).exists():
        strays.append(name)
for p in repo.rglob("*"):
    if any(part in skip_dirs for part in p.parts):
        continue
    if p.is_file() and (p.suffix in {".bak", ".bak_panel", ".tmp"} or p.name.endswith(".rs.bk")):
        strays.append(str(p.relative_to(repo)))
if strays:
    issues.append(f"Stray workspace files: {', '.join(strays)}")
    print(f"[WARN] strays: {', '.join(strays)}")
else:
    print("[PASS] workspace clean (no .modfix / .bak / .tmp / stray artifacts)")

# 3. Context budget guardrails
budgets = [
    ("AGENTS.md", 3000),
    ("GEMINI.md", 600),
    ("docs/handoff.md", 4000),
]
budget_parts = []
for rel, cap in budgets:
    fp = repo / rel
    if not fp.exists():
        issues.append(f"Missing {rel}")
        budget_parts.append(f"{rel}=MISSING")
        continue
    sz = fp.stat().st_size
    tag = "OK" if sz <= cap else "OVER"
    if sz > cap:
        issues.append(f"{rel} exceeds budget ({sz}B > {cap}B)")
    budget_parts.append(f"{rel}={sz}B/{cap}B({tag})")
print("[BUDGET] " + " | ".join(budget_parts))

# 4. Workspace skills SDO & size audit
skills_dir = repo / ".agents" / "skills"
skill_files = sorted(skills_dir.glob("*/SKILL.md")) if skills_dir.exists() else []
skill_ok = True
for sf in skill_files:
    sz = sf.stat().st_size
    txt = sf.read_text(encoding="utf-8")
    fm = re.match(r"^---\s*\n(.*?)\n---\s*\n", txt, re.S)
    desc_ok = bool(fm and re.search(r"description:\s*(>-\s*\n\s*)?Use when\b", fm.group(1)))
    if sz > 3000:
        issues.append(f"Skill {sf.parent.name} too large ({sz}B > 3000B)")
        skill_ok = False
    if not desc_ok:
        issues.append(f"Skill {sf.parent.name} description must start with 'Use when...'")
        skill_ok = False
total_skill_bytes = sum(f.stat().st_size for f in skill_files)
print(f"[SKILLS] count={len(skill_files)}, total={total_skill_bytes}B (~{total_skill_bytes//4} tok), sdo={'OK' if skill_ok else 'FAIL'}")

# 5. License inventory check
forbidden = ("GPL-3.0", "AGPL-3.0", "CC BY-NC-ND", "GPLv3", "AGPLv3")
lic_ok = True
for rel in ("licenses/python-dependencies.txt", "licenses/cargo-dependencies.txt"):
    fp = repo / rel
    if not fp.exists():
        issues.append(f"Missing {rel}")
        lic_ok = False
        continue
    for ln in fp.read_text(encoding="utf-8").splitlines():
        s = ln.strip()
        if s and not s.startswith("#") and any(b in s for b in forbidden):
            issues.append(f"Forbidden license in {rel}: {s}")
            lic_ok = False
print(f"[LICENSE] MIT core inventories={'OK' if lic_ok else 'FAIL'}")

if issues:
    print("[AUDIT FAIL]")
    for item in issues:
        print(f"  - {item}")
    raise SystemExit(1)
print("[AUDIT PASS] All workspace steward guardrails satisfied.")
'@

& $PythonExe -c $pyCode $RepoRoot
exit $LASTEXITCODE

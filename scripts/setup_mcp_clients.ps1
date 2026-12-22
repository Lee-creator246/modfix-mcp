<#
.SYNOPSIS
    Safely registers the local modfix-mcp stdio server into Gemini CLI, Antigravity,
    Claude Desktop, and Claude Code (if installed) without overwriting existing settings.
    Compatible with both Windows PowerShell 5.1 and PowerShell 7+.
#>
[CmdletBinding()]
param(
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot  = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ModfixExe = Join-Path $RepoRoot ".venv\Scripts\modfix-mcp.exe"
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$StateRoot = Join-Path $RepoRoot ".modfix"

if (-not (Test-Path $ModfixExe)) {
    throw "modfix-mcp.exe not found at '$ModfixExe'. Run 'uv sync --extra dev --extra native' first."
}
if (-not (Test-Path $PythonExe)) {
    throw "venv python.exe not found at '$PythonExe'."
}

$pyCode = @'
import json
import os
import pathlib
import shutil
import sys

modfix_exe, state_root, dry_run_flag = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
entry = {"command": modfix_exe, "args": ["serve", "--state-root", state_root]}

user_profile = pathlib.Path(os.environ["USERPROFILE"])
appdata = pathlib.Path(os.environ["APPDATA"])

targets = [
    ("Gemini CLI", user_profile / ".gemini" / "settings.json"),
    ("Antigravity", user_profile / ".gemini" / "config" / "mcp_config.json"),
    ("Claude Desktop", appdata / "Claude" / "claude_desktop_config.json"),
]

claude_code = user_profile / ".claude.json"
if claude_code.exists():
    targets.append(("Claude Code", claude_code))

for name, p in targets:
    data = {}
    if p.exists():
        raw = p.read_text(encoding="utf-8-sig").strip()
        if raw:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError(f"{p} is not a JSON object")
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers["modfix-mcp"] = entry

    if dry_run_flag:
        print(f"[DRY-RUN] {name} -> {p}")
        continue

    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        shutil.copy2(p, p.with_suffix(p.suffix + ".bak"))
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[OK] {name} -> {p}")
'@

$dryFlag = if ($DryRun) { "1" } else { "0" }
& $PythonExe -c $pyCode $ModfixExe $StateRoot $dryFlag
if ($LASTEXITCODE -ne 0) {
    throw "Failed to update MCP client configuration."
}

Write-Host ""
Write-Host "Server command: $ModfixExe serve --state-root $StateRoot" -ForegroundColor Cyan
if (-not $DryRun) {
    Write-Host "Restart Gemini CLI / Antigravity / Claude Desktop to load modfix-mcp." -ForegroundColor Green
}

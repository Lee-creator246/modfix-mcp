---
name: modfix-hybrid-handoff
description: Use when handing off development between Antigravity and Gemini, updating docs/handoff.md, starting a fresh session on modfix-mcp, or auditing workspace hygiene and context bloat.
---

# Antigravity ↔ Gemini Hybrid Handoff

## Session Start (Low-Token Protocol)
1. Read `docs/handoff.md` only (`AGENTS.md` is auto-loaded; `GEMINI.md` points to it).
2. Do NOT bulk-read `docs/architecture.md`, `docs/mcp-contracts.md`, or `docs/tool-inventory.md` unless editing architecture, contracts, or an unfamiliar tool family.
3. Run `git status --short` before editing to confirm the other agent left a clean tree.

## Required Handoff Card Contract (`docs/handoff.md`, MUST stay <= 4 KB)
Update `docs/handoff.md` with ONLY these 5 sections in order:
1. **Quick Start** (1-line prompt + `.\scripts\verify.ps1`)
2. **Live Baseline** (compact table: HEAD commit, Python/Rust versions, test counts, backend)
3. **Open Backlog** (ONLY unfinished items; never keep `[x]` history—git log owns history)
4. **Active Caveats** (only current blockers/uncommitted notes; do NOT duplicate `AGENTS.md`)
5. **Reference Pointers** (links to `docs/tool-inventory.md`, `docs/architecture.md`, `docs/mcp-contracts.md`)

Keep `GEMINI.md` pointer-only (`<= 600 B`) so Antigravity does not double-load rules every turn.

## Pre-Handoff Gate
```powershell
.\scripts\verify.ps1 -Full
.\scripts\steward_audit.ps1
```
Commit clean changes before switching agents.

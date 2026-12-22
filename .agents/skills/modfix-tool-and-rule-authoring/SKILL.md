---
name: modfix-tool-and-rule-authoring
description: Use when adding or modifying modfix-mcp MCP tools (f0–f7), 3DMigoto/XXMI game rule packs (GIMI/SRMI/ZZMI/WWMI/EFMI), CST INI patchers, binary/DXBC/DXIL/DDS inspectors, PowerShell helper scripts, or MCP contract tests.
---

# Tool & Rule Authoring (`modfix-mcp`)

## Wiring Map (Avoid Multi-File Discovery)
| Concern | Exact Path |
| :--- | :--- |
| Tool handlers (F0–F7) | `python/modfix_mcp/tools/f0_env.py` … `f7_verify.py` |
| Registration & default families | `python/modfix_mcp/registry.py` (34 total, 30 default; `dump` OFF) |
| Server scoping & envelope | `python/modfix_mcp/server.py`, `contracts.py`, `evidence.py` |
| Declarative game/keybind/manager rules | `rules/games/{gimi,srmi,zzmi,wwmi,efmi}.json`, `rules/keybinds/default_reserved.json`, `rules/managers/known_markers.json` |
| Deep tool inventory (read only if needed) | `docs/tool-inventory.md`, `docs/mcp-contracts.md` |

## Non-Obvious Domain Landmines
1. **CST-only INI edits**: Mutate INI through `cst_engine.py` line structures—never `re.sub`. Preserve UTF-8 BOM, CRLF/LF, inline `;`, bracketed LHS (`Pool.t[0]`), `.125` floats, and raw `ShaderRegex.*` blocks.
2. **Dry-run staging**: F5 binary/texture planners write ONLY to `.modfix/sessions/<sid>/staged_blobs/<sha256>.bin`, set `requires_human_confirm=True`, and leave user files untouched. Only F6 (`tx_apply_patch`/`tx_rollback`) mutates disk.
3. **DXBC `RDEF` layout**: `D3D11_SHADER_INPUT_BIND_DESC` is 32 B (`8×uint32`); `NumSamples` is index 4, `BindPoint` is index 5 (offset 20).
4. **EFMI ShapeKey buffer**: `batch_configs` is strictly 560 B (`(2 + 33) * 16`).
5. **Lazy `EvidenceStore`**: Read-only commands (`modfix-mcp doctor`) must never create a `.modfix/` folder in CWD.
6. **Windows `.ps1` scripts**: Delegate JSON/path array logic to `.venv\Scripts\python.exe` to avoid PowerShell 5.1 comma/concatenation precedence bugs.

## Verification
Run `.\scripts\verify.ps1` (quiet summary) instead of verbose `uv run pytest -v`.

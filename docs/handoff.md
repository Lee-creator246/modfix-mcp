# modfix-mcp Live Handoff Card (Antigravity ↔ Gemini)

> **Updated**: 2026-12-31 | **Repo**: `modfix-mcp` (MIT Core, Rust + Python) | **Hard Cap**: `<= 4 KB` (full inventory: `docs/tool-inventory.md`).

## 1. Quick Start
Read only `docs/handoff.md` at session start (`AGENTS.md` auto-loads; `GEMINI.md` points to it).
```text
请阅读 docs/handoff.md，运行 `.\scripts\verify.ps1` 确认基线（不要批量读取其他 docs/），然后继续推进：[目标任务]
```

## 2. Live Baseline
| Check | Current State |
| :--- | :--- |
| **Product Status** | Real-World Hardened AI Mod Repair/Optimization/Keybind/3D-Viewer Engine v0.2 (`37/37` MCP tools + CLI) |
| **Python / uv** | Python `3.14.9`, `uv` + `.venv` synced (`dev` + `native`/`maturin` + optional `Pillow` MIT-CMU) |
| **Native Rust** | `rust_pyo3` active (`rustc 1.100.1`, `pyo3 0.27.2`, 6 crates, **0 warnings**) |
| **Test Gate** | `441/441` pytest (`python_fallback`; native parity via CI), `0` ruff errors, `15/15` cargo tests; GitHub CI runs ubuntu + windows |
| **MCP Registry** | `37` registered / `30` default active (`dump` OFF, incl. 3 hash-migration tools); counts live only in `scripts/ci_doctor_check.py`; 5 game packs + 5 catalogs + `rules/shader_registry/efmi.json` + keybind red lines v2 + `rules/managers/env_rules.json` |
| **CLI Commands** | `doctor`, `tools-check`, `serve`, `diagnose`, `repair`, `batch [--incremental --force]`, `rollback [--force]`, `harvest [--fast]`, `keybinds [--mod-verified]`, `optimize`, `render-preview`, `viewer`, `migrate snapshot/propose/promote` |
| **Real-World Validated** | Built & verified interactive WebGL2 Before/After 3D viewer across real EFMI/ZZMI/SRMI mods (external harvested catalogs kept outside git) |

## 3. Open Backlog
- [ ] **Optional portable open-source binaries**: Drop MIT/BSD tools (`texconv`, `texdiag`, `dxc`, `flip-evaluator`, safe non-4.2 `blender`) into `.tools/` or `tools_config.json` (inspect via `modfix-mcp tools-check`).
- [ ] **Optional Blender headless real-mesh lab run**: Once a non-4.2 Blender portable binary is placed in `.tools/`, run end-to-end `patch_plan_mesh_blender` weight-normalization/VG-remap checks on local test copies.
- [ ] **Optional deep Rust upgrades**: Wire native `tree-sitter-migoto` (NEVER WASM), `rusty_dds`/`bcn-decode` pixel decoding, and optional `modfix-tx` PyO3 bridge; requires stopping live MCP server processes locking `_modfix_native*.pyd` before `.\scripts\verify.ps1 -RebuildNative`.

## 4. Active Caveats
- 2026-12-31 repair-record pass: new ops/diagnostics listed in `docs/mcp-contracts.md` §5; `remap_keybinds` needs `mod_verified=true`.
- While Antigravity/Gemini CLI keeps `modfix-mcp serve` loaded, Windows holds a lock on `.venv/.../_modfix_native*.pyd` (`verify.ps1 -RebuildNative` aborts safely before touching `.venv`). Pure Python + `cargo test` (`verify.ps1 -Full`) work without stopping MCP servers.
- External repair databases (`catalogs_config.json` / `MODFIX_CATALOGS_DIR`) stay outside git to keep the repo lightweight and free of personal paths or mod folder names.

## 5. Reference Pointers
- Canonical rules & 9 invariants: `AGENTS.md` (`GEMINI.md` pointer)
- 37-tool matrix, module map & MCP client paths: `docs/tool-inventory.md`
- Architecture & closed-loop flow: `docs/architecture.md` | JSON schemas: `docs/mcp-contracts.md`
- Verification gates: `.\scripts\verify.ps1` (`-Full` / `-RebuildNative`) & `.\scripts\steward_audit.ps1`
- Project skills: `.agents/skills/{modfix-rust-python-bridge,modfix-tool-and-rule-authoring,modfix-hybrid-handoff}/SKILL.md`

# modfix-mcp Architecture

`modfix-mcp` adapts the **`morluto/rea`** MCP architecture to automated game Mod diagnostics and repair, targeting the **3DMigoto / XXMI** ecosystem (**GIMI, SRMI, ZZMI, WWMI, EFMI**) in P0/P1 and extending to UE / Unity / RE Engine / Creation Engine in P2.

## 1. Hybrid Rust + Python Split

| Layer | Language | Responsibility |
| :--- | :--- | :--- |
| **Native Engine** (`crates/modfix-*`) | Rust (MIT) | Lossless INI CST (`tree-sitter-migoto` native binding), binary `.buf`/`.ib`/560B ShapeKey inspector, cross-platform DDS/BCn header & mip0/1/2 CRC32C inspector (`rusty_dds`/`bcn-decode`), DXBC/DXIL (`d3dasm`/`Kalmarv/dx`), content-addressed Staging/Snapshot/Rollback transaction engine. |
| **PyO3 Bridge** (`crates/modfix-py`) | Rust + `maturin` | Exposes `_modfix_native` Python extension module with zero-copy byte inspection and JSON/struct handoff. |
| **MCP Orchestration** (`python/modfix_mcp`) | Python 3.11+ (MIT) | MCP stdio Server, Tool Family Scoping router, 16 KB Evidence Store + projection cursor, declarative per-game JSON rule evaluation, `AGRemap` (Apache-2.0) interop, external subprocess/MCP bridges (`ProjectBunny`, `DirectXTex`, `rdc-cli`, `pix-mcp`, multi-version headless Blender). |

## 2. Scoped Tool Families (8 Families, 32 Tools)

- **F0 (`env`)** [Default ON]: `mcp_scope_tools`, `evidence_query`, `env_probe_host`, `env_audit_core_libs`
- **F1 (`scan`)** [Default ON]: `mod_scan_workspace`, `mod_parse_runtime_log`, `mod_diagnose_and_plan`, `mod_batch_audit`
- **F2 (`ini`)** [Default ON]: `ini_parse_cst`, `ini_lint_static`, `ini_audit_conflicts`
- **F3 (`static_assets`)** [Default ON]: `hash_lookup_catalog`, `catalog_harvest_verified`, `buf_inspect_binary`, `tex_inspect_dds`, `shader_inspect_bytecode`
- **F4 (`dump`)** [On-demand P1]: `dump_parse_frame_analysis`, `dump_match_geometry`, `shader_diff_layout`, `runtime_probe_bridge`, `catalog_snapshot_resources`, `catalog_propose_migrations`, `catalog_promote_migrations`
- **F5 (`patch_plan`)** [Default ON]: `patch_plan_ini`, `patch_plan_buffer`, `patch_plan_texture`, `patch_plan_mesh_blender`
- **F6 (`tx`)** [Default ON — **ONLY write gate**]: `tx_apply_patch`, `tx_rollback`, `tx_list_history`
- **F7 (`verify_ext`)** [Default ON]: `verify_static_gate`, `verify_visual_offline`, `verify_render_preview`, `asset_extract_reference`, `engine_patch_adapter`

## 3. Closed-Loop Repair Flow

```mermaid
flowchart TD
    A["Env & Core Gate\nenv_probe_host + env_audit_core_libs"] --> B{"Env/Core issue or\nMajor-Patch Cooldown?"}
    B -- "Yes" --> B1["Freeze Mod Writes\nReport Host/Core Action"]
    B -- "No" --> C["Scan & Inventory\nmod_scan_workspace + mod_parse_runtime_log"]
    C --> D{"DRM / Encrypted /\nCustom DLL?"}
    D -- "Yes" --> D1["Abort: unsupported_drm_protected"]
    D -- "No" --> E["Static Diagnosis\nF2 CST/Lint/Conflicts + F3 Hash/Buf/DDS/Shader"]
    E --> F{"Sufficient Static Evidence?"}
    F -- "No" --> G["Activate F4 Dump/Reference Evidence"]
    G --> H["Dry-Run Patch Plan (F5)"]
    F -- "Yes" --> H
    H --> I{"NO_OP or Needs\nHuman Confirm?"}
    I -- "NO_OP" --> I1["Skip (Already Fixed)"]
    I -- "Needs Confirm" --> I2["Return Diff & Wait for Approval"]
    I -- "Auto" --> J["Atomic Staging Apply (tx_apply_patch)"]
    I2 -- "Approved" --> J
    J --> K["Static Verification Gate (verify_static_gate)"]
    K --> L{"Passed?"}
    L -- "No" --> R["Atomic Rollback (tx_rollback)"]
    L -- "Yes" --> V["Offline Visual / In-Game Check\nrender_verified stays false until confirmed"]
    V -- "Failed" --> R
```

## 4. Top 10 Guarded Traps

1. Never compile `tree-sitter-migoto` to WASM (16 GB+ OOM); always use native bindings.
2. Enforce 16 KB response budget + `evidence_query` projection (prevents REA #1065 bloat).
3. Enforce `before_sha256` / `idempotency_key` on every mutation (prevents double VG remap & flip-script reversal).
4. Parse multi-file directory trees and respect file-local `CommandList` variable scope.
5. Never use `texture2ddecoder` for BC6H HDR validation (spec bugs verified by `bcn-decode`).
6. Run headless Blender via isolated multi-version subprocesses (never `bpy.app.timers` under `-b`).
7. Gate on GPU vendor (Intel EFMI `RWStructuredBuffer stride=16`), GI DCR, Linux Proton `d3dcompiler`, and 12–30h major-patch cooldown.
8. Whitelist host manager metadata (`.JASM_*`, `nhd.json`, `_emm_notes.json`, `_MANAGED_`, `EFMI-MCP`, `DISABLED*`).
9. Strictly isolate GPL/AGPL/CC-BY-NC-ND tools out of the MIT core; never auto-run unverified `.exe`.
10. Separate `static_verified` from `render_verified`.

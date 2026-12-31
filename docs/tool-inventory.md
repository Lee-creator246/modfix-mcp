# modfix-mcp Static Tool & Module Inventory (Read On Demand)

> **Purpose**: Reference map for all 37 MCP tools, Python/Rust modules, CLI commands, and local MCP client bindings. Start fresh sessions with `docs/handoff.md`.

---

## 1. 37 Tools Status Matrix (37 / 37 Complete)

### F0: `env` (Default ON, protected from disable)
- [x] `mcp_scope_tools` (`tools/f0_env.py`) — Runtime tool-family toggle enforced by `server.py`.
- [x] `evidence_query` (`tools/f0_env.py` + `evidence.py`) — Paginated `list_key` / `fields` / `offset` / `limit` / `max_bytes` reader with SHA-256 verification.
- [x] `env_probe_host` (`tools/f0_env.py`) — CST-based `d3dx.ini` audit, read-only Windows GPU vendor probe, Proton/Linux check, WWMI `delay < 500ms` & GIMI DCR warnings.
- [x] `env_audit_core_libs` (`tools/f0_env.py`) — Stray game-dir DLL/INI detector and duplicate singleton lib audit (`ORFix`/`RabbitFX`/`TexFx`/`EFMITTL`/`SlotFix`), skipping `DISABLED*` & manager markers.

### F1: `scan` (Default ON)
- [x] `mod_scan_workspace` (`tools/f1_scan.py`) — Asset inventory, DRM/private DLL/obfuscated INI abort (`unsupported_drm_protected`), encrypted archive & non-idempotent artifact detection, manager whitelist, intrusive tag check, game inference.
- [x] `mod_parse_runtime_log` (`tools/f1_scan.py`) — Slices latest reload block, categorizes 7 error/crash classes, flags Proton `Z:\` & `d3dcompiler`.
- [x] `mod_diagnose_and_plan` (`tools/f1_scan.py` + `orchestrator.py`) — Single-call read-only/dry-run orchestrator chaining F0–F3 & F5 (plus 12–30h major-patch cooldown gate) into a prioritized AI Repair Playbook with pre-staged `plan_id`s.
- [x] `mod_batch_audit` (`tools/f1_scan.py` + `orchestrator.py`) — Batch-audits an entire `Mods/` tree into per-mod verdicts, global cross-mod hash collisions, and host freeze flags.

### F2: `ini` (Default ON)
- [x] `ini_parse_cst` (`tools/f2_ini.py` + `cst_engine.py`) — Byte-identical lossless CST + structured KV/sections/symbols preserving BOM, CRLF/LF, `Pool.t[0]`, `.125`, inline `;`, `->Region(...)`, `[CustomShader*]`, `ShaderOverride.filter_index`, and raw `ShaderRegex.*` blocks.
- [x] `ini_lint_static` (`tools/f2_ini.py`) — Universal INI checks (active vs unused missing files, `drawindexed` vs `drawindexedinstanced` IB bounds, `analyse_options`, NRMM `;-;`) + declarative 5-game rules (GIMI / SRMI 3.2+ / ZZMI / WWMI / EFMI 1.3).
- [x] `ini_audit_conflicts` (`tools/f2_ini.py`) — CST scan over `Mods/` respecting NRMM `_MANAGED_\group_*` mutual exclusion, `match_first_index`, `match_index_count`, `match_priority`, and cross-mod `ShaderOverride filter_index` collisions.
- [x] `ini_audit_keybinds` (`tools/f2_ini.py` + `keybind_engine.py`) — CST `[Key*]` audit for raw punctuation/numpad VK syntax, global hotkey collisions (`rules/keybinds/default_reserved.json`), condition-aware in-mod duplicates, missing bindings, and conflict-free chord suggestions.

### F3: `static_assets` (Default ON)
- [x] `hash_lookup_catalog` (`tools/f3_static.py` + `catalog_store.py`) — Merges `rules/games/`, `rules/catalogs/`, and external community JSONs (`verified_current`, chained `outdated`, `cycle_error`, `unknown`); `outdated` matches from promoted catalogs also carry `hop_meta`, a hop-composed IB `part_map` and `auto_unreviewed`.
- [x] `catalog_harvest_verified` (`tools/f3_static.py` + `catalog_store.py`) — Read-only harvest of verified working Mod(s) or game reference folders into declarative JSON baseline catalogs (`verified_hashes`, strides, texture formats, `mip0` CRC32C).
- [x] `buf_inspect_binary` (`tools/f3_static.py` + `binary_inspect.py`) — Stride alignment, position/blend/index/vertex-color checks, and EFMI 560 B ShapeKey validation.
- [x] `tex_inspect_dds` (`tools/f3_static.py` + `dds_inspect.py`) — DX9/DX10 headers, Castagnoli CRC32C, `mip0/1/2` CRC32C, BC1 1-bit alpha, truncation, `>32MiB`, color-space contract (no `texture2ddecoder`).
- [x] `shader_inspect_bytecode` (`tools/f3_static.py` + `shader_inspect.py`) — MIT DXBC (`RDEF`/`ISGN`/`OSGN`) + DXIL (SM6) / `PSV0` metadata parser + HLSL/ASM BOM (`error X3000`).

### F4: `dump` (P1, **Default OFF** — enable via `mcp_scope_tools(enable_families=["dump"])`)
- [x] `dump_parse_frame_analysis` (`tools/f4_dump.py`) — Parses `log.jsonl` / `log.txt` with `filter_hash` & 16 KB Evidence Store overflow.
- [x] `dump_match_geometry` (`tools/f4_dump.py`) — Rotation-invariant radial/inertia fingerprints + pure-Python Hungarian bipartite matching.
- [x] `shader_diff_layout` (`tools/f4_dump.py`) — CB offset drift, resource slot swaps, and offline `ShaderRegex` dry-run match testing.
- [x] `runtime_probe_bridge` (`tools/f4_dump.py`) — Read-only probe and license-boundary isolation for external tools (`projectbunny`/`rdc_cli`/`pixtool`/`wuwa_mod_cli`/`endfield_mod_repair`).
- [x] `catalog_snapshot_resources` (`tools/f4_dump.py` + `hash_migration.py`) — Read-only FrameAnalysis dump fingerprint (IB parts/vertex range, VB stride/layout/geometry, DDS format/size/mips/CRC32C, draw context) into a reusable `resource_snapshot` JSON.
- [x] `catalog_propose_migrations` (`tools/f4_dump.py` + `hash_migration.py`) — Old→new hash candidates between two snapshots/dumps with confidence, tier, ambiguity, evidence, `unchanged` list, IB `part_map`, and optional mod `focus_report`.
- [x] `catalog_promote_migrations` (`tools/f4_dump.py` + `hash_migration.py`) — Promotes reviewed candidates (threshold + accept/reject) into a loader-compatible catalog with `migrations` + `migration_meta`.

### F5: `patch_plan` (Default ON — **pure dry-run, never mutates user Mod dirs**)
- [x] `patch_plan_ini` (`tools/f5_patch.py`) — Zero-regex CST surgical patchers for all 5 games + hash migration (with optional `migration_meta`: IB `part_map` remaps `match_first_index`/`match_index_count`; uncovered draw ranges force `requires_human_confirm`) + keybind VK/conflict adaptation (`normalize_keybinds_vk`, `remap_keybinds`) + optimization (`clean_analyse_options`, `prune_unused_missing_resources`, `link_shader_filter_index`, `fix_ib_drawindexed_clamp`) + non-destructive conflict disable + 2026-12-31 repair-record ops (`fix_efmi_merged_skeleton_buffer`, registry `link_shader_filter_index`, `apply_known_hotfix`, `restore_nrmm_overrule`, `inject_namespace`; see `docs/mcp-contracts.md` §5).
- [x] `patch_plan_texture` (`tools/f5_patch.py`) — Zero-recompression DX10 sRGB/Linear header patch + isolated `execute_in_staging` `texconv` transcoding + normal flip guard.
- [x] `patch_plan_buffer` (`tools/f5_patch.py`) — Single-pass `Blend.buf` VG remap (`agremap_vg_remap`), `reorder_stride`, vertex color edit, EFMI 560 B ShapeKey `batchStart` edit.
- [x] `patch_plan_mesh_blender` (`tools/f5_patch.py` + `blender_templates.py`) — Multi-version (`3.6`/`4.0`/`4.1+`) headless `-b` script templates (5 operations), AST no-timers deadlock guard, WWMI 4.2 ban, and multi-version safe Blender auto-selection.

### F6: `tx` (Default ON — **ONLY disk write gate**)
- [x] `tx_apply_patch` (`tools/f6_tx.py`) — Atomic UTF-8 CST, content-addressed `staged_blob` binary replace, and `DISABLED_*` rename with traversal/manager-metadata/precondition/idempotency/human-confirm guards & auto-rollback on error.
- [x] `tx_rollback` (`tools/f6_tx.py`) — Reverse-order atomic restore with `before_sha256` verification.
- [x] `tx_list_history` (`tools/f6_tx.py`) — Transaction ledger & idempotency query.

### F7: `verify_ext` (Default ON)
- [x] `verify_static_gate` (`tools/f7_verify.py`) — CST roundtrip, `if/endif` balance, post-patch lint, `after_sha256`, DDS check, idempotent `NO_OP` recheck; always keeps `render_verified = false`.
- [x] `asset_extract_reference` (`tools/f7_verify.py`) — Read-only reference mip/buffer hash extraction (`local_folder` / `UnityPy` / `AnimeStudio CLI` / `CUE4Parse`).
- [x] `verify_visual_offline` (`tools/f7_verify.py` + `render_judgment.py`) — Multi-view perceptual diff (`NVlabs/flip` CLI + built-in Rec.709 diff + VLM notes) with an intent-aware verdict (`fix_intent`: `restore_to_reference` / `expected_change` / `no_visual_change` → `render_outcome` pass/fail/inconclusive); certifies `render_verified = true` only on pass.
- [x] `verify_render_preview` (`tools/f7_verify.py` + `render_preview.py`) — Zero-GPU software 4-view 3D mesh rasterizer (`Position.buf` + `.ib` → PNGs) wired into `verify_visual_offline`; the tx snapshot is used as the pre-fix baseline (never the target), see `docs/mcp-contracts.md` §4.1.
- [x] `mod_build_visual_viewer` (`tools/f7_verify.py` + `scene_viewer.py`) — Multi-part 3D Mod scene assembler + BC7/DXT DDS decoder + zero-CDN WebGL2 interactive 3D inspector & Before/After comparison HTML generator (split slider + synced dual-viewport + defect X-ray + normal/wireframe/vertex-color modes).
- [x] `engine_patch_adapter` (`tools/f7_verify.py`) — Read-only inspection & dry-run planner for UE IoStore, RE Engine `.mdf2`, Creation Engine (`.esp`/`.esm`/`.esl`/`.ba2`).

---

## 2. Core Module & CLI Map
- **Python (`python/modfix_mcp/`)**: `contracts.py`, `server.py`, `evidence.py`, `registry.py`, `native_bridge.py`, `cst_engine.py`, `keybind_engine.py`, `dds_inspect.py`, `binary_inspect.py`, `shader_inspect.py`, `blender_templates.py`, `orchestrator.py`, `catalog_store.py`, `external_tools.py`, `render_preview.py`, `render_judgment.py`, `scene_viewer.py`, `cli.py`, `tools/f0_env.py`..`f7_verify.py`, plus repair-record modules `efmi_rules.py`, `shader_registry.py`, `keybind_policy.py`, `structure_audit.py`, `env_rules.py`, `verified_ledger.py`, `nrmm_guard.py`, `plugin_dedup.py`, `hash_risk.py`.
- **CLI Commands (`modfix-mcp`)**: `doctor`, `tools-check`, `serve`, `diagnose`, `repair [--apply --confirm]`, `batch`, `rollback`, `harvest [--fast]`, `keybinds [--auto-adapt --apply]`, `optimize [--clamp-ib --apply]`, `render-preview`, `viewer [--after-root --output]`, `migrate snapshot|propose|promote [--output]`.
- **Rust (`crates/`)**: `modfix-core`, `modfix-cst`, `modfix-binary`, `modfix-dds`, `modfix-tx` (full atomic apply + `rollback_patch_atomic` + revert-on-error), `modfix-py` (`pyo3 0.27.2`).
- **Declarative Rules (`rules/`)**: `games/{gimi,srmi,zzmi,wwmi,efmi}.json`, `catalogs/{gimi,srmi,zzmi,wwmi,efmi}.json`, `keybinds/default_reserved.json` (v2 red lines + 4-layer pool), `managers/{known_markers,env_rules}.json`, `shader_registry/efmi.json`.

## 3. Configured Local MCP Clients (`scripts/setup_mcp_clients.ps1`)
Command: `<repo-root>\.venv\Scripts\modfix-mcp.exe serve --state-root <repo-root>\.modfix`
- Gemini CLI: `%USERPROFILE%\.gemini\settings.json`
- Antigravity: `%USERPROFILE%\.gemini\config\mcp_config.json`
- Claude Desktop: `%APPDATA%\Claude\claude_desktop_config.json`
- Claude Code: `%USERPROFILE%\.claude.json`

# AGENTS.md — modfix-mcp Rules

- **Docs**: follow `docs/architecture.md` + `docs/mcp-contracts.md`.
- **MIT core** (Rust crates + Python package): never copy, link or vendor GPL-3.0 (`XXMI`, `ProjectBunny`, `Wuwa_Mod_Fixer`, `Nahida Desktop`), AGPL-3.0 (`WojuFixer`) or CC BY-NC-ND 4.0 (`Petrascyll`, `Gi-FaceFix`) code; call copyleft/proprietary tools only via process/MCP bridges.

## Hard Invariants (NEVER violate)
1. **No regex rewrite of 3DMigoto INI**: lossless CST (`modfix-cst`) keeps BOM, line endings, inline `;`, `Pool.t[0]`, `.123` floats, raw `ShaderRegex.*`. Never build `tree-sitter-migoto` as WASM.
2. **Read/write split**: only `tx_apply_patch` / `tx_rollback` mutate user files; `patch_plan_*` = pure dry-run.
3. **Response budget**: no multi-MB logs/dumps/INI inline; save to `.modfix/sessions/<sid>/evidence/`, return `evidence_id` + summary ≤ 16 KB.
4. **Idempotent, no delete**: track `before_sha256`/`after_sha256` + `idempotency_key`; rename conflicting mods to `DISABLED_*` in Staging, never delete; never trust external CLI exit codes alone (`Endfield-Mod-Repair` exit 4 may write partially).
5. **Host managers & DRM**: don't touch `.JASM_*`, `nhd.json`, `_emm_notes.json`, `EFMI-MCP`, `DISABLED*` unless asked; abort `unsupported_drm_protected` on encrypted/machine-locked/custom-DLL mods.
6. **Truthful verification**: static checks set `static_verified = true`, `render_verified = false`.
7. **BC6H**: no `texture2ddecoder`; use `rusty_dds` / `bcn-decode` / `DirectXTex`.
8. **Verify before done or push**: `.\scripts\verify.ps1` (`-Full` or `-RebuildNative` after `crates/` / `native_bridge.py` edits), not `pytest -v`.
9. **Context hygiene**: read `docs/handoff.md` first, other `docs/` only on demand; `git status --short` before writing when alternating Antigravity/Gemini.

## Commits
`<type>(<scope>): <中文说明>` (e.g. `fix(f6): 强制回滚时备份手改内容`); type feat/fix/docs/test/ci/build/refactor/style/chore, scope optional. One revertable change per commit, why in the body. Never force-push `main`.

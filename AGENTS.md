# AGENTS.md — modfix-mcp Development Rules

## Scope & Engineering Standards

- **Architecture Reference**: Always follow `docs/architecture.md` and `docs/mcp-contracts.md`.
- **License Hygiene (MIT Core)**:
  - `modfix-mcp` core (Rust crates + Python package) is strictly **MIT**.
  - Never copy, link, or vendor GPL-3.0 (`XXMI`, `ProjectBunny`, `Wuwa_Mod_Fixer`, `Nahida Desktop`), AGPL-3.0 (`WojuFixer`), or CC BY-NC-ND 4.0 (`Petrascyll`, `Gi-FaceFix`) source code into this repo.
  - External copyleft/proprietary tools must only be invoked through process/MCP protocol bridges.

## Hard Invariants (NEVER Violate)

1. **No Regex Rewriting of 3DMigoto INI**: Use lossless CST (`modfix-cst`) preserving BOM, line endings, inline `;`, `Pool.t[0]` brackets, `.123` floats, and raw `ShaderRegex.*` blocks. Never compile `tree-sitter-migoto` to WASM.
2. **Read/Write Split**: Only `tx_apply_patch` and `tx_rollback` may mutate user files. Every `patch_plan_*` tool MUST be pure dry-run.
3. **Response Budget**: Never return raw multi-MB logs, dumps, or INI texts inline. Persist to `.modfix/sessions/<sid>/evidence/` and return `evidence_id` + summary within 16 KB.
4. **Idempotency & No Destructive Delete**: Track `before_sha256` / `after_sha256` + `idempotency_key`. Never delete conflicting mods physically (rename to `DISABLED_*` inside Staging). Never trust external CLI exit codes alone (e.g., `Endfield-Mod-Repair` exit code `4` may still write partial changes).
5. **Respect Host Managers & DRM Boundary**: Never touch `.JASM_*`, `nhd.json`, `_emm_notes.json`, `EFMI-MCP`, or `DISABLED*` unless explicitly requested. Abort with `unsupported_drm_protected` on encrypted/machine-locked/custom-DLL mods.
6. **Truthful Verification**: Static validation sets `static_verified = true`, `render_verified = false`.
7. **No `texture2ddecoder` for BC6H**: Use `rusty_dds` / `bcn-decode` / `DirectXTex`.
8. **Verification Before Completion**: Run `.\scripts\verify.ps1` (`-Full` or `-RebuildNative` after `crates/` or `native_bridge.py` edits) instead of verbose `pytest -v`.
9. **Context & Hybrid Hygiene**: Read `docs/handoff.md` first (load `docs/architecture.md`, `docs/mcp-contracts.md`, or `docs/tool-inventory.md` only on demand). Check `git status --short` before writing when alternating between Antigravity and Gemini.

## Commit Messages

- Format: `<type>(<scope>): <中文说明>`, e.g. `fix(f6): 强制回滚时备份手改内容`. Types: `feat` / `fix` / `docs` / `test` / `ci` / `build` / `refactor` / `style` / `chore`; scope is optional (`f6`, `hash`, `verify`, ...).
- One focused change per commit so any commit can be reverted alone; put the why in the body when it is not obvious.
- Run `.\scripts\verify.ps1` before pushing. Never force-push `main`.

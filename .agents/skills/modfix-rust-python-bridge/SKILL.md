---
name: modfix-rust-python-bridge
description: Use when editing crates/, native_bridge.py, dds_inspect.py, cst_engine.py, or binary_inspect.py, or when debugging PyO3 build errors, Python 3.14 extension issues, Cargo warnings, or rust_pyo3 vs python_fallback output mismatches.
---

# Rust ↔ Python Bridge (`_modfix_native`)

## Export Boundary
`crates/modfix-py/src/lib.rs` exports 4 JSON functions to `python/modfix_mcp/native_bridge.py`:
- `parse_ini_cst_json` → enriched by `cst_engine.enrich_cst_doc`
- `inspect_dds_json` → enriched by `dds_inspect.enrich_dds_report`
- `inspect_stride_json`
- `inspect_efmi_shapekeys_json`

## Hard Rules
1. **Python 3.14 requires `pyo3 >= 0.27`** (`crates/modfix-py/Cargo.toml`). Never downgrade to `0.23`.
2. **Rebuild before testing Rust edits**: `pytest` imports the compiled wheel inside `.venv`. After editing any file under `crates/`, run:
   ```powershell
   .\scripts\verify.ps1 -RebuildNative
   ```
   *(Windows lock trap: if `maturin` hits `os error 5` on `_modfix_native*.pyd`, a live `modfix-mcp` MCP server spawned by Antigravity/Gemini CLI/Claude is locking the `.pyd`; stop that server before rebuilding.)*
3. **Strict dual-backend parity**: Both `rust_pyo3` and `python_fallback` MUST emit identical keys and semantics (e.g., `payload_crc32c`, `mip_crc32c`, `bc1_has_1bit_alpha`, `bc1_has_punchthrough_alpha`). Always verify with `-Parity` (blocks `_modfix_native` import without modifying code).
4. **Zero Cargo warnings & MIT license lock**: Remove unused dependencies from crate `Cargo.toml` files (`cargo check --workspace --all-targets` must emit 0 warnings). If adding/upgrading any external crate, update `Cargo.lock` and `licenses/cargo-dependencies.txt` (enforced by `tests/test_track_d_p2.py`).

## Verification
```powershell
.\scripts\verify.ps1 -Full          # pytest (native + fallback) + ruff + doctor + cargo 0-warn
.\scripts\verify.ps1 -RebuildNative # rebuild _modfix_native via maturin, then full gate
```

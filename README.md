# modfix-mcp

**REA-style (`morluto/rea`) atomic Mod Repair MCP Server** — Rust core engine + Python MCP orchestration layer, unified across **GIMI / SRMI / ZZMI / WWMI / EFMI** (3DMigoto / XXMI ecosystem), with clean P1/P2 extension hooks for FrameAnalysis dumps, visual regression, and cross-engine modding (UE / Unity / RE Engine / Creation Engine).

## Core Architectural Principles

1. **Tool Family Scoping (anti-context-bloat)**: Only default P0 static families are advertised at startup; dynamic dump, shader diff, Blender, visual, and cross-engine families are toggled on demand via `mcp_scope_tools`.
2. **Evidence-First + Budgeted Projection**: Analysis tools persist full payloads to `.modfix/sessions/<sid>/evidence/<eid>.json` with SHA-256 provenance and return compact summaries (<= 16 KB default) plus an `evidence_id` for paginated `evidence_query`.
3. **Single Write Gate + Atomic Staging**: All inspection and `patch_plan_*` tools are pure read-only / dry-run. Disk mutations pass exclusively through `tx_apply_patch` (content-addressed snapshot + Staging dir + SHA-256 idempotency ledger) and `tx_rollback`.
4. **Static vs. Render Truth Separation**: Static checks set `static_verified = true` while keeping `render_verified = false` until visual or in-game verification succeeds.

## Repository Layout

```text
modfix-mcp/
├── crates/
│   ├── modfix-core/     # Shared domain types: Evidence, Diagnostic, PatchPlan, Budget
│   ├── modfix-cst/      # Lossless 3DMigoto/XXMI INI CST + AST engine (native tree-sitter-migoto)
│   ├── modfix-binary/   # .buf/.ib/EFMI 560B ShapeKey/VG/stride/vertex-color inspector
│   ├── modfix-dds/      # DX9/DX10 DDS header, sRGB, pow2, BC1 alpha, mip0/1/2 CRC32C detector
│   ├── modfix-tx/       # Content-addressed snapshots, Staging atomic apply, rollback, idempotency
│   └── modfix-py/       # PyO3 + maturin native bridge (`_modfix_native`)
├── python/modfix_mcp/   # Python MCP stdio server, family router, evidence store, P0–P2 tools
├── rules/               # Declarative per-game rules (GIMI/SRMI/ZZMI/WWMI/EFMI) & manager markers
├── docs/                # Architecture blueprint, formal MCP contracts & handoff card
├── scripts/             # Quiet verification gate (`verify.ps1`), steward audit & MCP client setup
├── licenses/            # MIT license inventories for Python & Cargo dependencies
└── tests/               # Contract, budget projection, idempotency, and rule schema tests
```

## Quickstart

### 1. Python MCP & Product CLI (works immediately with `uv`)

```powershell
uv sync --extra dev
.\scripts\verify.ps1     # Quiet pytest + ruff + doctor gate (-Full adds Rust & fallback parity)
uv run modfix-mcp doctor
uv run modfix-mcp tools-check
uv run modfix-mcp diagnose <path-to-mod> --game gimi
uv run modfix-mcp repair <path-to-mod> --game gimi --apply
uv run modfix-mcp batch <path-to-Mods-root> --game zzmi
uv run modfix-mcp keybinds <path-to-mod> --game zzmi --auto-adapt --apply
uv run modfix-mcp optimize <path-to-mod> --game srmi --apply
uv run modfix-mcp harvest <path-to-verified-mods> --game efmi --fast --anonymize --output ../modfix-catalogs/efmi_verified_baseline.json
uv run modfix-mcp render-preview <Position.buf> <Mesh.ib> --out-dir previews/
uv run modfix-mcp viewer <before-mod-dir> --game zzmi --after-root <after-mod-dir> --output viewer.html
uv run modfix-mcp serve
```

### 2. Separate Repair Databases (`catalogs`)

To keep this repository lightweight and free of personal paths or mod folder names, harvested hash/baseline catalogs are configured **separately** from the code repository. Only empty schema templates live in `rules/catalogs/`.

Copy `catalogs_config.example.json` to `catalogs_config.json` (gitignored) and point it at your external catalog directory or per-game JSON files:

```json
{
  "catalogs_dirs": ["../modfix-catalogs"],
  "games": {
    "efmi": [],
    "gimi": [],
    "srmi": [],
    "wwmi": [],
    "zzmi": []
  }
}
```

Alternatively, set the `MODFIX_CATALOGS_DIR` environment variable (supports multiple directories separated by `;` on Windows or `:` on POSIX), or pass `--catalog <file>` per command. Use `modfix-mcp harvest --anonymize` before sharing generated catalogs with others. See [rules/catalogs/README.md](rules/catalogs/README.md) for supported formats.

### 3. Register MCP Server in Local Clients

```powershell
.\scripts\setup_mcp_clients.ps1 -DryRun   # Preview target configs
.\scripts\setup_mcp_clients.ps1           # Register in Gemini CLI, Antigravity, Claude Desktop/Code
```

### 4. Build Rust Core Native Extension (optional, recommended)

```powershell
# Install Rust toolchain if not yet present:
# winget install Rustlang.Rustup
uv sync --extra dev --extra native
cargo test --workspace
uv run maturin develop --manifest-path crates/modfix-py/Cargo.toml
```

When `_modfix_native` is compiled, `modfix_mcp.native_bridge` automatically accelerates CST, DDS, binary, and transaction operations via Rust; without the native extension, pure-Python fallbacks keep tests and P0 workflows runnable.

## License

MIT License — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

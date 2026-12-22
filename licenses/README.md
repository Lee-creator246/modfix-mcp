# Dependency License Inventory

This directory mirrors `morluto/rea/licenses/`:

- Start with [`../THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md) for the boundary between MIT-licensed `modfix-mcp` code and separately obtained external tools.
- When `Cargo.lock` or `uv.lock` is generated/updated, generate and commit pinned dependency inventories here:
  - `cargo-dependencies.txt` (e.g., via `cargo metadata` / `cargo-about`)
  - `python-dependencies.txt` (e.g., via `uv pip list` / `pip-licenses`)
- Never commit GPL, AGPL, or CC BY-NC-ND source code into this repository.

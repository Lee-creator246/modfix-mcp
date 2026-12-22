# Declarative Hash & Verified Baseline Catalogs (`rules/catalogs/`)

Each `<game_id>.json` file in this directory is a clean, empty schema template committed to the repository. **Keep real harvested/local repair databases outside this repo** so personal mod paths, folder names, and large baseline files never enter git history.

## Configure Separate Repair Databases (Recommended)

`hash_lookup_catalog` and `mod_diagnose_and_plan` automatically merge catalogs in this order (without executing any third-party binaries):

1. `rules/games/<game_id>.json` — built-in declarative rule pack.
2. `rules/catalogs/<game_id>*.json` — tracked empty schema templates (local `*_local.json`, `*_verified_baseline.json`, `*_sanitized.json`, and `*.local.json` are gitignored).
3. `catalogs_config.json` (gitignored; copy from [`catalogs_config.example.json`](../../catalogs_config.example.json)) in the repo root or `--state-root`:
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
4. `MODFIX_CATALOGS_DIR` environment variable (supports multiple directories separated by `;` on Windows or `:` on POSIX).
5. Explicit `--catalog <file>` / MCP `catalog_path` argument.

## Generate & Share Privacy-Safe Catalogs

Use `--anonymize` before sharing any harvested catalog publicly to redact `harvested_from`, `mods_harvested`, `source_mods`, and mod-name-keyed `mip0_crc32c` entries:

```powershell
uv run modfix-mcp harvest <verified_mods_dir> --game efmi --fast --anonymize --output ../modfix-catalogs/efmi_verified_baseline.json
```

## Supported Declarative Formats

1. **Verified baseline + migrations**:
   - `verified_hashes`: hashes observed in known-good working mods (`status = "verified_current"`).
   - `migrations`: `{"old_hash": "new_hash"}` chains (`status = "outdated"`).
2. **Multi-version hash chains**: `{"hash_chains": [{"label": "CharBody", "history": ["v1", "v2", "v3"]}]}`.
3. **Flat community JSON map**: `{"old_hash": "new_hash"}`.

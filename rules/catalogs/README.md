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

## Auto-Proposed Hash Migrations (old → new)

After a game update most mods only need their `hash = …` lines remapped. Instead of hand-writing
`migrations`, `modfix-mcp` can propose them from two FrameAnalysis dumps (one per game version).
All three steps are read-only on the dump folders and write only into the session staging dir
(`.modfix/sessions/<id>/catalogs/`). Implementation: `python/modfix_mcp/hash_migration.py`.
The three MCP tools belong to the on-demand F4 (`dump`) family: call
`mcp_scope_tools(enable_families=["dump"])` first. The CLI equivalents are
`modfix-mcp migrate snapshot | propose | promote` (no scoping needed; `--output` copies the result).

1. **Snapshot** — `catalog_snapshot_resources(dump_dir, game_id, game_version)` fingerprints every
   IB / VB / texture / SRV buffer named like `000123-ib=<hash>-vs=…-ps=….txt|.buf` or
   `000123-ps-t0=<hash>-….dds`. Take and keep one snapshot **before** updating the game: the old
   version cannot be dumped afterwards. Snapshots hold only numbers (counts, strides, input layout,
   DDS format/size/mips, CRC32C, draw context), never raw buffers.
2. **Propose** — `catalog_propose_migrations(old_source, new_source, game_id, …)` accepts a snapshot
   JSON or a dump dir on either side and writes `<game>_migration_candidates_<from>_to_<to>.json`.
   `focus_mod_dir` / `focus_hashes` add a `focus_report` for the hashes your mods actually use.
3. **Promote** — `catalog_promote_migrations(candidates_path, min_confidence=0.85, accept_hashes,
   reject_hashes)` writes `<game>_migrations_<from>_to_<to>.json`, a normal catalog. Copy it into
   your external catalogs dir to make `hash_lookup_catalog` / diagnose use it.
   Its `migration_meta` is used too: `hash_lookup_catalog` reports each hop's confidence/tier and
   the IB `part_map`, and the diagnose playbook passes the part map to `patch_plan_ini`, which then
   rewrites `match_first_index` / `match_index_count` next to the migrated `hash`. A draw range the
   part map does not cover is left as is and the plan requires human confirmation.

### `resource_snapshot` (schema 1.0)

```json
{
  "schema_version": "1.0", "kind": "resource_snapshot", "game_id": "gimi", "game_version": "1.0",
  "resource_counts": {"ib": 3, "vb": 3, "texture": 3},
  "resources": {
    "<hash>": {
      "kind": "ib | vb | texture | srv_buffer", "slots": ["ib"], "draw_count": 3,
      "content_crc32c": 123, "byte_len": 2400,
      "ib": {"index_stride": 2, "index_count": 1200, "vertex_range": 400, "parts": [[0, 600], [600, 300]]},
      "vb": {"stride": 40, "vertex_count": 400, "layout": ["POSITION0:R32G32B32_FLOAT"], "geometry": {"radial_quantiles": [], "extent_ratios": []}},
      "texture": {"width": 1024, "height": 1024, "format": "BC7_UNORM", "mip_count": 11, "is_srgb": false, "mip_crc32c": {"mip0": 1}},
      "contexts": [["<ib hash of the draw>", "ps-t0"]]
    }
  }
}
```

### `hash_migration_candidates` (schema 1.0)

Each candidate: `old_hash`, `new_hash`, `resource_kind`, `score` (raw similarity 0–1), `margin`
(lead over the best competing pair for either hash), `confidence` = `score × (0.6 + 0.4 ×
min(1, margin / 0.15))`, `tier`, `ambiguous` (margin < 0.05), `evidence` (per-feature scores),
optional `runner_up` and, for IBs with the same number of sub-mesh draws, `part_map`
(`old_first_index → new_first_index`, useful for `match_first_index`). The document also lists
`unchanged` (hash present in both versions — never remapped), `unmatched_old` and `unmatched_new`.

| tier | meaning |
| --- | --- |
| `exact` | identical bytes under exactly one new hash (CRC32C + length) |
| `high` | confidence ≥ 0.85 |
| `medium` | confidence ≥ 0.60 |
| `low` | listed for review only (min score 0.35) |

How pairs are scored (kinds are never mixed):

- **IB**: index count (±`count_tolerance_pct`, default 15 %, hard gate), vertex range (max index + 1),
  sub-mesh profile (`first index` / `index count` of each draw), index format.
- **VB / SRV buffer**: vertex count (gate), stride, input-layout semantics, scale-normalized geometry
  signature of the position stream, slot. A stride change is kept but marked `layout_changed`.
- **Texture**: format, size, mip count, slot; a shared mip CRC32C raises the score.
- **Draw context** (VB 40 %, texture 60 % of the final score): overlap of the `(IB, slot)` pairs a
  resource is bound with, after translating old IBs through the IB matches (medium or better,
  non-ambiguous) and unchanged IBs. Textures with no usable context and no CRC evidence are capped
  at 0.75, so they can never reach `high` on format and size alone.
- **Shared identical bytes**: when the same bytes appear under several new hashes (or several old
  hashes), as with flat placeholder textures or generic quad buffers, the pairs are not `exact`.
  They score `0.5 + 0.5 × draw context` (0.75 without context), carry
  `evidence.content_crc32c = "identical_shared"` and are always `ambiguous`, so they are promoted
  only when listed in `accept_hashes`.
- Assignment is one-to-one per kind, greedy by descending score.

Candidate files are **never** read as truth: `hash_lookup_catalog` ignores documents whose `kind` is
`resource_snapshot` or `hash_migration_candidates`, even if you drop them into a catalogs dir.

### Promoted catalog

Standard `migrations` plus `migration_meta[old_hash]` = `{new_hash, resource_kind, confidence, tier,
source: "auto_candidate", reviewed, from_version, to_version, part_map?}` and a `provenance` block
listing accepted/rejected/skipped hashes. Ambiguous candidates are skipped unless listed in
`accept_hashes` (or `include_ambiguous=true`). An entry whose new hash is itself migrated in the
same step (`a → b` plus `b → c`, or a cycle) is left out of `migrations` and `migration_meta`,
listed in `provenance.intra_step_chains` and skipped with reason `intra_step_chain`.

### Limits

- Needs a dump of the **same scene/character** in both versions; anything not drawn in a dump has no
  candidate. Resources that changed a lot (new topology beyond the count tolerance, re-authored
  textures with new size/format) end up in `unmatched_*`.
- Look-alike resources (several meshes or textures with near-identical fingerprints) are resolved
  only by draw context; without it they stay `ambiguous`. Review them by eye before accepting.
- Only per-draw file names are parsed (deduped-only dumps without per-draw names give no context),
  shader and constant-buffer hashes are not mapped, and the geometry signature assumes `float3`
  positions at offset 0 of the VB (without a `.txt` input layout it is computed for `vb0` only).
- Pairwise scoring is O(n·m) per kind in pure Python; very large dumps take seconds to minutes.
- Scores are heuristics tuned on synthetic fixtures (`tests/test_hash_migration.py`), not on real
  game data yet. Treat `high` as "very likely", not as verified.

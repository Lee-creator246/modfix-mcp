# Formal MCP Contracts (`modfix-mcp` v0.1)

Every tool exposed by `modfix-mcp` returns a canonical JSON envelope (`ToolEnvelope`) designed for deterministic AI reasoning and bounded context usage.

## 1. Canonical Tool Envelope

```json
{
  "ok": true,
  "tool": "ini_lint_static",
  "family": "ini",
  "destructive": false,
  "coverage": {
    "status": "complete",
    "unknowns": []
  },
  "evidence": {
    "evidence_id": "ev_20261220_0001",
    "sha256": "...",
    "byte_size": 48210,
    "stored_path": ".modfix/sessions/<sid>/evidence/ev_20261220_0001.json"
  },
  "data": {},
  "truncated": false,
  "budget_bytes": 16384,
  "error": null
}
```

### Budget Overflow Contract
If serialized `data` exceeds `budget_bytes` (default `16384`):
- Full structured payload is written to `.modfix/sessions/<sid>/evidence/<evidence_id>.json`.
- Inline `data` is replaced with `{ "resource_constraint": "response_budget_exceeded", "summary": ..., "hint": "Call evidence_query(evidence_id, fields=[...], offset=0, limit=50)" }`.
- `truncated` is set to `true`.

## 2. PatchPlan Contract (Pure Dry-Run Output of F5)

```json
{
  "plan_id": "plan_01J...",
  "mod_root": "D:/Games/.../Mods/CharacterA",
  "game_id": "efmi",
  "status": "ready",
  "idempotency_key": "efmi_intel_rwstructuredbuffer_v1:<mod_sha256>",
  "precondition_hashes": {
    "mod.ini": "sha256:..."
  },
  "operations": [
    {
      "op": "replace_bytes_or_cst",
      "rel_path": "mod.ini",
      "description": "Upgrade ResourceMergedSkeletonDataRW to RWStructuredBuffer stride=16 for Intel GPU compatibility (EFMI ALPHA-13)",
      "idempotent": true
    }
  ],
  "unified_diff": "--- a/mod.ini\n+++ b/mod.ini\n...",
  "blast_radius": "single_mod_ini",
  "requires_human_confirm": false,
  "unknowns": []
}
```

## 3. Transaction Receipt Contract (F6 `tx_apply_patch`)

- Rejects with `rejected_path_traversal` if any operation `rel_path` or `rename_to` escapes `mod_root`.
- Rejects with `rejected_protected_manager_metadata` if any operation targets whitelisted host manager metadata (`.JASM_*`, `nhd.json`, `_emm_notes.json`, `EFMI-MCP`, `manager_group.ini`) unless `allow_manager_metadata == true`.
- Rejects with `rejected_blob_integrity_mismatch` if a binary `staged_blob_path` is missing or fails `staged_blob_sha256` verification.
- Rejects with `rejected_precondition` if any file's current SHA-256 differs from `precondition_hashes`.
- Rejects with `rejected_already_applied` if `idempotency_key` already exists in the session/mod ledger (unless explicitly overridden).
- Rejects with `rejected_human_confirm_required` if `requires_human_confirm == true` and `human_confirmed == false`.
- Always creates a content-addressed backup snapshot under `.modfix/snapshots/<tx_id>/` BEFORE applying staged text, staged binary blobs, or non-destructive `DISABLED_*` renames atomically (with automatic revert on partial failure).

## 4. Verification Result Contract (F7 `verify_static_gate` / `verify_visual_offline`)

```json
{
  "tx_id": "tx_01J...",
  "static_verified": true,
  "render_verified": false,
  "cst_roundtrip_clean": true,
  "idempotency_recheck_noop": true,
  "checks": []
}
```

### 4.1 Intent-aware render verdict (`verify_visual_offline` / `verify_render_preview`)

A render diff only has meaning relative to what the fix was meant to do. Callers pass `fix_intent`:

| `fix_intent` | Compared against | `pass` | `fail` | `inconclusive` |
|---|---|---|---|---|
| `restore_to_reference` | known-good **target** (`reference_*`) | every view matches the target | any view differs from the target | no target given (`target_reference_missing`) |
| `expected_change` | pre-fix **baseline** (`baseline_*`), plus target if given | with a target: every view matches it | no view changed from baseline (`expected_change_not_observed`), or differs from the target | changed, but no target to confirm it (`change_detected_unconfirmed`) |
| `no_visual_change` | baseline (or reference if no baseline) | every view unchanged | any view changed (`unexpected_visual_change`) | nothing to compare against |

Rules:

- The tx snapshot (pre-fix state) is only ever a **baseline**, never the target. `verify_render_preview(tx_id=...)` resolves it into `baseline_*`.
- If `fix_intent` is omitted, it is inferred as `restore_to_reference` only when a target is given and no baseline; a baseline alone yields `inconclusive` / `fix_intent_required`.
- Missing files, decode errors and dimension mismatches give `inconclusive` / `comparison_error`; blocking VLM defect notes give `fail` / `vlm_defects_reported`; unhealthy candidate geometry gives `fail` / `candidate_geometry_unhealthy`.
- `verify_render_preview` only sees geometry (`observed_scope: "geometry_only"`). When the baseline buffers are byte-identical to the candidate (the tx did not touch them, e.g. an INI-only fix) and no target is given, the result is `inconclusive` / `baseline_identical_to_candidate`.
- `render_verified = true` only when `render_outcome == "pass"`.

```json
{
  "render_outcome": "inconclusive",
  "status": "change_detected_unconfirmed",
  "fix_intent": "expected_change",
  "fix_intent_source": "explicit",
  "render_verified": false
}
```

## 5. Repair-record hardening additions (2026-12-31)

New fields and ops are additive; existing callers keep working. No new MCP tools (still 37/30).

**New `patch_plan_ini` operations** (all CST, dry-run, idempotent)

| op | Purpose | Confirm |
| :--- | :--- | :--- |
| `fix_efmi_merged_skeleton_buffer` | `[ResourceMergedSkeletonDataRW]` → `type = RWStructuredBuffer`, `stride = 16`, drop `format` (EFMI 1.5.1, all vendors) | no |
| `link_shader_filter_index` (no `filter_index_map`) | Remap to `rules/shader_registry/<game>.json` canonical fi; rewrites declaration + every `vs/ps ==/!=` ref in all mod INIs (sibling INIs become extra operations) | when ambiguous |
| `apply_known_hotfix[:<id>]` | Append a registry hotfix section (e.g. missing `[ShaderOverrideSkinMain]`) | no |
| `restore_nrmm_overrule` | Restore `allow_duplicate_hash = overrule` / `;-;` lines from `<ini>.ini_managed_backup` | always under `_MANAGED_` |
| `inject_namespace` | Insert `namespace = batchfix\<game>_<slug>` before the first section | not auto-mapped (resets saved toggles once) |
| `remap_keybinds` | Now refused unless `mod_verified = true` (new param); targets come from the 4-layer pool, never Alt/Ctrl+Alt/F-keys/`/` | — |

**New diagnostics** (`ini_lint_static`): `EFMI_MERGED_SKELETON_LEGACY_BUFFER`, `SHADER_FI_NONCANONICAL`, `OUTLINEZERO_SHARED_SHADER_HIJACK`, `NRMM_OVERRULE_DOWNGRADE`, `NRMM_ERROR_MARKER_VS_BACKUP`, `MISSING_NAMESPACE`, `DEFAULT_OFF_TOGGLES`; `INI_MISSING_REFERENCED_FILE` gains `candidates`; `INI_DUPLICATE_SECTION` is a warning for identical/template duplicates. Keybind audit adds `KEY_REDLINE_*`, `KEY_MOUSE_VK_NRMM`.

**New result blocks**: `mod_scan_workspace.structure_diagnostics` (`NO_INI_FOUND`, `MISSING_PREVIEW`, `MISPLACED_DUPLICATE_INI`); `env_audit_core_libs.{singleton_findings, foreign_content, freeze_reasons, core_compat_warnings}` and `d3dx_flags.{show_warnings, log_level}`; `ini_audit_conflicts.hash_collisions[*].{risk_class, severity, advice, mod_count}` + `hash_risk_summary`; `mod_batch_audit.{hash_risk_summary, duplicate_copies, mods[*].collision_risk_classes}`, and with `incremental`/`force`: `ledger`, `batch_summary` (ledger lives only in `<state_root>/verified_mods_ledger.json`).

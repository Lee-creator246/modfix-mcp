//! Atomic transaction engine: content-addressed backup snapshot + Staging + SHA-256 idempotency + atomic rollback.
//!
//! Semantics mirror the Python write gate (`python/modfix_mcp/tools/f6_tx.py`) and share its
//! ledger file (`<state_root>/tx_ledger.json`):
//! * idempotency is scoped per mod directory (same key in two mods does not collide);
//! * a disable-rename never overwrites an existing `DISABLED_*` (or any other) target;
//! * rollback dry-runs first and refuses, changing nothing, when files were edited after the tx;
//!   `force` rolls back anyway after copying the current contents to
//!   `<state_root>/rollback_backups/<tx_id>/`.

use modfix_core::{sha256_hex, ModfixError, PatchPlan};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Component, Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

const PROTECTED_MANAGER_MARKERS: &[&str] = &[
    ".jasm_",
    "nhd.json",
    "_emm_notes.json",
    "efmi-mcp",
    "manager_group.ini",
];

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AppliedFile {
    pub rel_path: String,
    pub before_sha256: String,
    pub after_sha256: String,
    pub renamed_to: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TxReceipt {
    pub tx_id: String,
    pub plan_id: String,
    pub idempotency_key: String,
    pub snapshot_dir: String,
    pub applied_files: Vec<AppliedFile>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RollbackConflict {
    pub path: String,
    pub reason: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RollbackBackup {
    pub path: String,
    pub backup: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RollbackReport {
    pub tx_id: String,
    /// `rolled_back`, `rolled_back_with_overrides`, `already_rolled_back`,
    /// `rejected_modified_since_apply` or `rejected_cannot_restore` (same values as Python).
    pub status: String,
    pub restored_files: Vec<String>,
    pub verified_sha256_match: bool,
    pub conflicts: Vec<RollbackConflict>,
    pub overwritten_backups: Vec<RollbackBackup>,
}

#[derive(Debug, Clone, Copy, Default)]
pub struct ApplyOptions {
    pub allow_manager_metadata: bool,
    pub allow_non_idempotent: bool,
}

fn validate_safe_rel_path(rel: &str) -> Result<(), ModfixError> {
    if rel.is_empty() {
        return Err(ModfixError::PathTraversal(rel.to_string()));
    }
    let p = Path::new(rel);
    if p.is_absolute() {
        return Err(ModfixError::PathTraversal(rel.to_string()));
    }
    for comp in p.components() {
        if matches!(
            comp,
            Component::ParentDir | Component::RootDir | Component::Prefix(_)
        ) {
            return Err(ModfixError::PathTraversal(rel.to_string()));
        }
    }
    Ok(())
}

fn is_protected_manager_metadata(rel: &str) -> bool {
    let low = rel.replace('\\', "/").to_lowercase();
    PROTECTED_MANAGER_MARKERS.iter().any(|m| low.contains(m))
}

fn sibling_temp_path(target: &Path, suffix: &str) -> PathBuf {
    let fname = target
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "modfix".to_string());
    target.with_file_name(format!("{fname}.{suffix}"))
}

fn atomic_write_bytes(target: &Path, bytes: &[u8], tmp_suffix: &str) -> Result<(), std::io::Error> {
    if let Some(parent) = target.parent() {
        fs::create_dir_all(parent)?;
    }
    let staged = sibling_temp_path(target, tmp_suffix);
    fs::write(&staged, bytes)?;
    fs::rename(&staged, target)
}

fn sha_of(path: &Path) -> Option<String> {
    if !path.is_file() {
        return None;
    }
    fs::read(path).ok().map(|b| sha256_hex(&b))
}

/// Case-insensitive comparison key on Windows, exact elsewhere (like Python `os.path.normcase`).
fn path_key(path: &Path) -> String {
    let s = path.to_string_lossy().to_string();
    if cfg!(windows) {
        s.replace('/', "\\").to_lowercase()
    } else {
        s
    }
}

/// Absolute, symlink-resolved mod directory as Python's `Path.resolve()` prints it
/// (no Windows `\\?\` verbatim prefix), so both engines store comparable `mod_root` values.
fn resolve_mod_root(mod_root: &Path) -> PathBuf {
    let canon = fs::canonicalize(mod_root).unwrap_or_else(|_| mod_root.to_path_buf());
    let s = canon.to_string_lossy();
    if let Some(rest) = s.strip_prefix(r"\\?\") {
        if !rest.starts_with("UNC\\") {
            return PathBuf::from(rest);
        }
    }
    canon
}

fn mod_scope(mod_root: &Path) -> String {
    path_key(&resolve_mod_root(mod_root))
}

// --- idempotency ledger (shared format with the Python engine) -------------------------

fn ledger_path(state_root: &Path) -> PathBuf {
    state_root.join("tx_ledger.json")
}

fn read_ledger(state_root: &Path) -> Result<Vec<Value>, ModfixError> {
    let lp = ledger_path(state_root);
    if !lp.exists() {
        return Ok(Vec::new());
    }
    let raw = fs::read_to_string(&lp)?;
    serde_json::from_str(&raw)
        .map_err(|e| ModfixError::InvalidFormat(format!("tx_ledger.json: {e}")))
}

fn write_ledger(state_root: &Path, entries: &[Value]) -> Result<(), ModfixError> {
    fs::create_dir_all(state_root)?;
    let text = serde_json::to_string_pretty(entries)
        .map_err(|e| ModfixError::InvalidFormat(format!("tx_ledger.json: {e}")))?;
    atomic_write_bytes(&ledger_path(state_root), text.as_bytes(), "tmp")?;
    Ok(())
}

/// UTC timestamp in the same RFC 3339 shape Python's `datetime.isoformat()` writes.
fn utc_now_iso() -> String {
    let d = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    let secs = d.as_secs() as i64;
    let (days, rem) = (secs.div_euclid(86_400), secs.rem_euclid(86_400));
    // Civil-from-days (Howard Hinnant), valid for the proleptic Gregorian calendar.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}.{:06}+00:00",
        rem / 3600,
        (rem % 3600) / 60,
        rem % 60,
        d.subsec_micros()
    )
}

fn is_already_applied(ledger: &[Value], idempotency_key: &str, scope: &str) -> bool {
    ledger.iter().any(|e| {
        e.get("idempotency_key").and_then(Value::as_str) == Some(idempotency_key)
            && e.get("status").and_then(Value::as_str) == Some("committed")
            && !e.get("rolled_back").and_then(Value::as_bool).unwrap_or(false)
            // Legacy entries without mod_root are treated conservatively as matching.
            && match e.get("mod_root").and_then(Value::as_str) {
                None => true,
                Some(m) => mod_scope(Path::new(m)) == scope,
            }
    })
}

fn revert_applied(mod_root: &Path, snapshot_dir: &Path, applied: &[AppliedFile]) {
    for af in applied.iter().rev() {
        let orig_dest = mod_root.join(&af.rel_path);
        if let Some(renamed_to) = &af.renamed_to {
            let moved = mod_root.join(renamed_to);
            if moved.exists() {
                let _ = fs::rename(&moved, &orig_dest);
            }
        } else {
            let snap_file = snapshot_dir.join(&af.rel_path);
            if let Ok(raw) = fs::read(&snap_file) {
                let _ = atomic_write_bytes(&orig_dest, &raw, "modfix_abort_tmp");
            }
        }
    }
}

fn apply_one(
    mod_root: &Path,
    op: &modfix_core::PatchOperation,
    before_sha: String,
    staged: Option<&(Vec<u8>, String)>,
) -> Result<Option<AppliedFile>, ModfixError> {
    let full = mod_root.join(&op.rel_path);
    if let Some(rename_to) = &op.rename_to {
        let dst = mod_root.join(rename_to);
        if dst.exists() {
            return Err(ModfixError::RenameTargetExists(format!(
                "rename target appeared during tx: {rename_to}"
            )));
        }
        // Hash the bytes actually being moved (earlier ops may have rewritten them).
        let moved_sha = sha256_hex(&fs::read(&full)?);
        if let Some(parent) = dst.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::rename(&full, &dst)?;
        return Ok(Some(AppliedFile {
            rel_path: op.rel_path.clone(),
            before_sha256: moved_sha.clone(),
            after_sha256: moved_sha,
            renamed_to: Some(rename_to.clone()),
        }));
    }
    if let Some((blob_bytes, blob_sha)) = staged {
        atomic_write_bytes(&full, blob_bytes, "modfix_stage_tmp")?;
        return Ok(Some(AppliedFile {
            rel_path: op.rel_path.clone(),
            before_sha256: before_sha,
            after_sha256: blob_sha.clone(),
            renamed_to: None,
        }));
    }
    if let Some(new_text) = &op.new_content_utf8 {
        let bytes = new_text.as_bytes();
        atomic_write_bytes(&full, bytes, "modfix_stage_tmp")?;
        return Ok(Some(AppliedFile {
            rel_path: op.rel_path.clone(),
            before_sha256: before_sha,
            after_sha256: sha256_hex(bytes),
            renamed_to: None,
        }));
    }
    Ok(None)
}

/// Backwards-compatible entry point: idempotency guard on, manager metadata as given.
pub fn apply_patch_atomic(
    state_root: &Path,
    tx_id: &str,
    plan: &PatchPlan,
    allow_manager_metadata: bool,
) -> Result<TxReceipt, ModfixError> {
    apply_patch_with_options(
        state_root,
        tx_id,
        plan,
        ApplyOptions {
            allow_manager_metadata,
            allow_non_idempotent: false,
        },
    )
}

pub fn apply_patch_with_options(
    state_root: &Path,
    tx_id: &str,
    plan: &PatchPlan,
    opts: ApplyOptions,
) -> Result<TxReceipt, ModfixError> {
    let mod_root_buf = resolve_mod_root(Path::new(&plan.mod_root));
    let mod_root = mod_root_buf.as_path();

    // 0. Validate every path, manager metadata boundary, and staged blob BEFORE touching disk
    for rel in plan.precondition_hashes.keys() {
        validate_safe_rel_path(rel)?;
        if !opts.allow_manager_metadata && is_protected_manager_metadata(rel) {
            return Err(ModfixError::ProtectedManagerMetadata(rel.clone()));
        }
    }

    let mut staged_payloads: BTreeMap<usize, (Vec<u8>, String)> = BTreeMap::new();
    for (idx, op) in plan.operations.iter().enumerate() {
        validate_safe_rel_path(&op.rel_path)?;
        if !opts.allow_manager_metadata && is_protected_manager_metadata(&op.rel_path) {
            return Err(ModfixError::ProtectedManagerMetadata(op.rel_path.clone()));
        }
        if let Some(rename_to) = &op.rename_to {
            validate_safe_rel_path(rename_to)?;
            if !opts.allow_manager_metadata && is_protected_manager_metadata(rename_to) {
                return Err(ModfixError::ProtectedManagerMetadata(rename_to.clone()));
            }
        }
        if let Some(blob_path) = &op.staged_blob_path {
            let blob_bytes = fs::read(blob_path).map_err(|_| {
                ModfixError::BlobIntegrityMismatch(format!("missing staged blob: {blob_path}"))
            })?;
            let blob_sha = sha256_hex(&blob_bytes);
            if let Some(expected_blob_sha) = &op.staged_blob_sha256 {
                if &blob_sha != expected_blob_sha {
                    return Err(ModfixError::BlobIntegrityMismatch(format!(
                        "expected {expected_blob_sha}, got {blob_sha}"
                    )));
                }
            }
            staged_payloads.insert(idx, (blob_bytes, blob_sha));
        }
    }

    // Idempotency is scoped per mod directory: the same fix on `ModA/mod.ini` and
    // `ModB/mod.ini` shares an idempotency_key but must not block each other.
    let mut ledger = read_ledger(state_root)?;
    let scope = path_key(mod_root);
    if !opts.allow_non_idempotent && is_already_applied(&ledger, &plan.idempotency_key, &scope) {
        return Err(ModfixError::AlreadyApplied(format!(
            "{} in {}",
            plan.idempotency_key,
            mod_root.display()
        )));
    }

    // Never overwrite an existing file when disabling via rename (e.g. a previously
    // disabled `DISABLED_mod.ini`); losing it would be unrecoverable.
    let mut rename_targets: BTreeSet<String> = BTreeSet::new();
    for op in &plan.operations {
        if let Some(rename_to) = &op.rename_to {
            let dest = mod_root.join(rename_to);
            if dest.exists() || !rename_targets.insert(path_key(&dest)) {
                return Err(ModfixError::RenameTargetExists(rename_to.clone()));
            }
        }
    }

    let snapshot_dir = state_root.join("snapshots").join(tx_id);
    fs::create_dir_all(&snapshot_dir)?;

    // 1. Precondition SHA-256 verification and backup snapshot before mutating any file
    let mut original_bytes: BTreeMap<String, Vec<u8>> = BTreeMap::new();
    for (rel, expected_sha) in &plan.precondition_hashes {
        let full = mod_root.join(rel);
        let bytes = fs::read(&full)?;
        let actual_sha = sha256_hex(&bytes);
        if &actual_sha != expected_sha {
            return Err(ModfixError::PreconditionMismatch {
                path: rel.clone(),
                expected: expected_sha.clone(),
                actual: actual_sha,
            });
        }
        let snap_target = snapshot_dir.join(rel);
        if let Some(parent) = snap_target.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::write(&snap_target, &bytes)?;
        original_bytes.insert(rel.clone(), bytes);
    }

    // 2. Apply operations atomically via sibling staging, reverting in reverse order on any error
    let mut applied_files = Vec::new();
    for (idx, op) in plan.operations.iter().enumerate() {
        let before_sha = sha256_hex(
            original_bytes
                .get(&op.rel_path)
                .map(Vec::as_slice)
                .unwrap_or_default(),
        );
        match apply_one(mod_root, op, before_sha, staged_payloads.get(&idx)) {
            Ok(Some(af)) => applied_files.push(af),
            Ok(None) => {}
            Err(err) => {
                revert_applied(mod_root, &snapshot_dir, &applied_files);
                return Err(err);
            }
        }
    }

    let receipt = TxReceipt {
        tx_id: tx_id.to_string(),
        plan_id: plan.plan_id.clone(),
        idempotency_key: plan.idempotency_key.clone(),
        snapshot_dir: snapshot_dir.to_string_lossy().to_string(),
        applied_files,
    };

    let mut entry = serde_json::to_value(&receipt)
        .map_err(|e| ModfixError::InvalidFormat(format!("receipt: {e}")))?;
    if let Value::Object(map) = &mut entry {
        map.insert("status".into(), json!("committed"));
        map.insert("skipped_mods".into(), json!([]));
        map.insert("mod_root".into(), json!(mod_root.to_string_lossy()));
        map.insert("timestamp".into(), json!(utc_now_iso()));
        map.insert("rolled_back".into(), json!(false));
    }
    ledger.push(entry);
    write_ledger(state_root, &ledger)?;
    Ok(receipt)
}

fn conflict(path: &str, reason: &str) -> RollbackConflict {
    RollbackConflict {
        path: path.to_string(),
        reason: reason.to_string(),
    }
}

fn unique_backup_path(backup_root: &Path, rel: &str) -> PathBuf {
    let mut dest = backup_root.join(rel);
    let mut n = 1;
    while dest.exists() {
        dest = backup_root.join(format!("{rel}.{n}"));
        n += 1;
    }
    dest
}

/// Roll back a committed transaction.
///
/// Dry-runs the whole rollback against the current disk state first. Files edited after the
/// tx are reported as conflicts and nothing is changed, unless `force` is set; then every
/// content that would be replaced is copied to `<state_root>/rollback_backups/<tx_id>/` first.
/// A hand-edited `DISABLED_*` file is backed up and the snapshot original is restored, never
/// the edited file moved back.
pub fn rollback_patch_atomic(
    state_root: &Path,
    mod_root: &Path,
    receipt: &TxReceipt,
    force: bool,
) -> Result<RollbackReport, ModfixError> {
    let mut ledger = read_ledger(state_root)?;
    let ledger_idx = ledger
        .iter()
        .position(|e| e.get("tx_id").and_then(Value::as_str) == Some(receipt.tx_id.as_str()));
    let report = |status: &str,
                  restored_files: Vec<String>,
                  verified: bool,
                  conflicts: Vec<RollbackConflict>,
                  backups: Vec<RollbackBackup>| RollbackReport {
        tx_id: receipt.tx_id.clone(),
        status: status.to_string(),
        restored_files,
        verified_sha256_match: verified,
        conflicts,
        overwritten_backups: backups,
    };
    if let Some(i) = ledger_idx {
        if ledger[i]
            .get("rolled_back")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            return Ok(report("already_rolled_back", vec![], false, vec![], vec![]));
        }
    }

    let mod_root_buf = resolve_mod_root(mod_root);
    let mod_root = mod_root_buf.as_path();
    let snap_dir = Path::new(&receipt.snapshot_dir);
    let applied: Vec<&AppliedFile> = receipt.applied_files.iter().rev().collect();

    // 1. Dry run against a virtual view of the disk.
    let mut virt: BTreeMap<String, Option<String>> = BTreeMap::new();
    let cur = |virt: &mut BTreeMap<String, Option<String>>, rel: &str| -> Option<String> {
        virt.entry(rel.to_string())
            .or_insert_with(|| sha_of(&mod_root.join(rel)))
            .clone()
    };
    let restored_later = |i: usize, rel: &str| -> bool {
        applied[i + 1..].iter().any(|g| {
            g.rel_path == rel
                && g.renamed_to.is_none()
                && sha_of(&snap_dir.join(rel)).as_deref() == Some(g.before_sha256.as_str())
        })
    };

    let mut conflicts: Vec<RollbackConflict> = Vec::new();
    let mut blocking: Vec<RollbackConflict> = Vec::new();
    for (i, f) in applied.iter().enumerate() {
        let rel = f.rel_path.as_str();
        if validate_safe_rel_path(rel).is_err() {
            blocking.push(conflict(rel, "path_escapes_mod_root"));
            continue;
        }
        let snap_ok = sha_of(&snap_dir.join(rel)).as_deref() == Some(f.before_sha256.as_str());
        if let Some(renamed_to) = f.renamed_to.as_deref() {
            if validate_safe_rel_path(renamed_to).is_err() {
                blocking.push(conflict(renamed_to, "path_escapes_mod_root"));
                continue;
            }
            let moved_sha = cur(&mut virt, renamed_to);
            let dest_sha = cur(&mut virt, rel);
            match moved_sha {
                None => {
                    if dest_sha.as_deref() == Some(f.before_sha256.as_str()) {
                        // already renamed back by hand
                    } else if !snap_ok {
                        blocking.push(conflict(renamed_to, "renamed_file_missing_no_snapshot"));
                    } else if dest_sha.is_some() {
                        conflicts.push(conflict(rel, "original_path_reoccupied"));
                    }
                }
                Some(m) => {
                    if m != f.after_sha256 {
                        if !snap_ok && !restored_later(i, rel) {
                            blocking
                                .push(conflict(renamed_to, "renamed_file_modified_no_snapshot"));
                            continue;
                        }
                        conflicts.push(conflict(renamed_to, "modified_since_apply"));
                    }
                    if dest_sha.is_some() {
                        conflicts.push(conflict(rel, "original_path_reoccupied"));
                    }
                }
            }
            virt.insert(rel.to_string(), Some(f.before_sha256.clone()));
            virt.insert(renamed_to.to_string(), None);
        } else {
            let dest_sha = cur(&mut virt, rel);
            if dest_sha.as_deref() != Some(f.before_sha256.as_str()) {
                if !snap_ok {
                    blocking.push(conflict(rel, "snapshot_missing_or_corrupt"));
                } else if dest_sha.is_none() {
                    conflicts.push(conflict(rel, "deleted_since_apply"));
                } else if dest_sha.as_deref() != Some(f.after_sha256.as_str()) {
                    conflicts.push(conflict(rel, "modified_since_apply"));
                }
            }
            virt.insert(rel.to_string(), Some(f.before_sha256.clone()));
        }
    }

    if !blocking.is_empty() || (!conflicts.is_empty() && !force) {
        let status = if blocking.is_empty() {
            "rejected_modified_since_apply"
        } else {
            "rejected_cannot_restore"
        };
        blocking.extend(conflicts);
        return Ok(report(status, vec![], false, blocking, vec![]));
    }

    // 2. Execute, backing up anything that would be replaced.
    let backup_root = state_root.join("rollback_backups").join(&receipt.tx_id);
    let mut backups: Vec<RollbackBackup> = Vec::new();
    let mut backup = |path: &Path, rel: &str| -> Result<(), ModfixError> {
        let dest = unique_backup_path(&backup_root, rel);
        if let Some(parent) = dest.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::write(&dest, fs::read(path)?)?;
        backups.push(RollbackBackup {
            path: rel.to_string(),
            backup: dest.to_string_lossy().to_string(),
        });
        Ok(())
    };
    let restore_snapshot = |dest: &Path, rel: &str| -> Result<(), ModfixError> {
        let raw = fs::read(snap_dir.join(rel))?;
        atomic_write_bytes(dest, &raw, "modfix_rollback_tmp")?;
        Ok(())
    };

    let mut restored_files = Vec::new();
    let mut verified = conflicts.is_empty();
    for f in &applied {
        let rel = f.rel_path.as_str();
        let dest = mod_root.join(rel);
        if let Some(renamed_to) = f.renamed_to.as_deref() {
            let moved = mod_root.join(renamed_to);
            if moved.exists() {
                if dest.exists() {
                    backup(&dest, rel)?;
                }
                if sha_of(&moved).as_deref() == Some(f.after_sha256.as_str()) {
                    if let Some(parent) = dest.parent() {
                        fs::create_dir_all(parent)?;
                    }
                    fs::rename(&moved, &dest)?;
                } else {
                    // The DISABLED_* file was edited after apply (force): keep the edit in the
                    // backups and restore the original bytes, never the edited file.
                    backup(&moved, renamed_to)?;
                    if sha_of(&snap_dir.join(rel)).as_deref() == Some(f.before_sha256.as_str()) {
                        restore_snapshot(&dest, rel)?;
                    } else if dest.exists() {
                        fs::remove_file(&dest)?; // an earlier op restores it (checked in dry run)
                    }
                    fs::remove_file(&moved)?;
                }
            } else if sha_of(&dest).as_deref() != Some(f.before_sha256.as_str()) {
                if dest.exists() {
                    backup(&dest, rel)?;
                }
                restore_snapshot(&dest, rel)?;
            }
        } else {
            let cur_sha = sha_of(&dest);
            if cur_sha.as_deref() != Some(f.before_sha256.as_str()) {
                if cur_sha.is_some() && cur_sha.as_deref() != Some(f.after_sha256.as_str()) {
                    backup(&dest, rel)?;
                }
                restore_snapshot(&dest, rel)?;
            }
        }
        if sha_of(&dest).as_deref() != Some(f.before_sha256.as_str()) {
            verified = false;
        }
        restored_files.push(rel.to_string());
    }

    if let Some(i) = ledger_idx {
        if let Value::Object(map) = &mut ledger[i] {
            map.insert("rolled_back".into(), json!(true));
        }
        write_ledger(state_root, &ledger)?;
    }
    let status = if conflicts.is_empty() {
        "rolled_back"
    } else {
        "rolled_back_with_overrides"
    };
    Ok(report(status, restored_files, verified, conflicts, backups))
}

#[cfg(test)]
mod tests {
    use super::*;
    use modfix_core::{GameId, PatchOperation};
    use std::time::{SystemTime, UNIX_EPOCH};

    fn make_temp_dir(tag: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("modfix_tx_test_{tag}_{nanos}"));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn base_plan(
        mod_root: &Path,
        preconditions: BTreeMap<String, String>,
        ops: Vec<PatchOperation>,
    ) -> PatchPlan {
        PatchPlan {
            plan_id: "plan_test".into(),
            mod_root: mod_root.to_string_lossy().to_string(),
            game_id: GameId::Efmi,
            status: "ready".into(),
            idempotency_key: "idem_test".into(),
            precondition_hashes: preconditions,
            operations: ops,
            unified_diff: String::new(),
            blast_radius: "single_mod_ini".into(),
            requires_human_confirm: false,
            unknowns: Vec::new(),
        }
    }

    #[test]
    fn applies_and_rolls_back_utf8_and_staged_blob_atomically() {
        let root = make_temp_dir("utf8_blob");
        let state = root.join(".modfix");
        let mod_dir = root.join("mod");
        fs::create_dir_all(&mod_dir).unwrap();

        let ini_orig = b"type = RWBuffer\r\n";
        let dds_orig = b"DDS_ORIG_BYTES";
        let dds_new = b"DDS_PATCHED_SRGB";
        fs::write(mod_dir.join("mod.ini"), ini_orig).unwrap();
        fs::write(mod_dir.join("tex.dds"), dds_orig).unwrap();
        let blob_path = root.join("staged.bin");
        fs::write(&blob_path, dds_new).unwrap();

        let mut pre = BTreeMap::new();
        pre.insert("mod.ini".into(), sha256_hex(ini_orig));
        pre.insert("tex.dds".into(), sha256_hex(dds_orig));

        let plan = base_plan(
            &mod_dir,
            pre,
            vec![
                PatchOperation {
                    op: "replace_cst_utf8".into(),
                    rel_path: "mod.ini".into(),
                    description: "ini fix".into(),
                    idempotent: true,
                    new_content_utf8: Some("type = RWStructuredBuffer\r\n".into()),
                    rename_to: None,
                    staged_blob_path: None,
                    staged_blob_sha256: None,
                },
                PatchOperation {
                    op: "replace_staged_blob".into(),
                    rel_path: "tex.dds".into(),
                    description: "dds fix".into(),
                    idempotent: true,
                    new_content_utf8: None,
                    rename_to: None,
                    staged_blob_path: Some(blob_path.to_string_lossy().to_string()),
                    staged_blob_sha256: Some(sha256_hex(dds_new)),
                },
            ],
        );

        let receipt = apply_patch_atomic(&state, "tx_01", &plan, false).unwrap();
        assert_eq!(receipt.applied_files.len(), 2);
        assert_eq!(fs::read(mod_dir.join("tex.dds")).unwrap(), dds_new);

        let rb = rollback_patch_atomic(&state, &mod_dir, &receipt, false).unwrap();
        assert!(rb.verified_sha256_match);
        assert_eq!(fs::read(mod_dir.join("mod.ini")).unwrap(), ini_orig);
        assert_eq!(fs::read(mod_dir.join("tex.dds")).unwrap(), dds_orig);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn applies_and_rolls_back_non_destructive_disable_rename() {
        let root = make_temp_dir("rename");
        let state = root.join(".modfix");
        let mod_dir = root.join("mod");
        fs::create_dir_all(&mod_dir).unwrap();
        let orig = b"[TextureOverrideX]\nhash = deadbeef\n";
        fs::write(mod_dir.join("conflict.ini"), orig).unwrap();

        let mut pre = BTreeMap::new();
        pre.insert("conflict.ini".into(), sha256_hex(orig));
        let plan = base_plan(
            &mod_dir,
            pre,
            vec![PatchOperation {
                op: "rename_disable".into(),
                rel_path: "conflict.ini".into(),
                description: "disable".into(),
                idempotent: true,
                new_content_utf8: None,
                rename_to: Some("DISABLED_conflict.ini".into()),
                staged_blob_path: None,
                staged_blob_sha256: None,
            }],
        );

        let receipt = apply_patch_atomic(&state, "tx_ren", &plan, false).unwrap();
        assert!(!mod_dir.join("conflict.ini").exists());
        assert!(mod_dir.join("DISABLED_conflict.ini").exists());

        let rb = rollback_patch_atomic(&state, &mod_dir, &receipt, false).unwrap();
        assert!(rb.verified_sha256_match);
        assert!(mod_dir.join("conflict.ini").exists());
        assert!(!mod_dir.join("DISABLED_conflict.ini").exists());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn rejects_path_traversal_manager_metadata_and_bad_blob_sha() {
        let root = make_temp_dir("guards");
        let state = root.join(".modfix");
        let mod_dir = root.join("mod");
        fs::create_dir_all(&mod_dir).unwrap();

        let trav = base_plan(
            &mod_dir,
            BTreeMap::new(),
            vec![PatchOperation {
                op: "replace_cst_utf8".into(),
                rel_path: "../escape.ini".into(),
                description: "escape".into(),
                idempotent: true,
                new_content_utf8: Some("x".into()),
                rename_to: None,
                staged_blob_path: None,
                staged_blob_sha256: None,
            }],
        );
        assert!(matches!(
            apply_patch_atomic(&state, "tx_t", &trav, false),
            Err(ModfixError::PathTraversal(_))
        ));

        let mgr = base_plan(
            &mod_dir,
            BTreeMap::new(),
            vec![PatchOperation {
                op: "replace_cst_utf8".into(),
                rel_path: "nhd.json".into(),
                description: "mgr".into(),
                idempotent: true,
                new_content_utf8: Some("{}".into()),
                rename_to: None,
                staged_blob_path: None,
                staged_blob_sha256: None,
            }],
        );
        assert!(matches!(
            apply_patch_atomic(&state, "tx_m", &mgr, false),
            Err(ModfixError::ProtectedManagerMetadata(_))
        ));

        let blob_path = root.join("bad_blob.bin");
        fs::write(&blob_path, b"actual").unwrap();
        let bad_blob = base_plan(
            &mod_dir,
            BTreeMap::new(),
            vec![PatchOperation {
                op: "replace_staged_blob".into(),
                rel_path: "a.buf".into(),
                description: "bad".into(),
                idempotent: true,
                new_content_utf8: None,
                rename_to: None,
                staged_blob_path: Some(blob_path.to_string_lossy().to_string()),
                staged_blob_sha256: Some("0000".into()),
            }],
        );
        assert!(matches!(
            apply_patch_atomic(&state, "tx_b", &bad_blob, false),
            Err(ModfixError::BlobIntegrityMismatch(_))
        ));

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn reverts_earlier_file_when_later_operation_fails() {
        let root = make_temp_dir("revert_mid");
        let state = root.join(".modfix");
        let mod_dir = root.join("mod");
        fs::create_dir_all(&mod_dir).unwrap();
        let orig = b"original_ini_bytes";
        fs::write(mod_dir.join("first.ini"), orig).unwrap();

        let mut pre = BTreeMap::new();
        pre.insert("first.ini".into(), sha256_hex(orig));
        let plan = base_plan(
            &mod_dir,
            pre,
            vec![
                PatchOperation {
                    op: "replace_cst_utf8".into(),
                    rel_path: "first.ini".into(),
                    description: "update first".into(),
                    idempotent: true,
                    new_content_utf8: Some("modified_ini_bytes".into()),
                    rename_to: None,
                    staged_blob_path: None,
                    staged_blob_sha256: None,
                },
                PatchOperation {
                    op: "rename_disable".into(),
                    rel_path: "missing_second.ini".into(),
                    description: "fails because missing".into(),
                    idempotent: true,
                    new_content_utf8: None,
                    rename_to: Some("DISABLED_missing_second.ini".into()),
                    staged_blob_path: None,
                    staged_blob_sha256: None,
                },
            ],
        );

        let err = apply_patch_atomic(&state, "tx_mid", &plan, false);
        assert!(err.is_err());
        // First file must be atomically reverted back to original bytes!
        assert_eq!(fs::read(mod_dir.join("first.ini")).unwrap(), orig);
        let _ = fs::remove_dir_all(&root);
    }

    fn rename_op(rel: &str, to: &str) -> PatchOperation {
        PatchOperation {
            op: "rename_disable".into(),
            rel_path: rel.into(),
            description: "disable".into(),
            idempotent: true,
            new_content_utf8: None,
            rename_to: Some(to.into()),
            staged_blob_path: None,
            staged_blob_sha256: None,
        }
    }

    fn text_op(rel: &str, text: &str) -> PatchOperation {
        PatchOperation {
            op: "replace_cst_utf8".into(),
            rel_path: rel.into(),
            description: "edit".into(),
            idempotent: true,
            new_content_utf8: Some(text.into()),
            rename_to: None,
            staged_blob_path: None,
            staged_blob_sha256: None,
        }
    }

    fn pre(rel: &str, bytes: &[u8]) -> BTreeMap<String, String> {
        let mut m = BTreeMap::new();
        m.insert(rel.to_string(), sha256_hex(bytes));
        m
    }

    #[test]
    fn idempotency_is_scoped_per_mod_directory_and_released_by_rollback() {
        let root = make_temp_dir("idem_scope");
        let state = root.join(".modfix");
        let orig = b"type = RWBuffer\n";
        let (mod_a, mod_b) = (root.join("ModA"), root.join("ModB"));
        for d in [&mod_a, &mod_b] {
            fs::create_dir_all(d).unwrap();
            fs::write(d.join("mod.ini"), orig).unwrap();
        }
        let plan_a = base_plan(
            &mod_a,
            pre("mod.ini", orig),
            vec![text_op("mod.ini", "fixed\n")],
        );
        let plan_b = base_plan(
            &mod_b,
            pre("mod.ini", orig),
            vec![text_op("mod.ini", "fixed\n")],
        );
        assert_eq!(plan_a.idempotency_key, plan_b.idempotency_key);

        let rx_a = apply_patch_atomic(&state, "tx_a", &plan_a, false).unwrap();
        apply_patch_atomic(&state, "tx_b", &plan_b, false).unwrap();
        assert_eq!(fs::read(mod_b.join("mod.ini")).unwrap(), b"fixed\n");

        // Same mod again: rejected by the ledger, unless explicitly allowed.
        fs::write(mod_a.join("mod.ini"), orig).unwrap();
        assert!(matches!(
            apply_patch_atomic(&state, "tx_a2", &plan_a, false),
            Err(ModfixError::AlreadyApplied(_))
        ));
        let opts = ApplyOptions {
            allow_non_idempotent: true,
            ..ApplyOptions::default()
        };
        assert!(apply_patch_with_options(&state, "tx_a3", &plan_a, opts).is_ok());

        // Ledger uses the Python engine's shape.
        let ledger = read_ledger(&state).unwrap();
        assert_eq!(ledger.len(), 3);
        assert_eq!(ledger[0]["status"], "committed");
        assert_eq!(ledger[0]["rolled_back"], false);
        assert!(ledger[0]["mod_root"].as_str().unwrap().ends_with("ModA"));

        assert_eq!(rx_a.applied_files.len(), 1);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn rollback_releases_idempotency_and_reports_already_rolled_back() {
        let root = make_temp_dir("idem_release");
        let state = root.join(".modfix");
        let mod_dir = root.join("mod");
        fs::create_dir_all(&mod_dir).unwrap();
        let orig = b"type = RWBuffer\n";
        fs::write(mod_dir.join("mod.ini"), orig).unwrap();
        let plan = base_plan(
            &mod_dir,
            pre("mod.ini", orig),
            vec![text_op("mod.ini", "fixed\n")],
        );

        let rx = apply_patch_atomic(&state, "tx_1", &plan, false).unwrap();
        let rb = rollback_patch_atomic(&state, &mod_dir, &rx, false).unwrap();
        assert_eq!(rb.status, "rolled_back");
        assert!(rb.verified_sha256_match);
        assert_eq!(fs::read(mod_dir.join("mod.ini")).unwrap(), orig);

        let again = rollback_patch_atomic(&state, &mod_dir, &rx, false).unwrap();
        assert_eq!(again.status, "already_rolled_back");
        assert!(apply_patch_atomic(&state, "tx_2", &plan, false).is_ok());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn disable_rename_never_overwrites_existing_target() {
        let root = make_temp_dir("rename_exists");
        let state = root.join(".modfix");
        let mod_dir = root.join("mod");
        fs::create_dir_all(&mod_dir).unwrap();
        let cur = b"[TextureOverrideA]\nhash = 1234abcd\n";
        let older = b"[TextureOverrideOld]\nhash = deadbeef\n";
        fs::write(mod_dir.join("mod.ini"), cur).unwrap();
        fs::write(mod_dir.join("DISABLED_mod.ini"), older).unwrap();

        let plan = base_plan(
            &mod_dir,
            pre("mod.ini", cur),
            vec![rename_op("mod.ini", "DISABLED_mod.ini")],
        );
        assert!(matches!(
            apply_patch_atomic(&state, "tx_r", &plan, false),
            Err(ModfixError::RenameTargetExists(_))
        ));
        assert_eq!(fs::read(mod_dir.join("DISABLED_mod.ini")).unwrap(), older);
        assert_eq!(fs::read(mod_dir.join("mod.ini")).unwrap(), cur);
        assert!(read_ledger(&state).unwrap().is_empty());

        // Two operations renaming onto the same target are rejected up front too.
        fs::remove_file(mod_dir.join("DISABLED_mod.ini")).unwrap();
        fs::write(mod_dir.join("b.ini"), b"b").unwrap();
        let dup = base_plan(
            &mod_dir,
            BTreeMap::new(),
            vec![
                rename_op("mod.ini", "DISABLED_x.ini"),
                rename_op("b.ini", "DISABLED_x.ini"),
            ],
        );
        assert!(matches!(
            apply_patch_atomic(&state, "tx_d", &dup, false),
            Err(ModfixError::RenameTargetExists(_))
        ));
        assert!(mod_dir.join("mod.ini").exists() && mod_dir.join("b.ini").exists());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn rollback_refuses_hand_edits_and_force_backs_them_up() {
        let root = make_temp_dir("rb_conflict");
        let state = root.join(".modfix");
        let mod_dir = root.join("mod");
        fs::create_dir_all(&mod_dir).unwrap();
        let orig = b"type = RWBuffer\n";
        let ini = mod_dir.join("mod.ini");
        fs::write(&ini, orig).unwrap();
        let plan = base_plan(
            &mod_dir,
            pre("mod.ini", orig),
            vec![text_op("mod.ini", "fixed\n")],
        );
        let rx = apply_patch_atomic(&state, "tx_c", &plan, false).unwrap();
        fs::write(&ini, b"fixed\n; my tweak\n").unwrap();

        let refused = rollback_patch_atomic(&state, &mod_dir, &rx, false).unwrap();
        assert_eq!(refused.status, "rejected_modified_since_apply");
        assert_eq!(
            refused.conflicts,
            vec![conflict("mod.ini", "modified_since_apply")]
        );
        assert!(refused.restored_files.is_empty());
        assert_eq!(fs::read(&ini).unwrap(), b"fixed\n; my tweak\n");

        let forced = rollback_patch_atomic(&state, &mod_dir, &rx, true).unwrap();
        assert_eq!(forced.status, "rolled_back_with_overrides");
        assert!(!forced.verified_sha256_match);
        assert_eq!(fs::read(&ini).unwrap(), orig);
        assert_eq!(forced.overwritten_backups.len(), 1);
        assert_eq!(
            fs::read(&forced.overwritten_backups[0].backup).unwrap(),
            b"fixed\n; my tweak\n"
        );
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn forced_rollback_of_hand_edited_disabled_file_restores_snapshot() {
        let root = make_temp_dir("rb_disabled_edit");
        let state = root.join(".modfix");
        let mod_dir = root.join("mod");
        fs::create_dir_all(&mod_dir).unwrap();
        let orig = b"[TextureOverrideA]\nhash = 1234abcd\n";
        fs::write(mod_dir.join("mod.ini"), orig).unwrap();
        let plan = base_plan(
            &mod_dir,
            pre("mod.ini", orig),
            vec![rename_op("mod.ini", "DISABLED_mod.ini")],
        );
        let rx = apply_patch_atomic(&state, "tx_e", &plan, false).unwrap();

        let disabled = mod_dir.join("DISABLED_mod.ini");
        let edited = b"[TextureOverrideA]\nhash = 1234abcd\n; tweaked\n";
        fs::write(&disabled, edited).unwrap();

        let refused = rollback_patch_atomic(&state, &mod_dir, &rx, false).unwrap();
        assert_eq!(refused.status, "rejected_modified_since_apply");
        assert_eq!(fs::read(&disabled).unwrap(), edited);

        let forced = rollback_patch_atomic(&state, &mod_dir, &rx, true).unwrap();
        assert_eq!(forced.status, "rolled_back_with_overrides");
        assert_eq!(fs::read(mod_dir.join("mod.ini")).unwrap(), orig);
        assert!(!disabled.exists());
        assert_eq!(forced.overwritten_backups.len(), 1);
        assert_eq!(forced.overwritten_backups[0].path, "DISABLED_mod.ini");
        assert_eq!(
            fs::read(&forced.overwritten_backups[0].backup).unwrap(),
            edited
        );
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn rollback_of_rename_detects_reoccupied_original_path() {
        let root = make_temp_dir("rb_reoccupied");
        let state = root.join(".modfix");
        let mod_dir = root.join("mod");
        fs::create_dir_all(&mod_dir).unwrap();
        let orig = b"[TextureOverrideA]\nhash = 1234abcd\n";
        fs::write(mod_dir.join("mod.ini"), orig).unwrap();
        let plan = base_plan(
            &mod_dir,
            pre("mod.ini", orig),
            vec![rename_op("mod.ini", "DISABLED_mod.ini")],
        );
        let rx = apply_patch_atomic(&state, "tx_o", &plan, false).unwrap();
        let new_ini = b"[TextureOverrideNew]\nhash = cafebabe\n";
        fs::write(mod_dir.join("mod.ini"), new_ini).unwrap();

        let refused = rollback_patch_atomic(&state, &mod_dir, &rx, false).unwrap();
        assert_eq!(refused.status, "rejected_modified_since_apply");
        assert!(refused
            .conflicts
            .contains(&conflict("mod.ini", "original_path_reoccupied")));
        assert_eq!(fs::read(mod_dir.join("mod.ini")).unwrap(), new_ini);
        assert!(mod_dir.join("DISABLED_mod.ini").exists());

        let forced = rollback_patch_atomic(&state, &mod_dir, &rx, true).unwrap();
        assert_eq!(fs::read(mod_dir.join("mod.ini")).unwrap(), orig);
        assert!(!mod_dir.join("DISABLED_mod.ini").exists());
        assert_eq!(
            fs::read(&forced.overwritten_backups[0].backup).unwrap(),
            new_ini
        );
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn forced_rollback_refuses_edited_rename_without_snapshot() {
        let root = make_temp_dir("rb_nosnap");
        let state = root.join(".modfix");
        let mod_dir = root.join("mod");
        fs::create_dir_all(&mod_dir).unwrap();
        fs::write(mod_dir.join("mod.ini"), b"x").unwrap();
        let plan = base_plan(
            &mod_dir,
            BTreeMap::new(),
            vec![rename_op("mod.ini", "DISABLED_mod.ini")],
        );
        let rx = apply_patch_atomic(&state, "tx_n", &plan, false).unwrap();
        fs::write(mod_dir.join("DISABLED_mod.ini"), b"edited").unwrap();

        let rb = rollback_patch_atomic(&state, &mod_dir, &rx, true).unwrap();
        assert_eq!(rb.status, "rejected_cannot_restore");
        assert!(rb.conflicts.contains(&conflict(
            "DISABLED_mod.ini",
            "renamed_file_modified_no_snapshot"
        )));
        assert_eq!(
            fs::read(mod_dir.join("DISABLED_mod.ini")).unwrap(),
            b"edited"
        );
        assert!(!mod_dir.join("mod.ini").exists());
        let _ = fs::remove_dir_all(&root);
    }
}

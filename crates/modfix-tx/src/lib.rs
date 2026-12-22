//! Atomic transaction engine: content-addressed backup snapshot + Staging + SHA-256 idempotency + atomic rollback.

use modfix_core::{sha256_hex, ModfixError, PatchPlan};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs;
use std::path::{Component, Path, PathBuf};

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

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RollbackReport {
    pub tx_id: String,
    pub restored_files: Vec<String>,
    pub verified_sha256_match: bool,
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

pub fn apply_patch_atomic(
    state_root: &Path,
    tx_id: &str,
    plan: &PatchPlan,
    allow_manager_metadata: bool,
) -> Result<TxReceipt, ModfixError> {
    let mod_root = Path::new(&plan.mod_root);

    // 0. Validate every path, manager metadata boundary, and staged blob BEFORE touching disk
    for rel in plan.precondition_hashes.keys() {
        validate_safe_rel_path(rel)?;
        if !allow_manager_metadata && is_protected_manager_metadata(rel) {
            return Err(ModfixError::ProtectedManagerMetadata(rel.clone()));
        }
    }

    let mut staged_payloads: BTreeMap<usize, (Vec<u8>, String)> = BTreeMap::new();
    for (idx, op) in plan.operations.iter().enumerate() {
        validate_safe_rel_path(&op.rel_path)?;
        if !allow_manager_metadata && is_protected_manager_metadata(&op.rel_path) {
            return Err(ModfixError::ProtectedManagerMetadata(op.rel_path.clone()));
        }
        if let Some(rename_to) = &op.rename_to {
            validate_safe_rel_path(rename_to)?;
            if !allow_manager_metadata && is_protected_manager_metadata(rename_to) {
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
        let full = mod_root.join(&op.rel_path);
        let before_sha = original_bytes
            .get(&op.rel_path)
            .map(|b| sha256_hex(b))
            .unwrap_or_default();

        let step_result: Result<Option<AppliedFile>, ModfixError> =
            if let Some(rename_to) = &op.rename_to {
                let dst = mod_root.join(rename_to);
                if let Some(parent) = dst.parent() {
                    if let Err(e) = fs::create_dir_all(parent) {
                        Err(ModfixError::Io(e))
                    } else {
                        fs::rename(&full, &dst).map_err(ModfixError::Io).map(|_| {
                            Some(AppliedFile {
                                rel_path: op.rel_path.clone(),
                                before_sha256: before_sha.clone(),
                                after_sha256: before_sha,
                                renamed_to: Some(rename_to.clone()),
                            })
                        })
                    }
                } else {
                    fs::rename(&full, &dst).map_err(ModfixError::Io).map(|_| {
                        Some(AppliedFile {
                            rel_path: op.rel_path.clone(),
                            before_sha256: before_sha.clone(),
                            after_sha256: before_sha,
                            renamed_to: Some(rename_to.clone()),
                        })
                    })
                }
            } else if let Some((blob_bytes, blob_sha)) = staged_payloads.get(&idx) {
                atomic_write_bytes(&full, blob_bytes, "modfix_stage_tmp")
                    .map_err(ModfixError::Io)
                    .map(|_| {
                        Some(AppliedFile {
                            rel_path: op.rel_path.clone(),
                            before_sha256: before_sha,
                            after_sha256: blob_sha.clone(),
                            renamed_to: None,
                        })
                    })
            } else if let Some(new_text) = &op.new_content_utf8 {
                let bytes = new_text.as_bytes();
                atomic_write_bytes(&full, bytes, "modfix_stage_tmp")
                    .map_err(ModfixError::Io)
                    .map(|_| {
                        Some(AppliedFile {
                            rel_path: op.rel_path.clone(),
                            before_sha256: before_sha,
                            after_sha256: sha256_hex(bytes),
                            renamed_to: None,
                        })
                    })
            } else {
                Ok(None)
            };

        match step_result {
            Ok(Some(af)) => applied_files.push(af),
            Ok(None) => {}
            Err(err) => {
                revert_applied(mod_root, &snapshot_dir, &applied_files);
                return Err(err);
            }
        }
    }

    Ok(TxReceipt {
        tx_id: tx_id.to_string(),
        plan_id: plan.plan_id.clone(),
        idempotency_key: plan.idempotency_key.clone(),
        snapshot_dir: snapshot_dir.to_string_lossy().to_string(),
        applied_files,
    })
}

pub fn rollback_patch_atomic(mod_root: &Path, receipt: &TxReceipt) -> Result<RollbackReport, ModfixError> {
    let snap_dir = Path::new(&receipt.snapshot_dir);
    let mut restored_files = Vec::new();
    let mut verified_sha256_match = true;

    for af in receipt.applied_files.iter().rev() {
        validate_safe_rel_path(&af.rel_path)?;
        let dest = mod_root.join(&af.rel_path);
        if let Some(renamed_to) = &af.renamed_to {
            validate_safe_rel_path(renamed_to)?;
            let moved = mod_root.join(renamed_to);
            if moved.exists() {
                if let Some(parent) = dest.parent() {
                    fs::create_dir_all(parent)?;
                }
                fs::rename(&moved, &dest)?;
            } else {
                let snap_bytes = fs::read(snap_dir.join(&af.rel_path))?;
                atomic_write_bytes(&dest, &snap_bytes, "modfix_rollback_tmp")?;
            }
        } else {
            let snap_bytes = fs::read(snap_dir.join(&af.rel_path))?;
            atomic_write_bytes(&dest, &snap_bytes, "modfix_rollback_tmp")?;
        }

        let cur_sha = sha256_hex(&fs::read(&dest)?);
        if cur_sha != af.before_sha256 {
            verified_sha256_match = false;
        }
        restored_files.push(af.rel_path.clone());
    }

    Ok(RollbackReport {
        tx_id: receipt.tx_id.clone(),
        restored_files,
        verified_sha256_match,
    })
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

    fn base_plan(mod_root: &Path, preconditions: BTreeMap<String, String>, ops: Vec<PatchOperation>) -> PatchPlan {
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

        let rb = rollback_patch_atomic(&mod_dir, &receipt).unwrap();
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

        let rb = rollback_patch_atomic(&mod_dir, &receipt).unwrap();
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
}

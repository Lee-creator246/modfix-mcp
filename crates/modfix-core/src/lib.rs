use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use thiserror::Error;

pub const DEFAULT_BUDGET_BYTES: usize = 16_384;

#[derive(Debug, Error)]
pub enum ModfixError {
    #[error("io error: {0}")]
    Io(#[from] std::io::Error),
    #[error("invalid binary format: {0}")]
    InvalidFormat(String),
    #[error("precondition hash mismatch for {path}: expected {expected}, got {actual}")]
    PreconditionMismatch {
        path: String,
        expected: String,
        actual: String,
    },
    #[error("idempotency guard rejected duplicate application: {0}")]
    AlreadyApplied(String),
    #[error("unsupported DRM or encrypted mod: {0}")]
    UnsupportedDrmProtected(String),
    #[error("rejected path traversal outside mod_root: {0}")]
    PathTraversal(String),
    #[error("rejected write to protected host manager metadata: {0}")]
    ProtectedManagerMetadata(String),
    #[error("rejected staged blob integrity mismatch: {0}")]
    BlobIntegrityMismatch(String),
    #[error("rejected disable-rename: target already exists: {0}")]
    RenameTargetExists(String),
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum GameId {
    Gimi,
    Srmi,
    Zzmi,
    Wwmi,
    Efmi,
    Generic,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Severity {
    Info,
    Warning,
    Error,
    Critical,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Diagnostic {
    pub severity: Severity,
    pub rule_id: String,
    pub file: String,
    pub line: Option<usize>,
    pub message: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Coverage {
    pub status: String,
    pub unknowns: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PatchOperation {
    pub op: String,
    pub rel_path: String,
    pub description: String,
    pub idempotent: bool,
    pub new_content_utf8: Option<String>,
    pub rename_to: Option<String>,
    pub staged_blob_path: Option<String>,
    pub staged_blob_sha256: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PatchPlan {
    pub plan_id: String,
    pub mod_root: String,
    pub game_id: GameId,
    pub status: String,
    pub idempotency_key: String,
    pub precondition_hashes: BTreeMap<String, String>,
    pub operations: Vec<PatchOperation>,
    pub unified_diff: String,
    pub blast_radius: String,
    pub requires_human_confirm: bool,
    pub unknowns: Vec<String>,
}

pub fn sha256_hex(bytes: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(bytes);
    hex::encode(hasher.finalize())
}

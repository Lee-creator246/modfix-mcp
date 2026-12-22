//! Pure-Rust binary inspector for 3DMigoto / XXMI `.buf`, `.ib`, and EFMI ShapeKey buffers.

use modfix_core::sha256_hex;
use serde::{Deserialize, Serialize};

pub const EFMI_SHAPEKEY_BATCH_CONFIGS_BYTES: usize = (2 + 33) * 16; // 560 bytes

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BufferAlignmentReport {
    pub byte_len: usize,
    pub sha256: String,
    pub stride: usize,
    pub aligned: bool,
    pub element_count: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EfmiShapeKeyReport {
    pub batch_configs_valid: bool,
    pub batch_start: Option<u32>,
    pub ids_count: usize,
    pub offsets_expected_bytes: usize,
    pub offsets_actual_bytes: usize,
    pub offsets_valid: bool,
}

pub fn inspect_stride_alignment(data: &[u8], stride: usize) -> BufferAlignmentReport {
    let aligned = stride > 0 && data.len() % stride == 0;
    let element_count = if stride > 0 { data.len() / stride } else { 0 };
    BufferAlignmentReport {
        byte_len: data.len(),
        sha256: sha256_hex(data),
        stride,
        aligned,
        element_count,
    }
}

/// Validates EFMI sparse ShapeKey trio:
/// - `ShapeKeyBatchConfigs.buf`: exact 560 bytes; byte 32 is u32 `batchStart`; byte 48..560 is 128 u32 range table.
/// - `ShapeKeyVertexIds.buf`: u32 stride 4.
/// - `ShapeKeyVertexOffsets.buf`: 3x FP16 = 6 bytes per entry; must equal `ids_count * 6`.
pub fn inspect_efmi_shapekeys(
    batch_configs: &[u8],
    vertex_ids: &[u8],
    vertex_offsets: &[u8],
) -> EfmiShapeKeyReport {
    let batch_configs_valid = batch_configs.len() == EFMI_SHAPEKEY_BATCH_CONFIGS_BYTES;
    let batch_start = if batch_configs.len() >= 36 {
        Some(u32::from_le_bytes(
            batch_configs[32..36].try_into().unwrap_or([0; 4]),
        ))
    } else {
        None
    };
    let ids_aligned = vertex_ids.len() % 4 == 0;
    let ids_count = vertex_ids.len() / 4;
    let offsets_expected_bytes = ids_count * 6;
    let offsets_valid = ids_aligned && vertex_offsets.len() == offsets_expected_bytes;

    EfmiShapeKeyReport {
        batch_configs_valid,
        batch_start,
        ids_count,
        offsets_expected_bytes,
        offsets_actual_bytes: vertex_offsets.len(),
        offsets_valid,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_efmi_560b_shapekey_trio() {
        let mut cfg = vec![0u8; 560];
        cfg[32..36].copy_from_slice(&42u32.to_le_bytes());
        let ids = vec![0u8; 10 * 4];
        let offsets = vec![0u8; 10 * 6];
        let r = inspect_efmi_shapekeys(&cfg, &ids, &offsets);
        assert!(r.batch_configs_valid);
        assert_eq!(r.batch_start, Some(42));
        assert!(r.offsets_valid);
    }
}

//! Cross-platform DDS header validator (DX9 FourCC + DX10 DXGI_FORMAT) and mip0 CRC32C helper.
//!
//! Deliberately avoids `texture2ddecoder` (known BC6H spec deviations); future full pixel decode
//! integrates `rusty_dds` / `bcn-decode` (MIT / Apache-2.0).

use modfix_core::sha256_hex;
use serde::{Deserialize, Serialize};

const DDS_MAGIC: &[u8; 4] = b"DDS ";
const OVERSIZED_BYTES: usize = 32 * 1024 * 1024;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DdsHeaderReport {
    pub valid_magic: bool,
    pub byte_len: usize,
    pub sha256: String,
    pub header_kind: String,
    pub fourcc: Option<String>,
    pub dxgi_format_id: Option<u32>,
    pub dxgi_format_name: String,
    pub is_srgb: bool,
    pub width: u32,
    pub height: u32,
    pub mip_count: u32,
    pub pow2_ok: bool,
    pub block4_ok: bool,
    pub oversized_32mb: bool,
    pub payload_crc32c: u32,
    pub mip_crc32c: Vec<u32>,
    pub bc1_has_1bit_alpha: bool,
}

fn dxgi_format_info(id: u32) -> (&'static str, bool) {
    match id {
        28 => ("R8G8B8A8_UNORM", false),
        29 => ("R8G8B8A8_UNORM_SRGB", true),
        71 => ("BC1_UNORM", false),
        72 => ("BC1_UNORM_SRGB", true),
        74 => ("BC2_UNORM", false),
        75 => ("BC2_UNORM_SRGB", true),
        77 => ("BC3_UNORM", false),
        78 => ("BC3_UNORM_SRGB", true),
        80 => ("BC4_UNORM", false),
        81 => ("BC4_SNORM", false),
        83 => ("BC5_UNORM", false),
        84 => ("BC5_SNORM", false),
        95 => ("BC6H_UF16", false),
        96 => ("BC6H_SF16", false),
        98 => ("BC7_UNORM", false),
        99 => ("BC7_UNORM_SRGB", true),
        _ => ("UNKNOWN_DXGI", false),
    }
}

fn block_bytes_for_format(format_name: &str) -> Option<usize> {
    if format_name.starts_with("BC1") || format_name.starts_with("BC4") || format_name == "DXT1" {
        Some(8)
    } else if format_name.starts_with("BC2")
        || format_name.starts_with("BC3")
        || format_name.starts_with("BC5")
        || format_name.starts_with("BC6")
        || format_name.starts_with("BC7")
        || format_name == "DXT3"
        || format_name == "DXT5"
    {
        Some(16)
    } else {
        None
    }
}

fn mip_size_bytes(w: u32, h: u32, format_name: &str) -> Option<usize> {
    if let Some(bb) = block_bytes_for_format(format_name) {
        let bw = (w.max(1) + 3) / 4;
        let bh = (h.max(1) + 3) / 4;
        Some((bw as usize) * (bh as usize) * bb)
    } else if format_name.starts_with("R8G8B8A8") {
        Some((w.max(1) as usize) * (h.max(1) as usize) * 4)
    } else {
        None
    }
}

fn detect_bc1_1bit_alpha(payload: &[u8]) -> bool {
    let mut off = 0usize;
    while off + 8 <= payload.len() {
        let c0 = u16::from_le_bytes([payload[off], payload[off + 1]]);
        let c1 = u16::from_le_bytes([payload[off + 2], payload[off + 3]]);
        if c0 <= c1 {
            let bits = u32::from_le_bytes([
                payload[off + 4],
                payload[off + 5],
                payload[off + 6],
                payload[off + 7],
            ]);
            for shift in (0..32).step_by(2) {
                if ((bits >> shift) & 0x3) == 0x3 {
                    return true;
                }
            }
        }
        off += 8;
    }
    false
}

pub fn inspect_dds_bytes(data: &[u8]) -> DdsHeaderReport {
    let sha256 = sha256_hex(data);
    if data.len() < 128 || &data[0..4] != DDS_MAGIC {
        return DdsHeaderReport {
            valid_magic: false,
            byte_len: data.len(),
            sha256,
            header_kind: "invalid".into(),
            fourcc: None,
            dxgi_format_id: None,
            dxgi_format_name: "INVALID".into(),
            is_srgb: false,
            width: 0,
            height: 0,
            mip_count: 0,
            pow2_ok: false,
            block4_ok: false,
            oversized_32mb: data.len() > OVERSIZED_BYTES,
            payload_crc32c: 0,
            mip_crc32c: Vec::new(),
            bc1_has_1bit_alpha: false,
        };
    }

    let height = u32::from_le_bytes(data[12..16].try_into().unwrap());
    let width = u32::from_le_bytes(data[16..20].try_into().unwrap());
    let mip_count = u32::from_le_bytes(data[28..32].try_into().unwrap()).max(1);
    let pf_flags = u32::from_le_bytes(data[80..84].try_into().unwrap());
    let fourcc_bytes = &data[84..88];
    let has_fourcc = (pf_flags & 0x4) != 0;
    let fourcc = if has_fourcc {
        Some(String::from_utf8_lossy(fourcc_bytes).to_string())
    } else {
        None
    };

    let (header_kind, dxgi_format_id, dxgi_format_name, is_srgb, payload_offset) =
        if fourcc.as_deref() == Some("DX10") && data.len() >= 148 {
            let id = u32::from_le_bytes(data[128..132].try_into().unwrap());
            let (name, srgb) = dxgi_format_info(id);
            ("dx10".to_string(), Some(id), name.to_string(), srgb, 148usize)
        } else {
            let name = fourcc.clone().unwrap_or_else(|| "UNCOMPRESSED_DX9".into());
            ("dx9".to_string(), None, name, false, 128usize)
        };

    let pow2_ok = width > 0 && height > 0 && width.is_power_of_two() && height.is_power_of_two();
    let block4_ok = width % 4 == 0 && height % 4 == 0;
    let payload = &data[payload_offset.min(data.len())..];
    let payload_crc32c = crc32c::crc32c(payload);

    let mut mip_crc32c = Vec::new();
    let mut cursor = 0usize;
    let mut mw = width;
    let mut mh = height;
    let max_mips = mip_count.min(3);
    for _ in 0..max_mips {
        if let Some(sz) = mip_size_bytes(mw, mh, &dxgi_format_name) {
            if cursor + sz <= payload.len() {
                mip_crc32c.push(crc32c::crc32c(&payload[cursor..cursor + sz]));
                cursor += sz;
            } else {
                break;
            }
        } else {
            break;
        }
        mw = (mw / 2).max(1);
        mh = (mh / 2).max(1);
    }

    let bc1_has_1bit_alpha =
        (dxgi_format_name.starts_with("BC1") || dxgi_format_name == "DXT1")
            && detect_bc1_1bit_alpha(payload);

    DdsHeaderReport {
        valid_magic: true,
        byte_len: data.len(),
        sha256,
        header_kind,
        fourcc,
        dxgi_format_id,
        dxgi_format_name,
        is_srgb,
        width,
        height,
        mip_count,
        pow2_ok,
        block4_ok,
        oversized_32mb: data.len() > OVERSIZED_BYTES,
        payload_crc32c,
        mip_crc32c,
        bc1_has_1bit_alpha,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_dx10_bc7_srgb_header() {
        let mut buf = vec![0u8; 164];
        buf[0..4].copy_from_slice(b"DDS ");
        buf[12..16].copy_from_slice(&1024u32.to_le_bytes());
        buf[16..20].copy_from_slice(&2048u32.to_le_bytes());
        buf[28..32].copy_from_slice(&11u32.to_le_bytes());
        buf[80..84].copy_from_slice(&0x4u32.to_le_bytes());
        buf[84..88].copy_from_slice(b"DX10");
        buf[128..132].copy_from_slice(&99u32.to_le_bytes());
        let r = inspect_dds_bytes(&buf);
        assert!(r.valid_magic);
        assert!(r.is_srgb);
        assert_eq!(r.dxgi_format_name, "BC7_UNORM_SRGB");
        assert!(r.pow2_ok && r.block4_ok);
    }

    #[test]
    fn computes_mip0_to_2_crc32c_and_bc1_alpha() {
        let mut buf = vec![0u8; 148 + 8 + 8 + 8];
        buf[0..4].copy_from_slice(b"DDS ");
        buf[12..16].copy_from_slice(&4u32.to_le_bytes());
        buf[16..20].copy_from_slice(&4u32.to_le_bytes());
        buf[28..32].copy_from_slice(&3u32.to_le_bytes());
        buf[80..84].copy_from_slice(&0x4u32.to_le_bytes());
        buf[84..88].copy_from_slice(b"DX10");
        buf[128..132].copy_from_slice(&71u32.to_le_bytes()); // BC1_UNORM
        // c0 <= c1 with selector index 3 (0b11) -> 1-bit alpha transparent
        buf[148..156].copy_from_slice(&[0x00, 0x00, 0x01, 0x00, 0x03, 0x00, 0x00, 0x00]);
        let r = inspect_dds_bytes(&buf);
        assert!(r.valid_magic);
        assert_eq!(r.mip_crc32c.len(), 3);
        assert!(r.bc1_has_1bit_alpha);
    }
}

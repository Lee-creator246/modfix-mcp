"""Pure-MIT DDS deep validator: Castagnoli CRC32C, mip0/1/2 hashes, BC1 1-bit alpha, truncation & color-space contract."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any


def _build_crc32c_table() -> tuple[int, ...]:
    table: list[int] = []
    for i in range(256):
        v = i
        for _ in range(8):
            v = (v >> 1) ^ 0x82F63B78 if (v & 1) else (v >> 1)
        table.append(v)
    return tuple(table)


# Precomputed Castagnoli (CRC-32C) lookup table (reversed poly 0x82F63B78)
_CRC32C_TABLE: tuple[int, ...] = _build_crc32c_table()

DXGI_NAME_TO_ID: dict[str, int] = {
    "R32G32B32A32_FLOAT": 2,
    "R16G16B16A16_FLOAT": 10,
    "R8G8B8A8_UNORM": 28,
    "R8G8B8A8_UNORM_SRGB": 29,
    "R32_FLOAT": 41,
    "R8_UNORM": 61,
    "BC1_UNORM": 71,
    "BC1_UNORM_SRGB": 72,
    "BC2_UNORM": 74,
    "BC2_UNORM_SRGB": 75,
    "BC3_UNORM": 77,
    "BC3_UNORM_SRGB": 78,
    "BC4_UNORM": 80,
    "BC4_SNORM": 81,
    "BC5_UNORM": 83,
    "BC5_SNORM": 84,
    "B8G8R8A8_UNORM": 87,
    "B8G8R8A8_UNORM_SRGB": 91,
    "BC6H_UF16": 95,
    "BC6H_SF16": 96,
    "BC7_UNORM": 98,
    "BC7_UNORM_SRGB": 99,
}

# Maps (format_name) -> (kind: "block" | "pixel", bytes_per_unit)
_FORMAT_LAYOUT: dict[str, tuple[str, int]] = {
    "DXT1": ("block", 8),
    "ATI1": ("block", 8),
    "BC4U": ("block", 8),
    "BC1_UNORM": ("block", 8),
    "BC1_UNORM_SRGB": ("block", 8),
    "BC4_UNORM": ("block", 8),
    "BC4_SNORM": ("block", 8),
    "DXT3": ("block", 16),
    "DXT5": ("block", 16),
    "ATI2": ("block", 16),
    "BC5U": ("block", 16),
    "BC2_UNORM": ("block", 16),
    "BC2_UNORM_SRGB": ("block", 16),
    "BC3_UNORM": ("block", 16),
    "BC3_UNORM_SRGB": ("block", 16),
    "BC5_UNORM": ("block", 16),
    "BC5_SNORM": ("block", 16),
    "BC6H_UF16": ("block", 16),
    "BC6H_SF16": ("block", 16),
    "BC7_UNORM": ("block", 16),
    "BC7_UNORM_SRGB": ("block", 16),
    "A32B32G32R32F": ("pixel", 16),
    "R32G32B32A32_FLOAT": ("pixel", 16),
    "A16B16G16R16F": ("pixel", 8),
    "R16G16B16A16_FLOAT": ("pixel", 8),
    "R8G8B8A8_UNORM": ("pixel", 4),
    "R8G8B8A8_UNORM_SRGB": ("pixel", 4),
    "B8G8R8A8_UNORM": ("pixel", 4),
    "B8G8R8A8_UNORM_SRGB": ("pixel", 4),
    "R32F": ("pixel", 4),
    "R32_FLOAT": ("pixel", 4),
    "R16F": ("pixel", 2),
    "R8_UNORM": ("pixel", 1),
}

_DX9_INT_FOURCC: dict[int, str] = {
    111: "R16F",
    113: "A16B16G16R16F",
    114: "R32F",
    116: "A32B32G32R32F",
}


def crc32c(data: bytes | memoryview) -> int:
    """Compute IEEE/Castagnoli CRC-32C (matches Rust `crc32c::crc32c`)."""
    crc = 0xFFFFFFFF
    tbl = _CRC32C_TABLE
    for b in data:
        crc = tbl[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def _mip_byte_size(fmt_name: str, w: int, h: int) -> int | None:
    layout = _FORMAT_LAYOUT.get(fmt_name)
    if layout is None:
        return None
    kind, unit_bytes = layout
    if kind == "block":
        bx = max(1, (w + 3) // 4)
        by = max(1, (h + 3) // 4)
        return bx * by * unit_bytes
    return max(1, w) * max(1, h) * unit_bytes


def detect_bc1_punchthrough_alpha(mip0_bytes: bytes) -> bool:
    """Return True if any 8-byte BC1/DXT1 block uses 1-bit transparent alpha (c0 <= c1 and selector == 0b11)."""
    limit = (len(mip0_bytes) // 8) * 8
    for off in range(0, limit, 8):
        c0, c1, idx = struct.unpack_from("<HHI", mip0_bytes, off)
        # Check if any 2-bit pair in `idx` is 0b11: `(idx & (idx >> 1) & 0x55555555) != 0`
        if c0 <= c1 and (idx & (idx >> 1) & 0x55555555) != 0:
            return True
    return False


def infer_texture_role(filename: str) -> str | None:
    low = filename.lower()
    if "normal" in low:
        return "normalmap"
    if "lightmap" in low or "light_map" in low:
        return "lightmap"
    if "materialmap" in low or "material_map" in low:
        return "materialmap"
    if "diffuse" in low or "albedo" in low or "basecolor" in low:
        return "diffuse"
    return None


def enrich_dds_report(
    data: bytes,
    base: dict[str, Any],
    *,
    filename: str | None = None,
    color_space_contract: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Attach CRC32C, mip0/1/2 hashes, payload truncation, BC1 alpha, and color-space contract checks."""
    out = dict(base)
    if not out.get("valid_magic"):
        out.setdefault("payload_crc32c", 0)
        out["mip_crc32c"] = {}
        out["expected_payload_bytes"] = None
        out["actual_payload_bytes"] = 0
        out["truncated_payload"] = True
        out["bc1_has_punchthrough_alpha"] = None
        out.setdefault("bc1_has_1bit_alpha", False)
        out["inferred_role"] = infer_texture_role(filename) if filename else None
        out["color_space_violations"] = []
        return out

    payload_offset = 148 if out.get("header_kind") == "dx10" else 128
    payload = memoryview(data)[payload_offset:]
    out["payload_crc32c"] = out.get("payload_crc32c") or crc32c(payload)
    out["actual_payload_bytes"] = len(payload)

    fmt_name = str(out.get("dxgi_format_name", ""))
    width = int(out.get("width", 0))
    height = int(out.get("height", 0))
    mip_count = max(int(out.get("mip_count", 1)), 1)

    native_mips = base.get("mip_crc32c") if isinstance(base.get("mip_crc32c"), list) else None
    native_bc1_flag = base.get("bc1_has_1bit_alpha") if "bc1_has_1bit_alpha" in base else None

    mip_crcs: dict[str, int] = {}
    expected_total: int | None = 0
    cursor = 0
    mip0_slice: bytes | None = None

    for lvl in range(mip_count):
        mw = max(1, width >> lvl)
        mh = max(1, height >> lvl)
        sz = _mip_byte_size(fmt_name, mw, mh)
        if sz is None:
            expected_total = None
            break
        expected_total = (expected_total or 0) + sz
        if lvl < 3 and cursor + sz <= len(payload):
            if native_mips is not None and lvl < len(native_mips):
                mip_crcs[f"mip{lvl}"] = int(native_mips[lvl])
            else:
                chunk = bytes(payload[cursor : cursor + sz])
                mip_crcs[f"mip{lvl}"] = crc32c(chunk)
                if lvl == 0:
                    mip0_slice = chunk
        cursor += sz

    out["mip_crc32c"] = mip_crcs
    out["expected_payload_bytes"] = expected_total
    out["truncated_payload"] = (
        expected_total is not None and len(payload) < expected_total
    )

    is_bc1 = fmt_name in ("DXT1", "BC1_UNORM", "BC1_UNORM_SRGB")
    if is_bc1 and native_bc1_flag is not None:
        out["bc1_has_punchthrough_alpha"] = bool(native_bc1_flag)
    elif is_bc1 and mip0_slice is not None:
        out["bc1_has_punchthrough_alpha"] = detect_bc1_punchthrough_alpha(mip0_slice)
    else:
        out["bc1_has_punchthrough_alpha"] = None
    out["bc1_has_1bit_alpha"] = bool(out["bc1_has_punchthrough_alpha"])

    role = infer_texture_role(filename) if filename else None
    out["inferred_role"] = role
    violations: list[dict[str, str]] = []
    if role and color_space_contract and role in color_space_contract:
        expected_fmt = color_space_contract[role]
        expected_srgb = "SRGB" in expected_fmt.upper()
        actual_srgb = bool(out.get("is_srgb"))
        if expected_srgb != actual_srgb or fmt_name != expected_fmt:
            violations.append(
                {
                    "role": role,
                    "expected_format": expected_fmt,
                    "actual_format": fmt_name,
                    "srgb_mismatch": str(expected_srgb != actual_srgb).lower(),
                }
            )
    out["color_space_violations"] = violations
    return out


_DXGI_ID_TO_INFO: dict[int, tuple[str, bool]] = {
    v: (k, "SRGB" in k) for k, v in DXGI_NAME_TO_ID.items()
}


def inspect_dds_header_fast(
    file_path: Path,
    *,
    color_space_contract: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Fast 148-byte DDS header + stat() validator (no full-file read or CRC32C hashing)."""
    byte_len = file_path.stat().st_size
    oversized = byte_len > 32 * 1024 * 1024
    with file_path.open("rb") as fh:
        hdr = fh.read(148)

    role = infer_texture_role(file_path.name)
    if len(hdr) < 128 or hdr[:4] != b"DDS ":
        return {
            "valid_magic": False,
            "header_only": True,
            "byte_len": byte_len,
            "sha256": None,
            "header_kind": "invalid",
            "fourcc": None,
            "dxgi_format_id": None,
            "dxgi_format_name": "INVALID",
            "is_srgb": False,
            "width": 0,
            "height": 0,
            "mip_count": 0,
            "pow2_ok": False,
            "block4_ok": False,
            "oversized_32mb": oversized,
            "payload_crc32c": None,
            "mip_crc32c": {},
            "expected_payload_bytes": None,
            "actual_payload_bytes": 0,
            "truncated_payload": True,
            "bc1_has_punchthrough_alpha": None,
            "bc1_has_1bit_alpha": False,
            "inferred_role": role,
            "color_space_violations": [],
        }

    height, width = struct.unpack_from("<II", hdr, 12)
    mip_count = max(struct.unpack_from("<I", hdr, 28)[0], 1)
    pf_flags = struct.unpack_from("<I", hdr, 80)[0]
    fourcc_raw = struct.unpack_from("<I", hdr, 84)[0] if (pf_flags & 0x4) else 0
    if not (pf_flags & 0x4):
        fourcc = None
    elif fourcc_raw in _DX9_INT_FOURCC:
        fourcc = _DX9_INT_FOURCC[fourcc_raw]
    else:
        fourcc = hdr[84:88].decode("ascii", errors="replace")

    if fourcc == "DX10" and len(hdr) >= 148:
        dxgi_id = struct.unpack_from("<I", hdr, 128)[0]
        fmt_name, is_srgb = _DXGI_ID_TO_INFO.get(dxgi_id, ("UNKNOWN_DXGI", False))
        header_kind = "dx10"
        payload_offset = 148
    else:
        dxgi_id = None
        fmt_name = fourcc or "UNCOMPRESSED_DX9"
        is_srgb = False
        header_kind = "dx9"
        payload_offset = 128

    actual_payload = max(0, byte_len - payload_offset)
    expected_total: int | None = 0
    for lvl in range(mip_count):
        mw = max(1, width >> lvl)
        mh = max(1, height >> lvl)
        sz = _mip_byte_size(fmt_name, mw, mh)
        if sz is None:
            expected_total = None
            break
        expected_total = (expected_total or 0) + sz

    pow2_ok = width > 0 and height > 0 and (width & (width - 1) == 0) and (height & (height - 1) == 0)
    block4_ok = width % 4 == 0 and height % 4 == 0

    violations: list[dict[str, str]] = []
    if role and color_space_contract and role in color_space_contract:
        expected_fmt = color_space_contract[role]
        expected_srgb = "SRGB" in expected_fmt.upper()
        if expected_srgb != is_srgb or fmt_name != expected_fmt:
            violations.append(
                {
                    "role": role,
                    "expected_format": expected_fmt,
                    "actual_format": fmt_name,
                    "srgb_mismatch": str(expected_srgb != is_srgb).lower(),
                }
            )

    return {
        "valid_magic": True,
        "header_only": True,
        "byte_len": byte_len,
        "sha256": None,
        "header_kind": header_kind,
        "fourcc": fourcc,
        "dxgi_format_id": dxgi_id,
        "dxgi_format_name": fmt_name,
        "is_srgb": is_srgb,
        "width": width,
        "height": height,
        "mip_count": mip_count,
        "pow2_ok": pow2_ok,
        "block4_ok": block4_ok,
        "oversized_32mb": oversized,
        "payload_crc32c": None,
        "mip_crc32c": {},
        "expected_payload_bytes": expected_total,
        "actual_payload_bytes": actual_payload,
        "truncated_payload": expected_total is not None and actual_payload < expected_total,
        "bc1_has_punchthrough_alpha": None,
        "bc1_has_1bit_alpha": False,
        "inferred_role": role,
        "color_space_violations": violations,
    }

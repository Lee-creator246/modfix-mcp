"""Bridge to compiled Rust `_modfix_native` PyO3 extension with pure-Python P0 fallback."""

from __future__ import annotations

import hashlib
import json
import struct
from typing import Any

from .cst_engine import enrich_cst_doc
from .dds_inspect import crc32c, enrich_dds_report

try:
    import _modfix_native  # type: ignore[import-not-found]

    NATIVE_BACKEND = "rust_pyo3"
except ImportError:
    _modfix_native = None
    NATIVE_BACKEND = "python_fallback"

EFMI_SHAPEKEY_BATCH_CONFIGS_BYTES = (2 + 33) * 16  # 560 bytes

_DXGI_FORMATS: dict[int, tuple[str, bool]] = {
    28: ("R8G8B8A8_UNORM", False),
    29: ("R8G8B8A8_UNORM_SRGB", True),
    71: ("BC1_UNORM", False),
    72: ("BC1_UNORM_SRGB", True),
    74: ("BC2_UNORM", False),
    75: ("BC2_UNORM_SRGB", True),
    77: ("BC3_UNORM", False),
    78: ("BC3_UNORM_SRGB", True),
    80: ("BC4_UNORM", False),
    81: ("BC4_SNORM", False),
    83: ("BC5_UNORM", False),
    84: ("BC5_SNORM", False),
    95: ("BC6H_UF16", False),
    96: ("BC6H_SF16", False),
    98: ("BC7_UNORM", False),
    99: ("BC7_UNORM_SRGB", True),
}


def backend_info() -> dict[str, str]:
    return {"backend": NATIVE_BACKEND}


def _is_raw_regex_section(name: str) -> bool:
    low = name.lower()
    return low.startswith("shaderregex") and low.endswith(
        (".pattern", ".insertdeclarations", ".replace")
    )


def parse_ini_cst(source: str) -> dict[str, Any]:
    if _modfix_native is not None:
        return enrich_cst_doc(json.loads(_modfix_native.parse_ini_cst_json(source)))

    has_bom = source.startswith("\ufeff")
    body = source[1:] if has_bom else source

    lines: list[dict[str, Any]] = []
    sections: list[dict[str, Any]] = []
    namespaces: list[str] = []
    syntax_quirks: list[str] = []
    in_raw_regex = False
    if_depth = 0

    for idx, raw_line in enumerate(body.splitlines(keepends=True), start=1):
        trimmed = raw_line.strip()
        if not trimmed:
            kind = "blank"
        elif trimmed.startswith("[") and trimmed.endswith("]") and "=" not in trimmed:
            sec_name = trimmed[1:-1].strip()
            if sections:
                sections[-1]["end_line"] = idx - 1
            in_raw_regex = _is_raw_regex_section(sec_name)
            sections.append(
                {
                    "name": sec_name,
                    "start_line": idx,
                    "end_line": idx,
                    "is_raw_shader_regex": in_raw_regex,
                }
            )
            kind = "section_header"
        elif in_raw_regex:
            kind = "raw_shader_regex_line"
        elif trimmed.startswith(";"):
            kind = "comment"
        else:
            low = trimmed.lower()
            if low.startswith("if ") or low == "if":
                if_depth += 1
                kind = "control_flow"
            elif low.startswith(("elif ", "else")):
                kind = "control_flow"
            elif low.startswith("endif"):
                if_depth -= 1
                kind = "control_flow"
            elif "=" in trimmed:
                lhs, rhs = trimmed.split("=", 1)
                lhs_t, rhs_t = lhs.strip(), rhs.strip()
                if lhs_t.lower() == "namespace":
                    namespaces.append(rhs_t)
                if "[" in lhs_t and "]" in lhs_t:
                    syntax_quirks.append(f"line {idx}: bracketed_lhs ({lhs_t})")
                if rhs_t.startswith(".") and len(rhs_t) > 1 and rhs_t[1].isdigit():
                    syntax_quirks.append(f"line {idx}: leading_dot_float ({rhs_t})")
                kind = "key_value"
            else:
                kind = "unknown"

        lines.append({"line_no": idx, "kind": kind, "raw": raw_line})

    if sections:
        sections[-1]["end_line"] = len(lines)

    return enrich_cst_doc(
        {
            "has_utf8_bom": has_bom,
            "lines": lines,
            "sections": sections,
            "namespaces": namespaces,
            "unbalanced_if_depth": if_depth,
            "syntax_quirks": syntax_quirks,
        }
    )


def render_ini_cst(doc: dict[str, Any]) -> str:
    prefix = "\ufeff" if doc.get("has_utf8_bom") else ""
    return prefix + "".join(line["raw"] for line in doc["lines"])


def inspect_dds_bytes(
    data: bytes,
    *,
    filename: str | None = None,
    color_space_contract: dict[str, str] | None = None,
) -> dict[str, Any]:
    if _modfix_native is not None:
        base = json.loads(_modfix_native.inspect_dds_json(data))
        return enrich_dds_report(
            data, base, filename=filename, color_space_contract=color_space_contract
        )

    sha = hashlib.sha256(data).hexdigest()
    oversized = len(data) > 32 * 1024 * 1024
    if len(data) < 128 or data[:4] != b"DDS ":
        base = {
            "valid_magic": False,
            "byte_len": len(data),
            "sha256": sha,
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
            "payload_crc32c": 0,
        }
        return enrich_dds_report(
            data, base, filename=filename, color_space_contract=color_space_contract
        )

    height, width = struct.unpack_from("<II", data, 12)
    mip_count = max(struct.unpack_from("<I", data, 28)[0], 1)
    pf_flags = struct.unpack_from("<I", data, 80)[0]
    fourcc = data[84:88].decode("ascii", errors="replace") if (pf_flags & 0x4) else None

    if fourcc == "DX10" and len(data) >= 148:
        dxgi_id = struct.unpack_from("<I", data, 128)[0]
        fmt_name, is_srgb = _DXGI_FORMATS.get(dxgi_id, ("UNKNOWN_DXGI", False))
        header_kind = "dx10"
        payload_offset = 148
    else:
        dxgi_id = None
        fmt_name = fourcc or "UNCOMPRESSED_DX9"
        is_srgb = False
        header_kind = "dx9"
        payload_offset = 128

    pow2_ok = width > 0 and height > 0 and (width & (width - 1) == 0) and (height & (height - 1) == 0)
    block4_ok = width % 4 == 0 and height % 4 == 0
    payload_crc = crc32c(memoryview(data)[payload_offset:])

    base = {
        "valid_magic": True,
        "byte_len": len(data),
        "sha256": sha,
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
        "payload_crc32c": payload_crc,
    }
    return enrich_dds_report(
        data, base, filename=filename, color_space_contract=color_space_contract
    )


def inspect_stride(data: bytes, stride: int) -> dict[str, Any]:
    if _modfix_native is not None:
        return json.loads(_modfix_native.inspect_stride_json(data, stride))
    aligned = stride > 0 and (len(data) % stride == 0)
    return {
        "byte_len": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "stride": stride,
        "aligned": aligned,
        "element_count": len(data) // stride if stride > 0 else 0,
    }


def inspect_efmi_shapekeys(
    batch_configs: bytes, vertex_ids: bytes, vertex_offsets: bytes
) -> dict[str, Any]:
    if _modfix_native is not None:
        return json.loads(
            _modfix_native.inspect_efmi_shapekeys_json(batch_configs, vertex_ids, vertex_offsets)
        )
    batch_configs_valid = len(batch_configs) == EFMI_SHAPEKEY_BATCH_CONFIGS_BYTES
    batch_start = struct.unpack_from("<I", batch_configs, 32)[0] if len(batch_configs) >= 36 else None
    ids_aligned = len(vertex_ids) % 4 == 0
    ids_count = len(vertex_ids) // 4
    expected_bytes = ids_count * 6
    return {
        "batch_configs_valid": batch_configs_valid,
        "batch_start": batch_start,
        "ids_count": ids_count,
        "offsets_expected_bytes": expected_bytes,
        "offsets_actual_bytes": len(vertex_offsets),
        "offsets_valid": ids_aligned and len(vertex_offsets) == expected_bytes,
    }

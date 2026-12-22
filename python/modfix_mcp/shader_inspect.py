"""Pure-MIT DXBC container (RDEF/ISGN/OSGN/SHDR) and HLSL/3DMigoto ASM static shader inspector."""

from __future__ import annotations

import re
import struct
from typing import Any

_SHADER_TYPE_MAP: dict[int, str] = {
    0xFFFF: "ps",
    0xFFFE: "vs",
    0x4753: "gs",
    0x4853: "hs",
    0x4453: "ds",
    0x4353: "cs",
}

_RESOURCE_TYPE_PREFIX: dict[int, tuple[str, str]] = {
    0: ("cb", "cbuffer"),
    1: ("t", "tbuffer"),
    2: ("t", "texture"),
    3: ("s", "sampler"),
    4: ("u", "uav_rwtyped"),
    5: ("t", "structured"),
    6: ("u", "uav_rwstructured"),
    7: ("t", "byteaddress"),
    8: ("u", "uav_rwbyteaddress"),
    9: ("u", "uav_append"),
    10: ("u", "uav_consume"),
    11: ("u", "uav_rwstructured_counter"),
}

_ASM_MODEL_RE = re.compile(r"^\s*([pvghdc]s_\d_\d)\b", re.MULTILINE | re.IGNORECASE)
_ASM_CB_RE = re.compile(r"\bdcl_constantbuffer\s+(cb\d+)\[(\d+)\]", re.IGNORECASE)
_ASM_TEX_RE = re.compile(r"\bdcl_resource_\S+\s+(?:\([^)]*\)\s+)?(t\d+)", re.IGNORECASE)
_ASM_UAV_RE = re.compile(r"\bdcl_uav_\S+\s+(?:\([^)]*\)\s+)?(u\d+)", re.IGNORECASE)
_HLSL_CB_RE = re.compile(r"\bcbuffer\s+(\w+)\s*:\s*register\(\s*b(\d+)\s*\)", re.IGNORECASE)
_HLSL_TEX_RE = re.compile(r"\b(?:Texture\w+|StructuredBuffer|ByteAddressBuffer)\b[^;]*?\b(\w+)\s*:\s*register\(\s*t(\d+)\s*\)", re.IGNORECASE)
_HLSL_UAV_RE = re.compile(r"\bRW\w+\b[^;]*?\b(\w+)\s*:\s*register\(\s*u(\d+)\s*\)", re.IGNORECASE)


def _read_cstr(buf: bytes, offset: int) -> str:
    if offset < 0 or offset >= len(buf):
        return ""
    end = buf.find(b"\x00", offset)
    if end < 0:
        end = len(buf)
    return buf[offset:end].decode("ascii", errors="replace")


def _parse_rdef(body: bytes) -> dict[str, Any]:
    if len(body) < 28:
        return {"shader_model": "unknown", "constant_buffers": [], "resource_bindings": []}
    cb_count, cb_offset, rb_count, rb_offset, target_ver, _flags, creator_off = struct.unpack_from(
        "<IIIIIII", body, 0
    )
    stype = (target_ver >> 16) & 0xFFFF
    major = (target_ver >> 8) & 0xFF
    minor = target_ver & 0xFF
    prefix = _SHADER_TYPE_MAP.get(stype, f"0x{stype:04x}")
    shader_model = f"{prefix}_{major}_{minor}"
    creator = _read_cstr(body, creator_off)

    constant_buffers: list[dict[str, Any]] = []
    for i in range(cb_count):
        off = cb_offset + i * 24
        if off + 24 > len(body):
            break
        name_off, var_count, var_off, size, _cb_flags, _cb_type = struct.unpack_from("<IIIIII", body, off)
        cb_name = _read_cstr(body, name_off)
        variables: list[dict[str, Any]] = []
        for vi in range(var_count):
            voff = var_off + vi * 24
            if voff + 24 > len(body):
                break
            vname_off, start_offset, vsize, _vflags, _type_off, _def_off = struct.unpack_from(
                "<IIIIII", body, voff
            )
            variables.append(
                {
                    "name": _read_cstr(body, vname_off),
                    "start_offset": start_offset,
                    "size": vsize,
                }
            )
        constant_buffers.append({"name": cb_name, "size": size, "variables": variables})

    resource_bindings: list[dict[str, Any]] = []
    for i in range(rb_count):
        off = rb_offset + i * 32
        if off + 32 > len(body):
            break
        (
            name_off,
            input_type,
            _ret_type,
            _dim,
            _num_samples,
            bind_point,
            bind_count,
            _uflags,
        ) = struct.unpack_from("<IIIIIIII", body, off)
        slot_prefix, type_name = _RESOURCE_TYPE_PREFIX.get(input_type, ("r", f"type_{input_type}"))
        resource_bindings.append(
            {
                "name": _read_cstr(body, name_off),
                "type": type_name,
                "slot": f"{slot_prefix}{bind_point}",
                "bind_point": bind_point,
                "bind_count": bind_count,
            }
        )

    return {
        "shader_model": shader_model,
        "creator": creator,
        "constant_buffers": constant_buffers,
        "resource_bindings": resource_bindings,
    }


def _parse_signature(body: bytes) -> list[dict[str, Any]]:
    if len(body) < 8:
        return []
    count, _unknown = struct.unpack_from("<II", body, 0)
    elements: list[dict[str, Any]] = []
    for i in range(count):
        off = 8 + i * 24
        if off + 24 > len(body):
            break
        name_off, sem_idx, _sys_val, _comp_type, reg, mask_rw = struct.unpack_from("<IIIIII", body, off)
        sem_name = _read_cstr(body, name_off)
        elements.append(
            {
                "semantic": f"{sem_name}{sem_idx}",
                "semantic_name": sem_name,
                "semantic_index": sem_idx,
                "register": reg,
                "mask": mask_rw & 0xFF,
            }
        )
    return elements


_DXIL_SHADER_KIND_MAP: dict[int, str] = {
    0: "ps",
    1: "vs",
    2: "gs",
    3: "hs",
    4: "ds",
    5: "cs",
    6: "lib",
    7: "rgs",
    8: "is",
    9: "ah",
    10: "ch",
    11: "ms",
    12: "call",
    13: "ms",
    14: "as",
}


def _parse_dxil_chunk(body: bytes) -> dict[str, Any]:
    """Parse DXIL program header (SM6) extracting shader model, bitcode size, and magic validation."""
    if len(body) < 24:
        return {"valid_dxil_header": False}
    program_version, _program_size_u32, dxil_magic, dxil_version, _bitcode_off, bitcode_size = (
        struct.unpack_from("<IIIIII", body, 0)
    )
    stype = (program_version >> 16) & 0xFFFF
    major = (program_version >> 4) & 0xF
    minor = program_version & 0xF
    prefix = _DXIL_SHADER_KIND_MAP.get(stype, f"kind{stype}")
    dxil_major = (dxil_version >> 8) & 0xFF
    dxil_minor = dxil_version & 0xFF
    valid_magic = dxil_magic == 0x4C495844  # "DXIL" little-endian
    return {
        "valid_dxil_header": valid_magic,
        "shader_model": f"{prefix}_{major}_{minor}",
        "dxil_version": f"{dxil_major}.{dxil_minor}",
        "bitcode_size": bitcode_size,
    }


def _parse_psv0_chunk(body: bytes) -> dict[str, Any]:
    """Parse DXIL PSV0 header enough to report version, resource binding count, and sig counts."""
    if len(body) < 4:
        return {}
    rt_info_size = struct.unpack_from("<I", body, 0)[0]
    res_offset = 4 + rt_info_size
    if res_offset + 4 > len(body):
        return {"psv_runtime_info_size": rt_info_size}
    res_count = struct.unpack_from("<I", body, res_offset)[0]
    return {
        "psv_runtime_info_size": rt_info_size,
        "psv_resource_count": res_count,
    }


def parse_dxbc_bytes(raw: bytes) -> dict[str, Any]:
    """Parse a binary DXBC/DXIL container extracting chunks, RDEF/DXIL metadata, and ISGN/OSGN signatures."""
    if len(raw) < 32 or raw[:4] != b"DXBC":
        return {"valid_dxbc": False}
    _version, total_size, chunk_count = struct.unpack_from("<III", raw, 20)
    if len(raw) < 32 + chunk_count * 4:
        return {"valid_dxbc": False}

    chunk_tags: list[str] = []
    rdef: dict[str, Any] = {"shader_model": "unknown", "constant_buffers": [], "resource_bindings": []}
    dxil_meta: dict[str, Any] | None = None
    psv_meta: dict[str, Any] | None = None
    inputs: list[dict[str, Any]] = []
    outputs: list[dict[str, Any]] = []

    for ci in range(chunk_count):
        c_off = struct.unpack_from("<I", raw, 32 + ci * 4)[0]
        if c_off + 8 > len(raw):
            continue
        tag = raw[c_off : c_off + 4].decode("ascii", errors="replace")
        c_len = struct.unpack_from("<I", raw, c_off + 4)[0]
        body = raw[c_off + 8 : c_off + 8 + c_len]
        chunk_tags.append(tag)
        if tag == "RDEF":
            rdef = _parse_rdef(body)
        elif tag == "DXIL":
            dxil_meta = _parse_dxil_chunk(body)
        elif tag == "PSV0":
            psv_meta = _parse_psv0_chunk(body)
        elif tag in ("ISGN", "ISG1"):
            inputs = _parse_signature(body)
        elif tag in ("OSGN", "OSG1"):
            outputs = _parse_signature(body)

    shader_model = rdef["shader_model"]
    if shader_model == "unknown" and dxil_meta and dxil_meta.get("shader_model"):
        shader_model = dxil_meta["shader_model"]

    result: dict[str, Any] = {
        "valid_dxbc": True,
        "is_dxil": dxil_meta is not None,
        "declared_total_size": total_size,
        "chunks": chunk_tags,
        "shader_model": shader_model,
        "creator": rdef.get("creator", ""),
        "constant_buffers": rdef["constant_buffers"],
        "resource_bindings": rdef["resource_bindings"],
        "inputs": inputs,
        "outputs": outputs,
    }
    if dxil_meta is not None:
        result["dxil_info"] = dxil_meta
    if psv_meta is not None:
        result["psv_info"] = psv_meta
    return result


def inspect_shader_bytes(raw: bytes, path_str: str) -> dict[str, Any]:
    """Inspect either binary DXBC/DXIL or text HLSL/3DMigoto ASM shaders."""
    if len(raw) >= 32 and raw[:4] == b"DXBC":
        parsed = parse_dxbc_bytes(raw)
        is_dxil = bool(parsed.get("is_dxil"))
        return {
            "path": path_str,
            "byte_len": len(raw),
            "kind": "dxil_binary" if is_dxil else "dxbc_binary",
            "bom_detected": False,
            "bom_kind": None,
            "x3000_bom_risk": False,
            "rdef_status": "parsed_dxil_native_mit" if is_dxil else "parsed_dxbc_native_mit",
            **parsed,
        }

    has_utf8_bom = raw.startswith(b"\xef\xbb\xbf")
    has_utf16_bom = raw.startswith((b"\xff\xfe", b"\xfe\xff"))
    text = raw.decode("utf-16" if has_utf16_bom else "utf-8", errors="replace")
    text = text.removeprefix("\ufeff")

    model_m = _ASM_MODEL_RE.search(text)
    shader_model = model_m.group(1).lower() if model_m else "unknown"

    cbs: dict[str, int | None] = {}
    for m in _ASM_CB_RE.finditer(text):
        cbs[m.group(1).lower()] = int(m.group(2))
    for m in _HLSL_CB_RE.finditer(text):
        cbs[f"cb{m.group(2)}"] = None

    textures: dict[str, str] = {}
    for m in _ASM_TEX_RE.finditer(text):
        textures[m.group(1).lower()] = m.group(1).lower()
    for m in _HLSL_TEX_RE.finditer(text):
        textures[f"t{m.group(2)}"] = m.group(1)

    uavs: dict[str, str] = {}
    for m in _ASM_UAV_RE.finditer(text):
        uavs[m.group(1).lower()] = m.group(1).lower()
    for m in _HLSL_UAV_RE.finditer(text):
        uavs[f"u{m.group(2)}"] = m.group(1)

    return {
        "path": path_str,
        "byte_len": len(raw),
        "kind": "text_asm_or_hlsl",
        "bom_detected": has_utf8_bom or has_utf16_bom,
        "bom_kind": "utf8" if has_utf8_bom else ("utf16" if has_utf16_bom else None),
        "x3000_bom_risk": has_utf8_bom or has_utf16_bom,
        "rdef_status": "parsed_text_declarations",
        "shader_model": shader_model,
        "declared_slots": {
            "constant_buffers": cbs,
            "textures": textures,
            "uavs": uavs,
        },
    }

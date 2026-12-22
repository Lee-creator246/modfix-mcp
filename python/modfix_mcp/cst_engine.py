"""Structured lossless CST enrichment, symbol extraction, and surgical edit helpers.

Operates on the lossless line-preserving CST produced by either `_modfix_native` (Rust)
or the pure-Python fallback, strictly preserving UTF-8 BOM, CRLF/LF line endings,
bracketed LHS (`Pool.t[0]`), leading-dot floats (`.125`), inline `;` value content,
and raw `ShaderRegex.*` blocks.
"""

from __future__ import annotations

import re
from typing import Any

_RESOURCE_REF_RE = re.compile(
    r"\b(Resource(?:\\(?:(?!->)[^\s=,()>;])+|(?:(?!->)[A-Za-z0-9_.\-])+))",
    re.IGNORECASE,
)


def classify_section(name: str) -> str:
    low = name.lower()
    if low.startswith("shaderregex"):
        return "shader_regex"
    if low.startswith("textureoverride"):
        return "texture_override"
    if low.startswith("shaderoverride"):
        return "shader_override"
    if low.startswith("resource"):
        return "resource"
    if low.startswith("commandlist"):
        return "command_list"
    if low == "constants":
        return "constants"
    if low == "present":
        return "present"
    if low.startswith("key"):
        return "key"
    if low.startswith("customshader"):
        return "custom_shader"
    if low.startswith("filter"):
        return "filter"
    if low == "include":
        return "include"
    return "other"


def _split_eol(raw: str) -> tuple[str, str]:
    if raw.endswith("\r\n"):
        return raw[:-2], "\r\n"
    if raw.endswith("\n"):
        return raw[:-1], "\n"
    return raw, ""


def _parse_kv_components(body: str) -> tuple[str, str, str, str]:
    """Return (indent, key, sep, value) preserving exact whitespace around `=`."""
    stripped_l = body.lstrip(" \t")
    indent = body[: len(body) - len(stripped_l)]
    eq_idx = stripped_l.find("=")
    if eq_idx < 0:
        return indent, stripped_l.strip(), "", ""
    lhs_raw = stripped_l[:eq_idx]
    rhs_raw = stripped_l[eq_idx + 1 :]
    key = lhs_raw.rstrip(" \t")
    pre_eq_ws = lhs_raw[len(key) :]
    rhs_lstripped = rhs_raw.lstrip(" \t")
    post_eq_ws = rhs_raw[: len(rhs_raw) - len(rhs_lstripped)]
    value = rhs_lstripped.rstrip(" \t")
    sep = f"{pre_eq_ws}={post_eq_ws}"
    return indent, key, sep, value


def enrich_cst_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """Attach structured per-line CST metadata and derived symbol index without altering raw slices."""
    section_by_line: dict[int, dict[str, Any]] = {}
    section_occ: dict[str, list[int]] = {}
    for sec in doc.get("sections", []):
        sec["kind"] = classify_section(sec["name"])
        section_by_line[sec["start_line"]] = sec
        section_occ.setdefault(sec["name"].lower(), []).append(sec["start_line"])

    current_section: dict[str, Any] | None = None
    # Track per-section attributes while scanning
    sec_attrs: dict[int, dict[str, Any]] = {}

    resources_defined: list[str] = []
    commandlists_defined: list[str] = []
    custom_shaders_defined: list[str] = []
    commandlists_called: list[str] = []
    resources_referenced: list[dict[str, Any]] = []
    filenames_referenced: list[str] = []
    filename_refs: list[dict[str, Any]] = []
    variables_declared: dict[str, list[str]] = {"global": [], "local": [], "persist": []}

    for sec in doc.get("sections", []):
        kind = sec["kind"]
        if kind == "resource":
            resources_defined.append(sec["name"])
        elif kind == "command_list":
            commandlists_defined.append(sec["name"])
        elif kind == "custom_shader":
            custom_shaders_defined.append(sec["name"])

    for line in doc.get("lines", []):
        line_no = line["line_no"]
        kind = line["kind"]
        raw = line["raw"]
        body, eol = _split_eol(raw)
        stripped_l = body.lstrip(" \t")
        indent = body[: len(body) - len(stripped_l)]

        if kind == "section_header" and line_no in section_by_line:
            current_section = section_by_line[line_no]
            sec_attrs[current_section["start_line"]] = {
                "section": current_section["name"],
                "section_kind": current_section["kind"],
                "hashes": [],
                "match_first_index": None,
                "match_index_count": None,
                "match_priority": None,
                "filter_index": None,
                "filter_index_line": None,
                "allow_duplicate_hash": None,
                "filename": None,
                "filename_line": None,
                "format": None,
                "stride": None,
                "type": None,
            }

        sec_name = current_section["name"] if current_section else None
        sec_kind = current_section["kind"] if current_section else None
        line["section"] = sec_name
        line["section_kind"] = sec_kind
        line["indent"] = indent
        line["eol"] = eol

        if kind != "key_value":
            continue

        kv_indent, key, sep, value = _parse_kv_components(body)
        line["indent"] = kv_indent
        line["key"] = key
        line["sep"] = sep
        line["value"] = value

        key_low = key.lower()
        val_clean = value.strip()
        val_nocomment = val_clean.split(";", 1)[0].strip()

        if current_section and not current_section.get("is_raw_shader_regex"):
            attrs = sec_attrs[current_section["start_line"]]
            if key_low == "hash" and val_nocomment:
                attrs["hashes"].append((val_nocomment.lower(), line_no))
            elif key_low == "match_first_index" and val_nocomment:
                attrs["match_first_index"] = val_nocomment
            elif key_low == "match_index_count" and val_nocomment:
                attrs["match_index_count"] = val_nocomment
            elif key_low == "match_priority" and val_nocomment:
                attrs["match_priority"] = val_nocomment
            elif key_low == "filter_index" and val_nocomment:
                attrs["filter_index"] = val_nocomment
                attrs["filter_index_line"] = line_no
            elif key_low == "allow_duplicate_hash" and val_nocomment:
                attrs["allow_duplicate_hash"] = val_nocomment.lower()
            elif key_low == "format" and val_nocomment:
                attrs["format"] = val_nocomment
            elif key_low == "stride" and val_nocomment:
                try:
                    attrs["stride"] = int(val_nocomment)
                except ValueError:
                    pass
            elif key_low == "type" and val_nocomment:
                attrs["type"] = val_nocomment
            elif key_low == "filename" and val_clean:
                attrs["filename"] = val_clean
                attrs["filename_line"] = line_no
                if val_clean not in filenames_referenced:
                    filenames_referenced.append(val_clean)
                filename_refs.append(
                    {
                        "filename": val_clean,
                        "section": sec_name,
                        "section_kind": sec_kind,
                        "line": line_no,
                    }
                )
            elif key_low in ("run", "post run", "pre run") and val_nocomment:
                if val_nocomment not in commandlists_called:
                    commandlists_called.append(val_nocomment)
            elif sec_kind == "constants":
                tokens = key.split()
                var_name = next((t for t in tokens if t.startswith("$")), None)
                if var_name:
                    low_tokens = [t.lower() for t in tokens]
                    if "persist" in low_tokens:
                        variables_declared["persist"].append(var_name)
                    if "global" in low_tokens:
                        variables_declared["global"].append(var_name)
                    elif "local" in low_tokens or "global" not in low_tokens:
                        variables_declared["local"].append(var_name)

            # Extract resource references from RHS values (skipping Resource section headers/type/etc.)
            if key_low not in ("filename", "type", "format", "namespace", "hash", "run", "post run", "pre run"):
                for m in _RESOURCE_REF_RE.finditer(val_nocomment):
                    rname = m.group(1).rstrip(".-")
                    if not rname or rname.lower() == "resource":
                        continue
                    resources_referenced.append(
                        {
                            "name": rname,
                            "is_namespaced": "\\" in rname,
                            "section": sec_name,
                            "line": line_no,
                        }
                    )

    hashes: list[dict[str, Any]] = []
    resource_files: dict[str, dict[str, Any]] = {}
    shader_filter_indices: list[dict[str, Any]] = []
    for sec in doc.get("sections", []):
        if sec.get("is_raw_shader_regex"):
            continue
        attrs = sec_attrs.get(sec["start_line"])
        if not attrs:
            continue
        for h_val, h_line in attrs["hashes"]:
            h_item: dict[str, Any] = {
                "hash": h_val,
                "section": attrs["section"],
                "section_kind": attrs["section_kind"],
                "match_first_index": attrs["match_first_index"],
                "line": h_line,
            }
            if attrs["match_index_count"] is not None:
                h_item["match_index_count"] = attrs["match_index_count"]
            if attrs["match_priority"] is not None:
                h_item["match_priority"] = attrs["match_priority"]
            hashes.append(h_item)

            if attrs["section_kind"] == "shader_override" and attrs["filter_index"] is not None:
                shader_filter_indices.append(
                    {
                        "hash": h_val,
                        "filter_index": attrs["filter_index"],
                        "section": attrs["section"],
                        "allow_duplicate_hash": attrs["allow_duplicate_hash"],
                        "line": attrs["filter_index_line"] or h_line,
                    }
                )

        if attrs["section_kind"] == "resource":
            resource_files[attrs["section"].lower()] = {
                "section": attrs["section"],
                "filename": attrs["filename"],
                "format": attrs["format"],
                "stride": attrs["stride"],
                "type": attrs["type"],
                "line": attrs["filename_line"] or sec["start_line"],
            }

    duplicate_sections = [
        {"name": name, "lines": line_nos}
        for name, line_nos in section_occ.items()
        if len(line_nos) > 1
    ]

    doc["symbols"] = {
        "hashes": hashes,
        "resources_defined": resources_defined,
        "resources_referenced": resources_referenced,
        "commandlists_defined": commandlists_defined,
        "custom_shaders_defined": custom_shaders_defined,
        "commandlists_called": commandlists_called,
        "filenames_referenced": filenames_referenced,
        "filename_refs": filename_refs,
        "resource_files": resource_files,
        "shader_filter_indices": shader_filter_indices,
        "variables_declared": variables_declared,
        "duplicate_sections": duplicate_sections,
    }
    return doc


def rebuild_kv_line(
    line: dict[str, Any],
    *,
    new_key: str | None = None,
    new_value: str | None = None,
) -> str:
    """Losslessly rewrite a single `key_value` CST line while preserving indent, separator, and EOL."""
    indent = line.get("indent", "")
    key = new_key if new_key is not None else line["key"]
    sep = line.get("sep") or " = "
    val = new_value if new_value is not None else line["value"]
    eol = line.get("eol", "")
    return f"{indent}{key}{sep}{val}{eol}"


def comment_out_line(line: dict[str, Any]) -> str:
    """Prefix a CST line with `; ` preserving its original indentation and EOL."""
    raw = line["raw"]
    body, eol = _split_eol(raw)
    stripped_l = body.lstrip(" \t")
    if stripped_l.startswith(";"):
        return raw
    indent = body[: len(body) - len(stripped_l)]
    return f"{indent}; {stripped_l}{eol}"


def render_cst_raw_lines(doc: dict[str, Any], raw_lines: list[str]) -> str:
    prefix = "\ufeff" if doc.get("has_utf8_bom") else ""
    return prefix + "".join(raw_lines)

"""EFMI (Arknights: Endfield) declarative contract checks and lossless CST patch planners.

MergedSkeleton buffer contract (EFMI 1.5.1+)
--------------------------------------------
The EFMI core ``MergedSkeleton*.hlsl`` shaders bind ``ResourceMergedSkeletonDataRW`` as
``RWStructuredBuffer<float4>``. Mods built from older templates still declare the section as
``type = RWBuffer`` + ``format = R32G32B32A32_FLOAT`` (or even ``type = Buffer``). The UAV
binding then fails *silently*: the skin falls back to the vanilla model or only the face renders.

The fix is vendor independent: ``type = RWStructuredBuffer``, ``stride = 16`` and no ``format``
line. Everything here works on the lossless CST (``parse_ini_cst``); nothing rewrites INI text
with regular expressions, and the planner is a pure function (dry run) that the existing
``patch_plan_ini`` op pipeline applies through its ``raw_out`` line list.
"""

from __future__ import annotations

from typing import Any

from .cst_engine import comment_out_line, rebuild_kv_line, render_cst_raw_lines

MERGED_SKELETON_RULE_ID = "EFMI_MERGED_SKELETON_LEGACY_BUFFER"
MERGED_SKELETON_FIX_OP = "fix_efmi_merged_skeleton_buffer"
LEGACY_INTEL_RULE_ID = "EFMI_INTEL_RWSTRUCTUREDBUFFER"

_DEFAULT_CONTRACT: dict[str, Any] = {
    "section": "ResourceMergedSkeletonDataRW",
    "required_type": "RWStructuredBuffer",
    "required_stride": 16,
    "forbidden_keys": ["format"],
    "since": "EFMI 1.5.1",
}


def merged_skeleton_contract(rules: dict[str, Any] | None) -> dict[str, Any]:
    """Return the effective contract: rules/games/efmi.json values over built-in defaults."""
    contract = dict(_DEFAULT_CONTRACT)
    declared = (rules or {}).get("merged_skeleton_contract")
    if isinstance(declared, dict):
        contract.update({k: v for k, v in declared.items() if v is not None})
    contract["forbidden_keys"] = [str(k).lower() for k in contract.get("forbidden_keys") or []]
    contract["required_stride"] = int(contract["required_stride"])
    return contract


def _value_no_comment(line: dict[str, Any]) -> str:
    return str(line.get("value", "")).split(";", 1)[0].strip()


def _replace_value_keep_comment(value: str, new_value: str) -> str:
    """Swap the value part of `value` while keeping any inline `; comment` byte-for-byte."""
    idx = value.find(";")
    if idx < 0:
        return new_value
    head = value[:idx]
    ws = head[len(head.rstrip(" \t")) :]
    return f"{new_value}{ws}{value[idx:]}"


def _target_sections(doc: dict[str, Any], section_name: str) -> list[dict[str, Any]]:
    want = section_name.lower()
    return [
        sec
        for sec in doc.get("sections", [])
        if not sec.get("is_raw_shader_regex") and str(sec.get("name", "")).strip().lower() == want
    ]


def _section_kv_indices(doc: dict[str, Any], sec: dict[str, Any]) -> list[int]:
    lines = doc["lines"]
    return [
        i
        for i in range(sec["start_line"], sec["end_line"])  # skip header (start_line - 1)
        if i < len(lines) and lines[i]["kind"] == "key_value"
    ]


def _inspect_section(doc: dict[str, Any], sec: dict[str, Any], contract: dict[str, Any]) -> dict[str, Any]:
    lines = doc["lines"]
    type_idx: list[int] = []
    stride_idx: list[int] = []
    forbidden_idx: list[int] = []
    for i in _section_kv_indices(doc, sec):
        k_low = str(lines[i].get("key", "")).strip().lower()
        if k_low == "type":
            type_idx.append(i)
        elif k_low == "stride":
            stride_idx.append(i)
        elif k_low in contract["forbidden_keys"]:
            forbidden_idx.append(i)

    req_type = str(contract["required_type"]).lower()
    req_stride = contract["required_stride"]
    bad_types = [i for i in type_idx if _value_no_comment(lines[i]).lower() != req_type]
    bad_strides: list[int] = []
    for i in stride_idx:
        try:
            ok = int(_value_no_comment(lines[i])) == req_stride
        except ValueError:
            ok = False
        if not ok:
            bad_strides.append(i)
    return {
        "type_idx": type_idx,
        "stride_idx": stride_idx,
        "forbidden_idx": forbidden_idx,
        "bad_types": bad_types,
        "bad_strides": bad_strides,
    }


def lint_merged_skeleton_section(
    doc: dict[str, Any],
    sec: dict[str, Any],
    rules: dict[str, Any] | None,
    *,
    file_rel: str,
    gpu_vendor: str = "unknown",
    emit_legacy_alias: bool = True,
) -> list[dict[str, Any]]:
    """Diagnostics for one CST section; returns [] unless it is the MergedSkeleton RW section.

    One ``EFMI_MERGED_SKELETON_LEGACY_BUFFER`` error (vendor independent) per violating section.
    When the old trigger (``type = RWBuffer``) is present and ``emit_legacy_alias`` is true, the
    pre-1.5.1 ``EFMI_INTEL_RWSTRUCTUREDBUFFER`` id is also returned, downgraded to ``info`` and
    marked as superseded, so callers that key on the old id keep working without a second
    error being counted.
    """
    contract = merged_skeleton_contract(rules)
    if sec.get("is_raw_shader_regex"):
        return []
    if str(sec.get("name", "")).strip().lower() != str(contract["section"]).lower():
        return []

    lines = doc["lines"]
    info = _inspect_section(doc, sec, contract)
    req_type = contract["required_type"]
    req_stride = contract["required_stride"]
    problems: list[str] = []
    if not info["type_idx"]:
        problems.append(f"missing `type = {req_type}`")
    for i in info["bad_types"]:
        problems.append(f"line {lines[i]['line_no']}: `type = {_value_no_comment(lines[i])}`")
    if not info["stride_idx"]:
        problems.append(f"missing `stride = {req_stride}`")
    for i in info["bad_strides"]:
        problems.append(f"line {lines[i]['line_no']}: `stride = {_value_no_comment(lines[i])}`")
    for i in info["forbidden_idx"]:
        problems.append(f"line {lines[i]['line_no']}: illegal `{lines[i]['key'].strip()} =` key")
    if not problems:
        return []

    anchor = (info["bad_types"] or info["type_idx"] or [sec["start_line"] - 1])[0]
    line_no = lines[anchor]["line_no"] if anchor < len(lines) else sec["start_line"]
    diags: list[dict[str, Any]] = [
        {
            "severity": "error",
            "rule_id": MERGED_SKELETON_RULE_ID,
            "file": file_rel,
            "line": line_no,
            "message": (
                f"[{sec['name']}] must be `type = {req_type}` + `stride = {req_stride}` with no "
                f"`format =` ({contract.get('since', 'EFMI 1.5.1')} core MergedSkeleton*.hlsl binds "
                f"RWStructuredBuffer<float4>; otherwise the UAV bind silently fails and the skin "
                f"falls back to vanilla / face-only). Found: {'; '.join(problems)}. "
                f"Fix op: `{MERGED_SKELETON_FIX_OP}`."
            ),
        }
    ]
    if emit_legacy_alias and any(
        _value_no_comment(lines[i]).lower() == "rwbuffer" for i in info["type_idx"]
    ):
        diags.append(
            {
                "severity": "info",
                "rule_id": LEGACY_INTEL_RULE_ID,
                "file": file_rel,
                "line": line_no,
                "message": (
                    f"Superseded by {MERGED_SKELETON_RULE_ID} (vendor independent since "
                    f"{contract.get('since', 'EFMI 1.5.1')}; gpu_vendor={gpu_vendor})."
                ),
            }
        )
    return diags


def lint_merged_skeleton_contract(
    doc: dict[str, Any],
    rules: dict[str, Any] | None,
    *,
    file_rel: str,
    gpu_vendor: str = "unknown",
    emit_legacy_alias: bool = True,
) -> list[dict[str, Any]]:
    """Whole-document variant of :func:`lint_merged_skeleton_section`."""
    out: list[dict[str, Any]] = []
    for sec in doc.get("sections", []):
        out.extend(
            lint_merged_skeleton_section(
                doc,
                sec,
                rules,
                file_rel=file_rel,
                gpu_vendor=gpu_vendor,
                emit_legacy_alias=emit_legacy_alias,
            )
        )
    return out


def _doc_eol(doc: dict[str, Any]) -> str:
    for ln in doc.get("lines", []):
        eol = ln.get("eol")
        if eol:
            return eol
    return "\n"


def plan_merged_skeleton_buffer_edits(
    doc: dict[str, Any],
    rules: dict[str, Any] | None = None,
    *,
    format_action: str = "remove",
) -> tuple[dict[int, str], str | None]:
    """Plan the `fix_efmi_merged_skeleton_buffer` op as line edits on the CST.

    Returns ``(edits, description)`` where ``edits`` maps a 0-based index into ``doc["lines"]``
    to that line's replacement raw text: ``""`` drops the line, a multi-line string inserts
    lines after it. Apply with ``raw_out[i] = new_raw`` (the shape ``_apply_cst_op`` uses) or
    :func:`apply_line_edits`. Only the MergedSkeleton RW section(s) are touched; already
    correct input yields ``({}, None)`` so the op is idempotent.

    ``format_action``: ``"remove"`` (default, matches the repair pipeline) or ``"comment"``
    (keeps a ``; format = ...`` trace line).
    """
    if format_action not in ("remove", "comment"):
        raise ValueError(f"format_action must be 'remove' or 'comment', got {format_action!r}")
    contract = merged_skeleton_contract(rules)
    req_type = str(contract["required_type"])
    req_stride = str(contract["required_stride"])
    lines = doc["lines"]
    default_eol = _doc_eol(doc)
    edits: dict[int, str] = {}
    fixed_sections = 0

    for sec in _target_sections(doc, str(contract["section"])):
        info = _inspect_section(doc, sec, contract)
        sec_edits: dict[int, str] = {}

        for i in info["bad_types"]:
            ln = lines[i]
            sec_edits[i] = rebuild_kv_line(ln, new_value=_replace_value_keep_comment(ln["value"], req_type))
        for i in info["bad_strides"]:
            ln = lines[i]
            sec_edits[i] = rebuild_kv_line(ln, new_value=_replace_value_keep_comment(ln["value"], req_stride))
        for i in info["forbidden_idx"]:
            sec_edits[i] = "" if format_action == "remove" else comment_out_line(lines[i])

        # Insert missing `type` / `stride` lines, formatted like the section's existing keys.
        missing: list[str] = []
        if not info["type_idx"]:
            missing.append(f"type{{sep}}{req_type}")
        if not info["stride_idx"]:
            missing.append(f"stride{{sep}}{req_stride}")
        if missing:
            kv_idx = _section_kv_indices(doc, sec)
            style = lines[(info["type_idx"] or kv_idx or [sec["start_line"] - 1])[0]]
            is_kv = style["kind"] == "key_value"
            indent = style.get("indent", "") if is_kv else ""
            sep = (style.get("sep") or " = ") if is_kv else " = "
            anchor = info["type_idx"][0] if info["type_idx"] else sec["start_line"] - 1
            base = sec_edits.get(anchor, lines[anchor]["raw"])
            anchor_eol = lines[anchor].get("eol") or ""
            if base == "":
                base_body, base_eol = "", ""
            elif anchor_eol and base.endswith(anchor_eol):
                base_body, base_eol = base[: -len(anchor_eol)], anchor_eol
            else:
                base_body, base_eol = base, ""
            eol = anchor_eol or default_eol
            new_lines = [f"{indent}{m.format(sep=sep)}" for m in missing]
            if base_eol:
                # Anchor ends with a newline: inserted lines each carry the file's EOL.
                sec_edits[anchor] = base_body + base_eol + "".join(nl + eol for nl in new_lines)
            else:
                # Anchor was the last line without EOL: keep "no trailing newline" at EOF.
                joined = eol.join(new_lines)
                sec_edits[anchor] = (base_body + eol if base_body else "") + joined

        if sec_edits:
            fixed_sections += 1
            edits.update(sec_edits)

    if not edits:
        return {}, None
    desc = (
        f"Upgraded {fixed_sections} [{contract['section']}] section(s) to "
        f"`type = {req_type}` + `stride = {req_stride}` and "
        f"{'removed' if format_action == 'remove' else 'commented out'} legacy `format =` "
        f"({contract.get('since', 'EFMI 1.5.1')} MergedSkeleton RWStructuredBuffer<float4> contract)"
    )
    return edits, desc


def apply_line_edits(doc: dict[str, Any], edits: dict[int, str]) -> str:
    """Render the document with `edits` applied, preserving BOM and every untouched raw line."""
    raw_out = [ln["raw"] for ln in doc["lines"]]
    for idx, new_raw in edits.items():
        raw_out[idx] = new_raw
    return render_cst_raw_lines(doc, raw_out)

"""WP-A: EFMI 1.5.1 MergedSkeleton buffer contract (lint + lossless CST planner).

[ResourceMergedSkeletonDataRW] must be `type = RWStructuredBuffer` + `stride = 16` without a
`format =` line; legacy `RWBuffer`/`Buffer` silently breaks the UAV bind (vanilla / face-only).
All data below is synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from modfix_mcp.efmi_rules import (
    LEGACY_INTEL_RULE_ID,
    MERGED_SKELETON_RULE_ID,
    apply_line_edits,
    lint_merged_skeleton_contract,
    lint_merged_skeleton_section,
    merged_skeleton_contract,
    plan_merged_skeleton_buffer_edits,
)
from modfix_mcp.native_bridge import parse_ini_cst, render_ini_cst

RULES = json.loads(
    (Path(__file__).resolve().parents[1] / "rules" / "games" / "efmi.json").read_text(encoding="utf-8")
)


def _lint(text: str, gpu_vendor: str = "unknown") -> list[dict]:
    return lint_merged_skeleton_contract(
        parse_ini_cst(text), RULES, file_rel="mod.ini", gpu_vendor=gpu_vendor
    )


def _fix(text: str, **kw) -> tuple[str, str | None, dict[int, str]]:
    doc = parse_ini_cst(text)
    edits, desc = plan_merged_skeleton_buffer_edits(doc, RULES, **kw)
    return apply_line_edits(doc, edits), desc, edits


def _rule_ids(diags: list[dict]) -> list[str]:
    return [d["rule_id"] for d in diags]


def test_rules_json_declares_contract_and_keeps_existing_keys() -> None:
    c = RULES["merged_skeleton_contract"]
    assert c["section"] == "ResourceMergedSkeletonDataRW"
    assert c["required_type"] == "RWStructuredBuffer"
    assert c["required_stride"] == 16
    assert c["forbidden_keys"] == ["format"]
    assert c["since"] == "EFMI 1.5.1"
    # Existing keys untouched (NVIDIA ResourceConfigWithBones rule is a different section).
    assert RULES["gpu_vendor_rules"]["intel"]["required_type"] == "RWStructuredBuffer"
    assert RULES["gpu_vendor_rules"]["nvidia"]["section"] == "ResourceConfigWithBones"
    assert RULES["gpu_vendor_rules"]["nvidia"]["preferred_type"] == "RWBuffer"
    assert RULES["binary_contracts"]["non_merged_crossib_vb2_strides"] == [12, 4]
    eff = merged_skeleton_contract(RULES)
    assert eff["required_stride"] == 16 and eff["forbidden_keys"] == ["format"]
    assert merged_skeleton_contract(None)["section"] == "ResourceMergedSkeletonDataRW"


def test_rwbuffer_with_format_is_error_and_fixed() -> None:
    src = (
        "[ResourceMergedSkeletonDataRW]\n"
        "type = RWBuffer\n"
        "format = R32G32B32A32_FLOAT\n"
        "\n"
        "[TextureOverrideFakeBody]\n"
        "hash = 0badf00d\n"
    )
    diags = _lint(src)
    assert _rule_ids(diags) == [MERGED_SKELETON_RULE_ID, LEGACY_INTEL_RULE_ID]
    assert diags[0]["severity"] == "error"
    assert diags[0]["line"] == 2
    # Legacy alias stays visible for old callers but never counts as a second error.
    assert diags[1]["severity"] == "info"

    out, desc, _ = _fix(src)
    assert out == (
        "[ResourceMergedSkeletonDataRW]\n"
        "type = RWStructuredBuffer\n"
        "stride = 16\n"
        "\n"
        "[TextureOverrideFakeBody]\n"
        "hash = 0badf00d\n"
    )
    assert desc and "RWStructuredBuffer" in desc


def test_plain_buffer_type_is_error_and_gets_stride_inserted() -> None:
    src = "[ResourceMergedSkeletonDataRW]\n    type = Buffer\n    filename = fake.buf\n"
    diags = _lint(src)
    assert _rule_ids(diags) == [MERGED_SKELETON_RULE_ID]  # no RWBuffer -> no legacy alias
    assert "type = Buffer" in diags[0]["message"]
    out, _, _ = _fix(src)
    assert out == (
        "[ResourceMergedSkeletonDataRW]\n"
        "    type = RWStructuredBuffer\n"
        "    stride = 16\n"
        "    filename = fake.buf\n"
    )


@pytest.mark.parametrize("vendor", ["intel", "nvidia", "amd", "unknown"])
def test_rule_is_vendor_independent(vendor: str) -> None:
    diags = _lint("[ResourceMergedSkeletonDataRW]\ntype = RWBuffer\n", gpu_vendor=vendor)
    assert diags[0]["rule_id"] == MERGED_SKELETON_RULE_ID
    assert diags[0]["severity"] == "error"


def test_correct_section_yields_no_diag_and_no_edits() -> None:
    src = (
        "[ResourceMergedSkeletonDataRW]\n"
        "type = rwstructuredbuffer ; case-insensitive value\n"
        "stride = 16 ; float4\n"
        "[ResourceConfigWithBones]\n"
        "type = RWBuffer\n"
        "format = R32G32B32A32_FLOAT\n"
    )
    assert _lint(src) == []
    doc = parse_ini_cst(src)
    assert plan_merged_skeleton_buffer_edits(doc, RULES) == ({}, None)


def test_crlf_bom_comments_and_other_sections_preserved() -> None:
    src = (
        "\ufeff; header comment\r\n"
        "namespace = EFMI\\FakeChar\r\n"
        "[ResourceMergedSkeletonDataRW]\r\n"
        "; keep this comment\r\n"
        "type\t=\tRWBuffer ; legacy template\r\n"
        "format = R32G32B32A32_FLOAT\r\n"
        "stride = 32 ; wrong\r\n"
        "[ShaderRegexFake.Pattern]\r\n"
        "type = RWBuffer\r\n"
        "format = R32G32B32A32_FLOAT\r\n"
        "[TextureOverrideFake]\r\n"
        "Pool.t[0] = ref ps-t0\r\n"
        "$scale = .125 ; inline\r\n"
    )
    out, _, edits = _fix(src)
    assert out.startswith("\ufeff")
    assert "\n" not in out.replace("\r\n", "")  # no bare LF introduced
    assert out == (
        "\ufeff; header comment\r\n"
        "namespace = EFMI\\FakeChar\r\n"
        "[ResourceMergedSkeletonDataRW]\r\n"
        "; keep this comment\r\n"
        "type\t=\tRWStructuredBuffer ; legacy template\r\n"
        "stride = 16 ; wrong\r\n"
        "[ShaderRegexFake.Pattern]\r\n"
        "type = RWBuffer\r\n"
        "format = R32G32B32A32_FLOAT\r\n"
        "[TextureOverrideFake]\r\n"
        "Pool.t[0] = ref ps-t0\r\n"
        "$scale = .125 ; inline\r\n"
    )
    # Only lines inside the target section were edited.
    doc = parse_ini_cst(src)
    sec = next(s for s in doc["sections"] if s["name"] == "ResourceMergedSkeletonDataRW")
    assert all(sec["start_line"] - 1 <= i < sec["end_line"] for i in edits)


def test_idempotent_apply_then_replan_is_noop() -> None:
    for src in (
        "\ufeff[ResourceMergedSkeletonDataRW]\r\ntype = RWBuffer\r\nformat = R32G32B32A32_FLOAT\r\n",
        "[ResourceMergedSkeletonDataRW]\ntype = Buffer\n",
        "[ResourceMergedSkeletonDataRW]\nformat = R32G32B32A32_FLOAT\nstride = 4\nstride = 16\n",
        "[ResourceMergedSkeletonDataRW]",  # empty section at EOF without newline
    ):
        once, desc, _ = _fix(src)
        assert desc is not None
        doc2 = parse_ini_cst(once)
        assert plan_merged_skeleton_buffer_edits(doc2, RULES) == ({}, None)
        assert lint_merged_skeleton_contract(doc2, RULES, file_rel="mod.ini") == []
        # Lossless CST round trip of the result.
        assert render_ini_cst(doc2) == once


def test_section_name_case_insensitive() -> None:
    src = "[resourcemergedskeletondatarw]\nTYPE = RWBUFFER\nFormat = R32G32B32A32_FLOAT\n"
    assert _rule_ids(_lint(src))[0] == MERGED_SKELETON_RULE_ID
    out, _, _ = _fix(src)
    assert out == "[resourcemergedskeletondatarw]\nTYPE = RWStructuredBuffer\nstride = 16\n"


def test_missing_type_and_stride_inserted_at_eof_without_newline() -> None:
    out, _, _ = _fix("[A]\nx = 1\n[ResourceMergedSkeletonDataRW]")
    assert out == "[A]\nx = 1\n[ResourceMergedSkeletonDataRW]\ntype = RWStructuredBuffer\nstride = 16"
    out2, _, _ = _fix("[ResourceMergedSkeletonDataRW]\ntype = RWBuffer")
    assert out2 == "[ResourceMergedSkeletonDataRW]\ntype = RWStructuredBuffer\nstride = 16"


def test_format_action_comment_keeps_trace_line() -> None:
    out, desc, _ = _fix(
        "[ResourceMergedSkeletonDataRW]\ntype = RWBuffer\nformat = R32G32B32A32_FLOAT\n",
        format_action="comment",
    )
    assert out == (
        "[ResourceMergedSkeletonDataRW]\n"
        "type = RWStructuredBuffer\n"
        "stride = 16\n"
        "; format = R32G32B32A32_FLOAT\n"
    )
    assert desc and "commented out" in desc
    with pytest.raises(ValueError):
        plan_merged_skeleton_buffer_edits(parse_ini_cst("[A]\n"), RULES, format_action="drop")


def test_section_hook_only_fires_for_target_section_and_skips_shader_regex() -> None:
    doc = parse_ini_cst(
        "[ResourceConfigWithBones]\ntype = RWBuffer\n"
        "[ShaderRegexResourceMergedSkeletonDataRW]\ntype = RWBuffer\n"
    )
    for sec in doc["sections"]:
        assert lint_merged_skeleton_section(doc, sec, RULES, file_rel="mod.ini") == []


def test_legacy_alias_can_be_disabled() -> None:
    doc = parse_ini_cst("[ResourceMergedSkeletonDataRW]\ntype = RWBuffer\n")
    diags = lint_merged_skeleton_contract(doc, RULES, file_rel="mod.ini", emit_legacy_alias=False)
    assert _rule_ids(diags) == [MERGED_SKELETON_RULE_ID]


def test_repairs_output_of_legacy_intel_op_with_duplicate_stride() -> None:
    """The old `fix_efmi_intel_rw` turns `format` into a 2nd `stride`; the new op must still converge."""
    from modfix_mcp.tools.f5_patch import _apply_cst_op

    src = "[ResourceMergedSkeletonDataRW]\ntype = Buffer\nstride = 4\nformat = R32G32B32A32_FLOAT\n"
    legacy_text, _ = _apply_cst_op(parse_ini_cst(src), "fix_efmi_intel_rw")
    assert legacy_text == src  # old op ignores `type = Buffer` entirely
    out, _, _ = _fix(legacy_text)
    assert out == "[ResourceMergedSkeletonDataRW]\ntype = RWStructuredBuffer\nstride = 16\n"

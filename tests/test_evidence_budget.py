"""Verify Evidence-First persistence and 16 KB response budget projection (REA #1065)."""

from pathlib import Path

from modfix_mcp.evidence import EvidenceStore


def test_oversized_payload_triggers_budget_guard_and_paginated_query(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path / ".modfix", session_id="sess_budget")
    big_rows = [{"draw_id": i, "ib": f"{i:08x}", "note": "x" * 200} for i in range(200)]
    payload = {"draw_calls": big_rows}

    ref, projected, truncated = store.project_or_budget("dump_parse_frame_analysis", payload, budget_bytes=2048)
    assert truncated is True
    assert projected["resource_constraint"] == "response_budget_exceeded"
    assert Path(ref.stored_path).exists()

    page = store.query(
        evidence_id=ref.evidence_id,
        list_key="draw_calls",
        fields=["draw_id", "ib"],
        offset=10,
        limit=5,
    )
    assert page["total_rows"] == 200
    assert len(page["items"]) == 5
    assert page["items"][0] == {"draw_id": 10, "ib": "0000000a"}
    assert page["next_cursor"] == 15

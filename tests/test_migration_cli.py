"""CLI `modfix-mcp migrate snapshot|propose|promote` mirrors the F4 dump-migration MCP tools."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from modfix_mcp.cli import main as cli_main
from test_hash_migration import _make_dumps


def _run(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, dict]:
    rc = cli_main(argv)
    return rc, json.loads(capsys.readouterr().out)


def test_cli_migrate_snapshot_propose_promote_roundtrip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old, new = _make_dumps(tmp_path)
    state = tmp_path / ".modfix"

    rc, snap = _run(
        capsys,
        ["migrate", "snapshot", str(old), "--game", "gimi", "--game-version", "1.0",
         "--state-root", str(state)],
    )
    assert rc == 0
    snap_path = Path(snap["staged_snapshot_path"])
    assert snap_path.is_file()
    assert snap["resource_counts"]

    rc, prop = _run(
        capsys,
        ["migrate", "propose", str(snap_path), str(new), "--game", "gimi",
         "--to-version", "1.1", "--state-root", str(state)],
    )
    assert rc == 0
    assert prop["candidate_count"] > 0
    cand_path = Path(prop["staged_candidates_path"])
    assert cand_path.name == "gimi_migration_candidates_1.0_to_1.1.json"
    # Summary only: the full candidate list stays in the staged file.
    assert "candidates" not in prop

    out_catalog = tmp_path / "out" / "gimi_migrations.json"
    rc, promo = _run(
        capsys,
        ["migrate", "promote", str(cand_path), "--output", str(out_catalog),
         "--state-root", str(state)],
    )
    assert rc == 0
    assert promo["migrations"]["a0000001"] == "d0000001"
    assert promo["written_to"] == str(out_catalog.resolve())
    written = json.loads(out_catalog.read_text(encoding="utf-8"))
    assert written["migrations"] == promo["migrations"]
    assert "migration_meta" in written
    # Dump folders stay read-only.
    assert not any(p.suffix == ".json" for p in old.iterdir())


def test_cli_migrate_promote_missing_file_returns_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, out = _run(
        capsys,
        ["migrate", "promote", str(tmp_path / "nope.json"), "--state-root", str(tmp_path / "s")],
    )
    assert rc == 1
    assert out["ok"] is False
    assert "FileNotFoundError" in out["error"]

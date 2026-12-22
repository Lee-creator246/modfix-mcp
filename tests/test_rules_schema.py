"""Validate declarative game rule packs cover all 5 XXMI mainlines + host manager markers."""

import json
from pathlib import Path

RULES_ROOT = Path(__file__).resolve().parents[1] / "rules"


def test_all_five_xxmi_game_rule_packs_present_and_valid() -> None:
    expected_games = {"gimi", "srmi", "zzmi", "wwmi", "efmi"}
    for game in expected_games:
        p = RULES_ROOT / "games" / f"{game}.json"
        assert p.exists(), f"Missing rule pack: {p}"
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["game_id"] == game
        assert isinstance(data["preflight_gates"], list) and len(data["preflight_gates"]) >= 2
        assert isinstance(data["non_idempotent_blacklist"], list)


def test_manager_markers_file_present() -> None:
    p = RULES_ROOT / "managers" / "known_markers.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    for marker in (".JASM_", "nhd.json", "_emm_notes.json", "EFMI-MCP"):
        assert marker in data["ignored_markers"]

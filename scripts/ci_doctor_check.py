"""Cross-platform doctor invariant gate.

Runs ``modfix-mcp doctor`` and fails if the registered tool counts, rule packs or
native backend drift, or if doctor leaves a stray ``.modfix`` directory behind.

This file is the single source of truth for the expected counts: both GitHub CI
and ``scripts/verify.ps1`` (step 3) call it. When a change adds, removes or moves
an MCP tool between families, update the constants below and nothing else.

Usage: python scripts/ci_doctor_check.py [--expect-backend rust_pyo3|python_fallback]
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

EXPECTED_TOOLS_TOTAL = 37
EXPECTED_ACTIVE_TOOLS = 30
EXPECTED_RULE_PACKS = 5


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--expect-backend", choices=["rust_pyo3", "python_fallback"])
    args = parser.parse_args()

    repo = Path(__file__).resolve().parents[1]
    modfix_existed = (repo / ".modfix").exists()
    exe = shutil.which("modfix-mcp")
    cmd = [exe, "doctor"] if exe else [sys.executable, "-m", "modfix_mcp.cli", "doctor"]
    proc = subprocess.run(
        cmd, cwd=repo, check=False, capture_output=True, text=True, encoding="utf-8"
    )
    if proc.returncode != 0:
        print(f"[FAIL] doctor exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}")
        return 1

    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        print(f"[FAIL] doctor printed invalid JSON: {exc}\n{proc.stdout[-1000:]}")
        return 1
    backend = info.get("native_bridge", {}).get("backend")
    total = info.get("registered_tools_total")
    active = info.get("default_active_tools")
    packs = len(info.get("game_rule_packs", []))
    stray = (not modfix_existed) and (repo / ".modfix").exists()

    problems = []
    if total != EXPECTED_TOOLS_TOTAL:
        problems.append(f"registered_tools_total={total} (expected {EXPECTED_TOOLS_TOTAL})")
    if active != EXPECTED_ACTIVE_TOOLS:
        problems.append(f"default_active_tools={active} (expected {EXPECTED_ACTIVE_TOOLS})")
    if packs != EXPECTED_RULE_PACKS:
        problems.append(f"game_rule_packs={packs} (expected {EXPECTED_RULE_PACKS})")
    if stray:
        problems.append("doctor created a stray .modfix directory")
    if args.expect_backend and backend != args.expect_backend:
        problems.append(f"backend={backend} (expected {args.expect_backend})")

    if problems:
        print("[FAIL] doctor invariant: " + "; ".join(problems))
        return 1
    print(f"[PASS] doctor (backend={backend}, tools={total}/{active}, rules={packs})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

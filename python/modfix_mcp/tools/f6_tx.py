"""Family 6: ONLY write gate — Staging, content-addressed snapshot backup, security guards, idempotency ledger, and atomic rollback (P0)."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..contracts import AppliedFile, ToolFamily, TxReceipt
from ..registry import ToolSpec

if TYPE_CHECKING:
    from ..server import ModfixContext


def _ledger_path(state_root: Path) -> Path:
    state_root.mkdir(parents=True, exist_ok=True)
    return state_root / "tx_ledger.json"


def _read_ledger(state_root: Path) -> list[dict[str, Any]]:
    lp = _ledger_path(state_root)
    if not lp.exists():
        return []
    return json.loads(lp.read_text(encoding="utf-8"))


def _write_ledger(state_root: Path, entries: list[dict[str, Any]]) -> None:
    lp = _ledger_path(state_root)
    tmp = lp.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, lp)


def _load_protected_markers(rules_root: Path) -> list[str]:
    p = rules_root / "managers" / "known_markers.json"
    if not p.exists():
        return [".JASM_", "nhd.json", "_emm_notes.json", "EFMI-MCP", "manager_group.ini"]
    data = json.loads(p.read_text(encoding="utf-8"))
    return list(data.get("ignored_markers", []))


def _resolve_within_root(mod_root: Path, rel_path: str) -> Path | None:
    """Resolve `rel_path` strictly inside `mod_root`, returning None on traversal or absolute escape."""
    if not rel_path:
        return None
    p = Path(rel_path)
    if p.is_absolute():
        return None
    root_resolved = mod_root.resolve()
    candidate = (root_resolved / p).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    return candidate


def _mod_scope(mod_root: Path | str) -> str:
    """Normalized mod directory used to scope idempotency keys (case-insensitive on Windows)."""
    return os.path.normcase(str(Path(mod_root).resolve()))


def _is_protected_marker(rel_path: str, markers: list[str]) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    return any(m.lower() in norm for m in markers)


def register(ctx: ModfixContext) -> None:
    def tx_apply_patch(
        plan_id: str,
        human_confirmed: bool = False,
        allow_non_idempotent: bool = False,
        allow_manager_metadata: bool = False,
    ) -> dict[str, Any]:
        if plan_id not in ctx.plan_cache:
            raise KeyError(f"Unknown plan_id: {plan_id}")
        plan = ctx.plan_cache[plan_id]
        tx_id = f"tx_{uuid.uuid4().hex[:10]}"
        mod_root = Path(plan["mod_root"]).resolve()
        idem_key = plan["idempotency_key"]

        def _reject(status: str, snapshot_dir: str = "", skipped: list[dict[str, str]] | None = None) -> dict[str, Any]:
            return TxReceipt(
                tx_id=tx_id,
                plan_id=plan_id,
                session_id=ctx.evidence.session_id,
                idempotency_key=idem_key,
                status=status,
                snapshot_dir=snapshot_dir,
                skipped_mods=skipped or [],
            ).model_dump(mode="json")

        if plan["status"] == "no_op":
            return _reject("no_op")

        if plan["status"] == "blocked":
            return _reject("rejected_plan_blocked")

        if plan.get("requires_human_confirm") and not human_confirmed:
            return _reject("rejected_human_confirm_required")

        # 0. Security & boundary validation BEFORE touching disk or creating snapshots
        markers = _load_protected_markers(ctx.rules_root)
        paths_to_check: list[str] = list(plan.get("precondition_hashes", {}).keys())
        for op in plan.get("operations", []):
            paths_to_check.append(op["rel_path"])
            if op.get("rename_to"):
                paths_to_check.append(op["rename_to"])

        for rel in paths_to_check:
            if _resolve_within_root(mod_root, rel) is None:
                return _reject(
                    "rejected_path_traversal",
                    skipped=[{"path": rel, "reason": "path_escapes_mod_root"}],
                )
            if not allow_manager_metadata and _is_protected_marker(rel, markers):
                return _reject(
                    "rejected_protected_manager_metadata",
                    skipped=[{"path": rel, "reason": "host_manager_metadata_protected"}],
                )

        # Verify staged binary blobs before touching disk
        staged_payloads: dict[int, bytes] = {}
        for idx, op in enumerate(plan.get("operations", [])):
            blob_path_str = op.get("staged_blob_path")
            if blob_path_str is not None:
                bp = Path(blob_path_str)
                if not bp.exists():
                    return _reject(
                        "rejected_blob_integrity_mismatch",
                        skipped=[{"path": op["rel_path"], "reason": "missing_staged_blob"}],
                    )
                blob_bytes = bp.read_bytes()
                actual_blob_sha = hashlib.sha256(blob_bytes).hexdigest()
                if actual_blob_sha != op.get("staged_blob_sha256"):
                    return _reject(
                        "rejected_blob_integrity_mismatch",
                        skipped=[{"path": op["rel_path"], "reason": "staged_blob_sha256_mismatch"}],
                    )
                staged_payloads[idx] = blob_bytes

        # Idempotency is scoped per mod directory: the same fix on `ModA/mod.ini` and
        # `ModB/mod.ini` shares an idempotency_key but must not block each other.
        ledger = _read_ledger(ctx.state_root)
        scope = _mod_scope(mod_root)
        already_applied = any(
            e.get("idempotency_key") == idem_key
            and e.get("status") == "committed"
            and not e.get("rolled_back")
            # Legacy entries without mod_root are treated conservatively as matching.
            and (e.get("mod_root") is None or _mod_scope(e["mod_root"]) == scope)
            for e in ledger
        )
        if already_applied and not allow_non_idempotent:
            return _reject("rejected_already_applied")

        # Never overwrite an existing file when disabling via rename (e.g. a previously
        # disabled `DISABLED_mod.ini`); losing it would be unrecoverable.
        rename_targets: set[str] = set()
        for op in plan.get("operations", []):
            rename_rel = op.get("rename_to")
            if rename_rel is None:
                continue
            dest = _resolve_within_root(mod_root, rename_rel)
            assert dest is not None
            key = os.path.normcase(str(dest))
            if dest.exists() or key in rename_targets:
                return _reject(
                    "rejected_rename_target_exists",
                    skipped=[{"path": rename_rel, "reason": "rename_target_already_exists"}],
                )
            rename_targets.add(key)

        # 1. Verify preconditions & snapshot backups before mutating any file
        snapshot_dir = ctx.state_root / "snapshots" / tx_id
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        originals: dict[str, bytes] = {}

        for rel, expected_sha in plan.get("precondition_hashes", {}).items():
            full = _resolve_within_root(mod_root, rel)
            assert full is not None
            if not full.exists():
                return _reject(
                    "rejected_missing_file",
                    snapshot_dir=str(snapshot_dir),
                    skipped=[{"path": rel, "reason": "missing_precondition_file"}],
                )
            raw = full.read_bytes()
            actual_sha = hashlib.sha256(raw).hexdigest()
            if actual_sha != expected_sha:
                return _reject("rejected_precondition", snapshot_dir=str(snapshot_dir))
            snap_file = snapshot_dir / rel
            snap_file.parent.mkdir(parents=True, exist_ok=True)
            snap_file.write_bytes(raw)
            originals[rel] = raw

        # 2. Apply operations atomically via sibling staging + rollback on any mid-tx error
        applied: list[AppliedFile] = []
        try:
            for idx, op in enumerate(plan.get("operations", [])):
                rel = op["rel_path"]
                full = _resolve_within_root(mod_root, rel)
                assert full is not None
                before_sha = hashlib.sha256(originals.get(rel, b"")).hexdigest()

                if op.get("rename_to") is not None:
                    rename_rel = op["rename_to"]
                    dest = _resolve_within_root(mod_root, rename_rel)
                    assert dest is not None
                    if dest.exists():
                        raise FileExistsError(f"rename target appeared during tx: {rename_rel}")
                    # Hash the bytes actually being moved (earlier ops may have rewritten them).
                    moved_sha = hashlib.sha256(full.read_bytes()).hexdigest()
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(full, dest)
                    applied.append(
                        AppliedFile(
                            rel_path=rel,
                            before_sha256=moved_sha,
                            after_sha256=moved_sha,
                            renamed_to=rename_rel,
                        )
                    )
                elif idx in staged_payloads:
                    new_bytes = staged_payloads[idx]
                    full.parent.mkdir(parents=True, exist_ok=True)
                    staged = full.with_name(f"{full.name}.modfix_stage_tmp")
                    staged.write_bytes(new_bytes)
                    os.replace(staged, full)
                    applied.append(
                        AppliedFile(
                            rel_path=rel,
                            before_sha256=before_sha,
                            after_sha256=hashlib.sha256(new_bytes).hexdigest(),
                        )
                    )
                elif op.get("new_content_utf8") is not None:
                    new_bytes = op["new_content_utf8"].encode("utf-8")
                    full.parent.mkdir(parents=True, exist_ok=True)
                    staged = full.with_name(f"{full.name}.modfix_stage_tmp")
                    staged.write_bytes(new_bytes)
                    os.replace(staged, full)
                    applied.append(
                        AppliedFile(
                            rel_path=rel,
                            before_sha256=before_sha,
                            after_sha256=hashlib.sha256(new_bytes).hexdigest(),
                        )
                    )
        except Exception:
            # Best-effort atomic revert of already applied files in reverse order
            for af in reversed(applied):
                orig_dest = _resolve_within_root(mod_root, af.rel_path)
                if orig_dest is None:
                    continue
                if af.renamed_to:
                    moved = _resolve_within_root(mod_root, af.renamed_to)
                    if moved and moved.exists():
                        os.replace(moved, orig_dest)
                else:
                    snap_file = snapshot_dir / af.rel_path
                    if snap_file.exists():
                        staged = orig_dest.with_name(f"{orig_dest.name}.modfix_abort_tmp")
                        staged.write_bytes(snap_file.read_bytes())
                        os.replace(staged, orig_dest)
            raise

        receipt = TxReceipt(
            tx_id=tx_id,
            plan_id=plan_id,
            session_id=ctx.evidence.session_id,
            idempotency_key=idem_key,
            status="committed",
            snapshot_dir=str(snapshot_dir),
            applied_files=applied,
        ).model_dump(mode="json")

        ledger.append(
            {
                **receipt,
                "mod_root": str(mod_root),
                "timestamp": datetime.now(UTC).isoformat(),
                "rolled_back": False,
            }
        )
        _write_ledger(ctx.state_root, ledger)
        return receipt

    def tx_rollback(tx_id: str) -> dict[str, Any]:
        ledger = _read_ledger(ctx.state_root)
        target = next((e for e in ledger if e["tx_id"] == tx_id), None)
        if target is None:
            raise KeyError(f"Unknown tx_id: {tx_id}")

        snap_dir = Path(target["snapshot_dir"])
        mod_root = Path(target["mod_root"]).resolve()
        restored: list[str] = []
        verified = True

        for f in reversed(target.get("applied_files", [])):
            rel = f["rel_path"]
            dest = _resolve_within_root(mod_root, rel)
            if dest is None:
                verified = False
                continue

            renamed_to = f.get("renamed_to")
            if renamed_to:
                moved = _resolve_within_root(mod_root, renamed_to)
                if moved is not None and moved.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(moved, dest)
                else:
                    snap_file = snap_dir / rel
                    raw = snap_file.read_bytes()
                    staged = dest.with_name(f"{dest.name}.modfix_rollback_tmp")
                    staged.write_bytes(raw)
                    os.replace(staged, dest)
            else:
                snap_file = snap_dir / rel
                raw = snap_file.read_bytes()
                staged = dest.with_name(f"{dest.name}.modfix_rollback_tmp")
                staged.write_bytes(raw)
                os.replace(staged, dest)

            if hashlib.sha256(dest.read_bytes()).hexdigest() != f["before_sha256"]:
                verified = False
            restored.append(rel)

        target["rolled_back"] = True
        _write_ledger(ctx.state_root, ledger)
        return {
            "tx_id": tx_id,
            "restored_files": restored,
            "verified_sha256_match": verified,
        }

    def tx_list_history(limit: int = 20) -> dict[str, Any]:
        ledger = _read_ledger(ctx.state_root)
        return {"count": len(ledger), "transactions": ledger[-limit:]}

    ctx.registry.register(
        ToolSpec(
            name="tx_apply_patch",
            family=ToolFamily.TX,
            description="ONLY disk write gate: validates path bounds, manager metadata protection, precondition SHA-256, staged blob integrity, idempotency ledger, snapshots backup, and applies atomically.",
            input_schema={
                "type": "object",
                "required": ["plan_id"],
                "properties": {
                    "plan_id": {"type": "string"},
                    "human_confirmed": {"type": "boolean", "default": False},
                    "allow_non_idempotent": {"type": "boolean", "default": False},
                    "allow_manager_metadata": {"type": "boolean", "default": False},
                },
            },
            destructive=True,
            handler=tx_apply_patch,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="tx_rollback",
            family=ToolFamily.TX,
            description="Atomically restore files (including DISABLED_* renames & binary blobs) from content-addressed snapshot and verify SHA-256 integrity.",
            input_schema={
                "type": "object",
                "required": ["tx_id"],
                "properties": {"tx_id": {"type": "string"}},
            },
            destructive=True,
            handler=tx_rollback,
        )
    )
    ctx.registry.register(
        ToolSpec(
            name="tx_list_history",
            family=ToolFamily.TX,
            description="List committed/rolled-back transactions and recorded idempotency keys.",
            input_schema={
                "type": "object",
                "properties": {"limit": {"type": "integer", "default": 20}},
            },
            destructive=False,
            handler=tx_list_history,
        )
    )

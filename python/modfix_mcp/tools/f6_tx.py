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
from ..text_codec import encode_text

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


def _sha_of(path: Path | None) -> str | None:
    if path is None or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _unique_backup_path(backup_root: Path, rel: str) -> Path:
    dest = backup_root / rel
    n = 1
    while dest.exists():
        dest = backup_root / f"{rel}.{n}"
        n += 1
    return dest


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

        # Encode text payloads with the source file's own encoding (GBK, UTF-16, ...)
        # before touching disk, so an unrepresentable edit is rejected instead of half-applied.
        text_payloads: dict[int, bytes] = {}
        for idx, op in enumerate(plan.get("operations", [])):
            if idx in staged_payloads or op.get("new_content_utf8") is None:
                continue
            enc = op.get("text_encoding") or "utf-8"
            try:
                text_payloads[idx] = encode_text(op["new_content_utf8"], enc)
            except (UnicodeEncodeError, LookupError):
                return _reject(
                    "rejected_text_encoding",
                    skipped=[{"path": op["rel_path"], "reason": f"content_not_encodable_as_{enc}"}],
                )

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
                elif idx in text_payloads:
                    new_bytes = text_payloads[idx]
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

    def tx_rollback(tx_id: str, force: bool = False) -> dict[str, Any]:
        ledger = _read_ledger(ctx.state_root)
        target = next((e for e in ledger if e["tx_id"] == tx_id), None)
        if target is None:
            raise KeyError(f"Unknown tx_id: {tx_id}")

        if target.get("rolled_back"):
            return {
                "tx_id": tx_id,
                "status": "already_rolled_back",
                "restored_files": [],
                "verified_sha256_match": False,
                "conflicts": [],
                "overwritten_backups": [],
            }

        snap_dir = Path(target["snapshot_dir"])
        mod_root = Path(target["mod_root"]).resolve()
        applied_files = list(reversed(target.get("applied_files", [])))

        # 1. Dry-run the whole rollback against the current disk state BEFORE touching
        #    anything. A file whose content no longer matches what this tx wrote was edited
        #    afterwards (by hand or by another tool); overwriting it would silently lose work.
        virtual: dict[str, str | None] = {}

        def _cur(rel: str) -> str | None:
            if rel not in virtual:
                virtual[rel] = _sha_of(_resolve_within_root(mod_root, rel))
            return virtual[rel]

        def _restored_later(i: int, rel: str) -> bool:
            """True if an earlier op of this tx (later in reverse order) restores `rel` from the snapshot."""
            return any(
                g["rel_path"] == rel and not g.get("renamed_to") and _sha_of(snap_dir / rel) == g["before_sha256"]
                for g in applied_files[i + 1 :]
            )

        conflicts: list[dict[str, str]] = []
        blocking: list[dict[str, str]] = []
        for i, f in enumerate(applied_files):
            rel = f["rel_path"]
            if _resolve_within_root(mod_root, rel) is None:
                blocking.append({"path": rel, "reason": "path_escapes_mod_root"})
                continue
            snap_file = snap_dir / rel
            snap_ok = _sha_of(snap_file) == f["before_sha256"]
            renamed_to = f.get("renamed_to")
            if renamed_to:
                if _resolve_within_root(mod_root, renamed_to) is None:
                    blocking.append({"path": renamed_to, "reason": "path_escapes_mod_root"})
                    continue
                moved_sha = _cur(renamed_to)
                dest_sha = _cur(rel)
                if moved_sha is None:
                    if dest_sha == f["before_sha256"]:
                        pass  # already renamed back by hand
                    elif not snap_ok:
                        blocking.append({"path": renamed_to, "reason": "renamed_file_missing_no_snapshot"})
                    elif dest_sha is not None:
                        conflicts.append({"path": rel, "reason": "original_path_reoccupied"})
                else:
                    if moved_sha != f["after_sha256"]:
                        if not snap_ok and not _restored_later(i, rel):
                            # The pre-rename bytes are not in the snapshot, so a forced rollback
                            # could only move the edited file back, which is not a rollback.
                            blocking.append({"path": renamed_to, "reason": "renamed_file_modified_no_snapshot"})
                            continue
                        conflicts.append({"path": renamed_to, "reason": "modified_since_apply"})
                    if dest_sha is not None:
                        conflicts.append({"path": rel, "reason": "original_path_reoccupied"})
                virtual[rel] = f["before_sha256"]
                virtual[renamed_to] = None
            else:
                dest_sha = _cur(rel)
                if dest_sha != f["before_sha256"]:
                    if not snap_ok:
                        blocking.append({"path": rel, "reason": "snapshot_missing_or_corrupt"})
                    elif dest_sha is None:
                        conflicts.append({"path": rel, "reason": "deleted_since_apply"})
                    elif dest_sha != f["after_sha256"]:
                        conflicts.append({"path": rel, "reason": "modified_since_apply"})
                virtual[rel] = f["before_sha256"]

        if blocking or (conflicts and not force):
            return {
                "tx_id": tx_id,
                "status": "rejected_cannot_restore" if blocking else "rejected_modified_since_apply",
                "restored_files": [],
                "verified_sha256_match": False,
                "conflicts": blocking + conflicts,
                "overwritten_backups": [],
                "hint": (
                    "Nothing was changed. Files were edited after this transaction; "
                    "re-run with force=true to roll back anyway (current contents are backed up first)."
                    if not blocking
                    else "Nothing was changed. Some files cannot be restored from the snapshot."
                ),
            }

        # 2. Execute. With force=true, any content that would be replaced is copied to
        #    `<state_root>/rollback_backups/<tx_id>/` first, so nothing is lost.
        backup_root = ctx.state_root / "rollback_backups" / tx_id
        backups: list[dict[str, str]] = []

        def _backup(path: Path, rel: str) -> None:
            dest = _unique_backup_path(backup_root, rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(path.read_bytes())
            backups.append({"path": rel, "backup": str(dest)})

        def _restore_snapshot(dest: Path, rel: str) -> None:
            raw = (snap_dir / rel).read_bytes()
            dest.parent.mkdir(parents=True, exist_ok=True)
            staged = dest.with_name(f"{dest.name}.modfix_rollback_tmp")
            staged.write_bytes(raw)
            os.replace(staged, dest)

        restored: list[str] = []
        verified = not conflicts
        for f in applied_files:
            rel = f["rel_path"]
            dest = _resolve_within_root(mod_root, rel)
            assert dest is not None
            renamed_to = f.get("renamed_to")
            if renamed_to:
                moved = _resolve_within_root(mod_root, renamed_to)
                assert moved is not None
                if moved.exists():
                    if dest.exists():
                        _backup(dest, rel)
                    if _sha_of(moved) == f["after_sha256"]:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(moved, dest)
                    else:
                        # The DISABLED_* file was edited after apply (force=true): keep the edit
                        # in the backups and restore the original bytes, never the edited file.
                        _backup(moved, renamed_to)
                        if _sha_of(snap_dir / rel) == f["before_sha256"]:
                            _restore_snapshot(dest, rel)
                        elif dest.exists():
                            dest.unlink()  # an earlier op of this tx restores it (checked in dry-run)
                        moved.unlink()
                elif _sha_of(dest) != f["before_sha256"]:
                    if dest.exists():
                        _backup(dest, rel)
                    _restore_snapshot(dest, rel)
            else:
                cur_sha = _sha_of(dest)
                if cur_sha != f["before_sha256"]:
                    if cur_sha is not None and cur_sha != f["after_sha256"]:
                        _backup(dest, rel)
                    _restore_snapshot(dest, rel)

            if _sha_of(dest) != f["before_sha256"]:
                verified = False
            restored.append(rel)

        target["rolled_back"] = True
        _write_ledger(ctx.state_root, ledger)
        return {
            "tx_id": tx_id,
            "status": "rolled_back_with_overrides" if conflicts else "rolled_back",
            "restored_files": restored,
            "verified_sha256_match": verified,
            "conflicts": conflicts,
            "overwritten_backups": backups,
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
            description="Atomically restore files (including DISABLED_* renames & binary blobs) from content-addressed snapshot and verify SHA-256 integrity. Refuses (changing nothing) if files were edited after the tx unless force=true, which backs up the edited contents first.",
            input_schema={
                "type": "object",
                "required": ["tx_id"],
                "properties": {
                    "tx_id": {"type": "string"},
                    "force": {
                        "type": "boolean",
                        "default": False,
                        "description": "Roll back even if files were edited after the tx; edited contents are backed up first.",
                    },
                },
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

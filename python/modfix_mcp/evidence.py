"""Evidence-First persistence & budgeted response projection (mitigates REA Issue #1065)."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

from .contracts import DEFAULT_BUDGET_BYTES, EvidenceRef


class EvidenceStore:
    def __init__(self, state_root: Path, session_id: str | None = None) -> None:
        self.state_root = Path(state_root)
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self.evidence_dir = self.state_root / "sessions" / self.session_id / "evidence"
        self._seq = 0

    def persist(self, tool_name: str, payload: dict[str, Any]) -> EvidenceRef:
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self._seq += 1
        ev_id = f"ev_{self.session_id}_{self._seq:04d}_{tool_name}"
        raw = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        target = self.evidence_dir / f"{ev_id}.json"
        target.write_bytes(raw)
        return EvidenceRef(
            evidence_id=ev_id,
            sha256=digest,
            byte_size=len(raw),
            stored_path=str(target),
        )

    def project_or_budget(
        self,
        tool_name: str,
        payload: dict[str, Any],
        summary: dict[str, Any] | None = None,
        budget_bytes: int = DEFAULT_BUDGET_BYTES,
    ) -> tuple[EvidenceRef, dict[str, Any], bool]:
        ref = self.persist(tool_name, payload)
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if len(encoded) <= budget_bytes:
            return ref, payload, False

        preserved_scalars: dict[str, Any] = {}
        for k, v in payload.items():
            if k in ("resource_constraint", "budget_bytes", "actual_bytes", "summary", "hint"):
                continue
            if isinstance(v, (bool, int, float)) or v is None or (isinstance(v, str) and len(v) <= 240):
                preserved_scalars[k] = v

        compact_summary = summary or {
            "top_keys": list(payload.keys()),
            "total_bytes": len(encoded),
        }
        budgeted: dict[str, Any] = {
            **preserved_scalars,
            "resource_constraint": "response_budget_exceeded",
            "budget_bytes": budget_bytes,
            "actual_bytes": len(encoded),
            "summary": compact_summary,
            "hint": f"Call evidence_query(evidence_id='{ref.evidence_id}', list_key=..., offset=0, limit=50)",
        }
        return ref, budgeted, True

    def query(
        self,
        evidence_id: str,
        list_key: str | None = None,
        fields: list[str] | None = None,
        offset: int = 0,
        limit: int = 50,
        max_bytes: int = DEFAULT_BUDGET_BYTES,
    ) -> dict[str, Any]:
        path = self.evidence_dir / f"{evidence_id}.json"
        if not path.exists():
            raise FileNotFoundError(f"Evidence not found: {evidence_id}")

        raw_bytes = path.read_bytes()
        payload = json.loads(raw_bytes.decode("utf-8"))
        sha = hashlib.sha256(raw_bytes).hexdigest()

        if list_key is not None:
            items = payload.get(list_key, [])
            if not isinstance(items, list):
                raise ValueError(f"Key '{list_key}' is not a list in {evidence_id}")
            total = len(items)
            sliced = items[offset : offset + limit]
            if fields:
                sliced = [
                    {k: item[k] for k in fields if k in item}
                    if isinstance(item, dict)
                    else item
                    for item in sliced
                ]
            result: dict[str, Any] = {
                "evidence_id": evidence_id,
                "sha256": sha,
                "list_key": list_key,
                "total_rows": total,
                "offset": offset,
                "limit": limit,
                "items": sliced,
                "next_cursor": offset + len(sliced) if offset + len(sliced) < total else None,
            }
        else:
            if fields:
                projected = {k: payload[k] for k in fields if k in payload}
            else:
                projected = payload
            result = {
                "evidence_id": evidence_id,
                "sha256": sha,
                "projected": projected,
            }

        encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
        if len(encoded) > max_bytes:
            return {
                "evidence_id": evidence_id,
                "sha256": sha,
                "resource_constraint": "query_exceeds_max_bytes",
                "actual_bytes": len(encoded),
                "max_bytes": max_bytes,
                "hint": "Reduce limit or narrow fields[]",
            }
        return result

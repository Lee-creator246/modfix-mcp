"""Formal Pydantic v2 contracts for modfix-mcp (see docs/mcp-contracts.md)."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

DEFAULT_BUDGET_BYTES = 16_384


class GameId(str, Enum):
    GIMI = "gimi"
    SRMI = "srmi"
    ZZMI = "zzmi"
    WWMI = "wwmi"
    EFMI = "efmi"
    GENERIC = "generic"


class ToolFamily(str, Enum):
    ENV = "env"
    SCAN = "scan"
    INI = "ini"
    STATIC_ASSETS = "static_assets"
    DUMP = "dump"
    PATCH_PLAN = "patch_plan"
    TX = "tx"
    VERIFY_EXT = "verify_ext"


class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class Coverage(BaseModel):
    status: str = "complete"
    unknowns: list[str] = Field(default_factory=list)


class EvidenceRef(BaseModel):
    evidence_id: str
    sha256: str
    byte_size: int
    stored_path: str


class Diagnostic(BaseModel):
    severity: Severity
    rule_id: str
    file: str
    line: int | None = None
    message: str


class PatchOperation(BaseModel):
    op: str
    rel_path: str
    description: str
    idempotent: bool = True
    new_content_utf8: str | None = None
    # Encoding the write gate uses to turn `new_content_utf8` (decoded text) back into bytes.
    # Matches the source file's detected encoding (utf-8, utf-16-le/be, gbk, gb18030) so
    # untouched bytes stay identical.
    text_encoding: str = "utf-8"
    rename_to: str | None = None
    staged_blob_path: str | None = None
    staged_blob_sha256: str | None = None
    binary_summary: dict[str, Any] | None = None


class PatchPlan(BaseModel):
    plan_id: str
    mod_root: str
    game_id: GameId
    status: str  # ready | no_op | blocked
    idempotency_key: str
    precondition_hashes: dict[str, str] = Field(default_factory=dict)
    operations: list[PatchOperation] = Field(default_factory=list)
    unified_diff: str = ""
    blast_radius: str = "single_mod_ini"
    requires_human_confirm: bool = False
    unknowns: list[str] = Field(default_factory=list)


class AppliedFile(BaseModel):
    rel_path: str
    before_sha256: str
    after_sha256: str
    renamed_to: str | None = None


class TxReceipt(BaseModel):
    tx_id: str
    plan_id: str
    session_id: str
    idempotency_key: str
    status: str
    snapshot_dir: str
    applied_files: list[AppliedFile] = Field(default_factory=list)
    skipped_mods: list[dict[str, str]] = Field(default_factory=list)


class VerificationResult(BaseModel):
    tx_id: str
    static_verified: bool
    render_verified: bool = False  # NEVER true from static checks alone
    cst_roundtrip_clean: bool
    idempotency_recheck_noop: bool
    checks: list[dict[str, Any]] = Field(default_factory=list)


class ToolEnvelope(BaseModel):
    ok: bool = True
    tool: str
    family: ToolFamily
    destructive: bool = False
    coverage: Coverage = Field(default_factory=Coverage)
    evidence: EvidenceRef | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    truncated: bool = False
    budget_bytes: int = DEFAULT_BUDGET_BYTES
    error: str | None = None

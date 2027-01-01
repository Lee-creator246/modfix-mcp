"""Incremental verified-mods ledger for ``mod_batch_audit`` (read-only on user mods).

The ledger lets a batch audit skip deep re-checks of mods whose active INI files did not
change since they were last verified, and keeps a compact OK/WARN/CRIT summary of the
previous run so each batch can report before/after deltas.

Layout and policy (mirrors the hand-kept ``verified_mods_ledger.json`` workflow):

* File: ``<state_root>/verified_mods_ledger.json`` -- our own state, never inside ``Mods/``.
  If ``state_root`` resolves inside ``mods_root`` the ledger is read but not written.
* Key: ``<game>/<group_id>/<mod_folder>`` where ``group_id`` is ``group_N`` for NRMM
  ``Mods/_MANAGED_/group_N/<mod>`` layouts and ``ROOT`` for every other mod.
* Entry: ``ini_sig`` / ``ini_count`` / ``level`` / ``verified`` / ``doctor_ver`` /
  ``context_sig`` / ``verified_at`` / last verdict, status and issue codes.
* Classification: no entry -> ``new`` (full deep check); ``ini_sig`` differs -> ``changed``
  (re-review); tool version / rules / catalog / game / gpu differ -> ``context_changed``
  (re-review); same signature but last audit was not verified -> ``unverified``
  (re-review); same signature and verified -> ``unchanged`` (skipped). ``force`` re-audits all.
* A mod is marked verified (level ``L2_deep_checked``) only when its last audit had no
  error-level findings: no INI diagnostic of severity error/critical, no hash cycle error,
  not DRM-blocked and not host-frozen (a frozen run may hide issues). Everything else is
  recorded (``L1_audited`` / ``L0_blocked``) and re-audited on the next incremental run.
* Entries are never removed; mods missing from the tree are only counted.

Known limit: like the original workflow, the signature covers active ``.ini`` files only.
An asset-only change (``.buf`` / ``.dds`` replaced, INI untouched) is not detected; use
``force`` after replacing assets.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import __version__ as _PKG_VERSION
from .hash_risk import mod_collision_risk

if TYPE_CHECKING:
    from .server import ModfixContext

LEDGER_FILENAME = "verified_mods_ledger.json"
LEDGER_SCHEMA = 1
ROOT_GROUP = "ROOT"

LEVEL_VERIFIED = "L2_deep_checked"
LEVEL_AUDITED = "L1_audited"
LEVEL_BLOCKED = "L0_blocked"

STATUSES = ("OK", "WARN", "CRIT")

# Self-imposed response size; stays under contracts.DEFAULT_BUDGET_BYTES (16 KB) so the
# envelope projection never has to drop the summary dicts.
RESPONSE_SOFT_BUDGET = 14_000
_COMPACT_MOD_LIMIT = 40
_ISSUE_TABLE_LIMIT = 40

# diagnostics_summary counter -> issue code used in the per-issue before/after table.
_SUMMARY_ISSUE_CODES: tuple[tuple[str, str], ...] = (
    ("ini_error_count", "INI_ERROR"),
    ("ini_warning_count", "INI_WARNING"),
    ("hashes_outdated", "HASH_OUTDATED"),
    ("hashes_cycle_error", "HASH_CYCLE_ERROR"),
    ("hashes_unknown", "HASH_UNKNOWN"),
    ("texture_issue_count", "TEXTURE_ISSUE"),
    ("buffer_issue_count", "BUFFER_ISSUE"),
    ("shader_bom_issue_count", "SHADER_BOM"),
    ("keybind_issue_count", "KEYBIND_ISSUE"),
    ("shader_filter_index_conflict_count", "SHADER_FILTER_INDEX_CONFLICT"),
)


# --------------------------------------------------------------------------- basics


def tool_version() -> str:
    """Installed package version (falls back to ``modfix_mcp.__version__``)."""
    try:
        from importlib.metadata import PackageNotFoundError, version

        try:
            return version("modfix-mcp")
        except PackageNotFoundError:
            return _PKG_VERSION
    except Exception:  # noqa: BLE001
        return _PKG_VERSION


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _md5() -> Any:
    # MD5 is used purely as a cheap change signature over (path, size, mtime) tuples,
    # never for security or content integrity (tx_* uses SHA-256 for that).
    try:
        return hashlib.md5(usedforsecurity=False)
    except TypeError:  # pragma: no cover - very old OpenSSL builds
        return hashlib.md5()


def _is_disabled_part(name: str) -> bool:
    return name.upper().startswith("DISABLED") or name.startswith(".")


def active_ini_files(mod_dir: Path) -> list[Path]:
    """Active ``.ini`` files of a mod (skips ``DISABLED*`` / dot files and folders)."""
    out: list[Path] = []
    for p in mod_dir.rglob("*"):
        if not p.is_file() or p.suffix.lower() != ".ini":
            continue
        rel_parts = p.relative_to(mod_dir).parts
        if any(_is_disabled_part(part) for part in rel_parts):
            continue
        out.append(p)
    return sorted(out, key=lambda q: q.relative_to(mod_dir).as_posix().lower())


def compute_ini_sig(mod_dir: Path) -> tuple[str, int]:
    """MD5 over each active INI's relative path + size + mtime_ns. Returns (sig, ini_count)."""
    h = _md5()
    inis = active_ini_files(mod_dir)
    for p in inis:
        st = p.stat()
        rel = p.relative_to(mod_dir).as_posix()
        h.update(f"{rel}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
    return h.hexdigest(), len(inis)


def _file_sig(h: Any, p: Path, label: str) -> None:
    try:
        st = p.stat()
        h.update(f"{label}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
    except OSError:
        h.update(f"{label}\0missing\n".encode())


def compute_context_sig(
    *,
    game_id: str,
    gpu_vendor: str,
    catalog_path: str | None,
    rules_root: Path | None,
) -> str:
    """Signature of everything besides the mod itself that changes a verdict."""
    h = _md5()
    h.update(f"tool={tool_version()}\0game={game_id}\0gpu={gpu_vendor}\n".encode())
    if catalog_path:
        _file_sig(h, Path(catalog_path), "catalog")
    if rules_root is not None and rules_root.exists():
        for p in sorted(rules_root.rglob("*.json"), key=lambda q: q.as_posix()):
            _file_sig(h, p, "rules/" + p.relative_to(rules_root).as_posix())
    return h.hexdigest()


def ledger_key(game_id: str, mods_root: Path, mod_dir: Path) -> str:
    """``<game>/<group_id>/<mod_folder>``; ``group_id`` is ``ROOT`` outside ``_MANAGED_``."""
    rel = mod_dir.relative_to(mods_root).parts
    if len(rel) >= 3 and rel[0].upper() == "_MANAGED_":
        group = rel[1]
    else:
        group = ROOT_GROUP
    return f"{game_id}/{group}/{mod_dir.name}"


def ledger_path(state_root: Path) -> Path:
    return Path(state_root) / LEDGER_FILENAME


def _empty_ledger() -> dict[str, Any]:
    return {"schema": LEDGER_SCHEMA, "entries": {}, "runs": {}}


def load_ledger(path: Path) -> tuple[dict[str, Any], str | None]:
    """Load the ledger. A corrupt file is renamed aside (never deleted); returns (data, note)."""
    if not path.exists():
        return _empty_ledger(), None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            raise TypeError("unexpected ledger shape")
        data.setdefault("runs", {})
        data.setdefault("schema", LEDGER_SCHEMA)
        return data, None
    except (OSError, ValueError, TypeError) as exc:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
        aside = path.with_name(f"{path.stem}.corrupt-{stamp}{path.suffix}")
        try:
            os.replace(path, aside)
            note = f"corrupt ledger moved aside to {aside.name}: {type(exc).__name__}"
        except OSError:
            note = f"corrupt ledger ignored (could not move aside): {type(exc).__name__}"
        return _empty_ledger(), note


def save_ledger_atomic(path: Path, data: dict[str, Any]) -> None:
    """Write via temp file in the same directory + ``os.replace`` (atomic on one volume)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)  # our own temp file, not user data
        except OSError:
            pass
        raise


def classify_mod(
    entry: dict[str, Any] | None,
    *,
    ini_sig: str,
    context_sig: str,
    mods_root: str,
) -> str:
    """Return new / changed / context_changed / unverified / unchanged."""
    if not entry or entry.get("mods_root") != mods_root:
        return "new"
    if entry.get("ini_sig") != ini_sig:
        return "changed"
    if entry.get("context_sig") != context_sig or entry.get("doctor_ver") != tool_version():
        return "context_changed"
    if not entry.get("verified"):
        return "unverified"
    return "unchanged"


# --------------------------------------------------------------------------- verdicts


def has_error_findings(base_verdict: str, diag_summary: dict[str, Any]) -> bool:
    return (
        base_verdict == "blocked_drm"
        or int(diag_summary.get("ini_error_count", 0) or 0) > 0
        or int(diag_summary.get("hashes_cycle_error", 0) or 0) > 0
    )


def status_for(final_verdict: str, has_errors: bool) -> str:
    """OK = healthy; CRIT = DRM-blocked or error-level findings; WARN = everything else."""
    if has_errors or final_verdict == "blocked_drm":
        return "CRIT"
    if final_verdict == "healthy":
        return "OK"
    return "WARN"


def issue_codes_from_report(rep: dict[str, Any]) -> list[str]:
    """Issue codes of one ``diagnose_and_plan_mod`` report (collision code added separately)."""
    codes: set[str] = set()
    if rep.get("verdict") == "blocked_drm":
        codes.add("DRM_BLOCKED")
    ds = rep.get("diagnostics_summary") or {}
    for field, code in _SUMMARY_ISSUE_CODES:
        if int(ds.get(field, 0) or 0) > 0:
            codes.add(code)
    # Optional orchestrator hook: per-rule_id counts of INI lint diagnostics.
    for rid in (ds.get("rule_id_counts") or {}):
        codes.add(str(rid))
    for kd in (rep.get("keybind_summary") or {}).get("diagnostics", []) or []:
        rid = kd.get("rule_id") if isinstance(kd, dict) else None
        if rid:
            codes.add(str(rid))
    return sorted(codes)


def apply_batch_overrides(base_verdict: str, *, freeze: bool, colliding: bool) -> str:
    """Same cross-mod overrides as ``orchestrator.diagnose_mods_batch``."""
    if freeze and base_verdict not in ("blocked_drm", "healthy"):
        return "host_frozen"
    if colliding and base_verdict == "healthy":
        return "needs_human_confirm"
    return base_verdict


def _level_for(base_verdict: str, verified: bool) -> str:
    if verified:
        return LEVEL_VERIFIED
    if base_verdict == "blocked_drm":
        return LEVEL_BLOCKED
    return LEVEL_AUDITED


# --------------------------------------------------------------------------- summary


def _pct(n: int, total: int) -> float:
    return round(100.0 * n / total, 1) if total else 0.0


def build_status_summary(
    mods: list[dict[str, Any]],
    previous_run: dict[str, Any] | None,
) -> dict[str, Any]:
    """OK/WARN/CRIT counts + percentages, and per-status / per-issue deltas vs previous run."""
    total = len(mods)
    counts = {s: 0 for s in STATUSES}
    issue_counts: dict[str, int] = {}
    for m in mods:
        counts[m["status"]] = counts.get(m["status"], 0) + 1
        for code in m.get("issue_codes", []):
            issue_counts[code] = issue_counts.get(code, 0) + 1

    prev_counts = (previous_run or {}).get("status_counts") or {}
    prev_total = int((previous_run or {}).get("mod_count", 0) or 0)
    prev_issues = (previous_run or {}).get("issue_code_counts") or {}

    status_rows: dict[str, Any] = {}
    for s in STATUSES:
        row: dict[str, Any] = {"count": counts[s], "pct": _pct(counts[s], total)}
        if previous_run is not None:
            before = int(prev_counts.get(s, 0) or 0)
            row.update(
                {"before": before, "before_pct": _pct(before, prev_total), "delta": counts[s] - before}
            )
        status_rows[s] = row

    issue_rows: list[dict[str, Any]] = []
    for code in sorted(set(issue_counts) | set(prev_issues)):
        after = issue_counts.get(code, 0)
        row = {"code": code, "after": after}
        if previous_run is not None:
            before = int(prev_issues.get(code, 0) or 0)
            row["before"] = before
            row["delta"] = after - before
            row["fix_rate_pct"] = _pct(max(before - after, 0), before) if before else None
        issue_rows.append(row)
    issue_rows.sort(key=lambda r: (-max(r["after"], r.get("before", 0)), r["code"]))

    lines = []
    for s in STATUSES:
        r = status_rows[s]
        if previous_run is not None:
            sign = "+" if r["delta"] >= 0 else ""
            lines.append(
                f"{s} {r['before']} ({r['before_pct']}%) -> {r['count']} ({r['pct']}%) [{sign}{r['delta']}]"
            )
        else:
            lines.append(f"{s} {r['count']} ({r['pct']}%)")

    return {
        "mod_count": total,
        "has_previous_run": previous_run is not None,
        "previous_run_at": (previous_run or {}).get("at"),
        "previous_mod_count": prev_total if previous_run is not None else None,
        "status": status_rows,
        "status_line": "; ".join(lines),
        "issue_table": issue_rows[:_ISSUE_TABLE_LIMIT],
        "issue_table_truncated": len(issue_rows) > _ISSUE_TABLE_LIMIT,
        "_issue_code_counts": issue_counts,
        "_status_counts": counts,
    }


# --------------------------------------------------------------------------- batch run


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


_VERDICT_RANK: dict[str, int] = {
    "blocked_drm": 0,
    "host_frozen": 1,
    "needs_human_confirm": 2,
    "needs_runtime_evidence": 3,
    "auto_fixable": 4,
    "healthy": 5,
}
_STATUS_RANK: dict[str, int] = {"CRIT": 0, "WARN": 1, "OK": 2}
_SEVERITY_RANK: dict[str, int] = {"ignore": 0, "info": 1, "low": 2, "medium": 3, "high": 4}
_COMPACT_COLLISION_LIMIT = 20
_COMPACT_TOP_ISSUE_CHARS = 160
_SLIM_MOD_FIELDS = (
    "mod_name",
    "ledger_key",
    "verdict",
    "status",
    "audit",
    "conflict_count",
    "collision_risk_classes",
    "top_issue",
)


def _json_size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def rank_collision_hashes(collisions: dict[str, Any]) -> list[str]:
    """Colliding hashes ordered by pass-8 severity, then mod count, then file count, then hash."""

    def key(h: str) -> tuple[int, int, int, str]:
        info = collisions.get(h) or {}
        sev = info.get("severity")
        # Unclassified records (pass 8 not run) rank like "medium": they count as actionable.
        rank = _SEVERITY_RANK.get(sev, 0) if sev else _SEVERITY_RANK["medium"]
        files = info.get("files") or []
        return (-rank, -int(info.get("mod_count") or 0), -len(files), h)

    return sorted(collisions, key=key)


def _mod_rank(m: dict[str, Any]) -> tuple[int, int, str]:
    status = m.get("status")
    s_rank = _STATUS_RANK.get(status, 3) if status else 0
    return (s_rank, _VERDICT_RANK.get(str(m.get("verdict")), 6), str(m.get("ledger_key") or m.get("mod_name") or ""))


def _slim_mod(m: dict[str, Any]) -> dict[str, Any]:
    out = {k: m[k] for k in _SLIM_MOD_FIELDS if k in m}
    ti = out.get("top_issue")
    if isinstance(ti, str) and len(ti) > _COMPACT_TOP_ISSUE_CHARS:
        out["top_issue"] = ti[: _COMPACT_TOP_ISSUE_CHARS - 1] + "\u2026"
    return out


def _shrink_tail(compact: dict[str, Any]) -> None:
    """Last resort when even zero mod rows overflow: trim the bounded summary blocks."""
    hrs = compact.get("hash_risk_summary")
    if isinstance(hrs, dict):
        hrs = dict(hrs)
        for k in ("top_hashes", "shared_component_hashes_outside_collisions"):
            if isinstance(hrs.get(k), list):
                hrs[k] = hrs[k][:3]
        compact["hash_risk_summary"] = hrs
    dup = compact.get("duplicate_copies")
    if isinstance(dup, dict):
        compact["duplicate_copies"] = {
            k: v for k, v in dup.items() if isinstance(v, (bool, int, float, str)) or v is None
        }
        compact["duplicate_copies"]["compacted"] = True
    compact["hash_collisions_top"] = dict(list(compact.get("hash_collisions_top", {}).items())[:5])


def compact_batch_report(
    ctx: ModfixContext,
    report: dict[str, Any],
    *,
    budget: int = RESPONSE_SOFT_BUDGET,
) -> dict[str, Any]:
    """Budget guard for both ``mod_batch_audit`` paths (AGENTS.md invariant 3).

    A report that fits ``budget`` is returned unchanged. Otherwise the full report (plus a
    pageable ``hash_collision_rows`` list) is saved to the evidence store and a compact view
    is returned: every scalar and summary block, ``verdict_counts``, ``hash_risk_summary``,
    ``duplicate_copies``, the top colliding hashes (hash -> file count, ranked by severity),
    the most urgent mods (slim rows) and ``full_report_evidence_id``. This avoids the
    envelope's blind projection, which would keep only scalars.
    """
    if _json_size(report) <= budget:
        return report
    collisions = report.get("hash_collisions") or {}
    ranked_hashes = rank_collision_hashes(collisions)
    persisted = dict(report)
    persisted["hash_collision_rows"] = [{"hash": h, **(collisions.get(h) or {})} for h in ranked_hashes]
    ref = ctx.evidence.persist("mod_batch_audit_full", persisted)

    mods = list(report.get("mods") or [])
    ranked = sorted(mods, key=_mod_rank)
    compact = {k: v for k, v in report.items() if k not in ("mods", "hash_collisions", "core_lib_audit")}
    if "core_lib_audit" in report:
        compact["core_lib_audit"] = {
            "freeze_mod_writes": bool((report.get("core_lib_audit") or {}).get("freeze_mod_writes"))
        }
    compact["hash_collisions_top"] = {
        h: len((collisions.get(h) or {}).get("files", [])) for h in ranked_hashes[:_COMPACT_COLLISION_LIMIT]
    }
    compact["hash_collisions_truncated"] = len(ranked_hashes) > _COMPACT_COLLISION_LIMIT
    compact["mods_total"] = len(mods)
    compact["full_report_evidence_id"] = ref.evidence_id
    compact["hint"] = (
        f"Full report: evidence_query(evidence_id='{ref.evidence_id}', list_key='mods', offset=0, limit=50); "
        "colliding hashes (ranked, with entries/advice): list_key='hash_collision_rows'"
    )
    inc_src = report.get("incremental")
    limit = _COMPACT_MOD_LIMIT
    tail_shrunk = False
    while True:
        compact["mods"] = [_slim_mod(m) for m in ranked[:limit]]
        compact["mods_truncated"] = len(ranked) > limit
        if isinstance(inc_src, dict):
            inc = dict(inc_src)
            inc["skipped_unchanged"] = list(inc.get("skipped_unchanged", []))[: max(limit, 0)]
            compact["incremental"] = inc
        if _json_size(compact) <= budget:
            return compact
        if limit > 0:
            limit //= 2
            continue
        if tail_shrunk:
            return compact
        _shrink_tail(compact)
        tail_shrunk = True


def batch_duplicate_copies(mods_root: Path, rules_root: Path | None) -> dict[str, Any]:
    """Same ``duplicate_copies`` block as ``orchestrator.diagnose_mods_batch``."""
    from .plugin_dedup import find_duplicate_copies, summarize_duplicate_copies

    try:
        return summarize_duplicate_copies(find_duplicate_copies(mods_root, rules_root=rules_root))
    except OSError as exc:
        return {"error": f"duplicate_copies_unavailable: {exc}"}


def run_ledger_batch_audit(
    ctx: ModfixContext,
    mods_root: str,
    *,
    game_id: str | None = None,
    gpu_vendor: str = "unknown",
    loader_root: str | None = None,
    game_exe_dir: str | None = None,
    catalog_path: str | None = None,
    patch_release_utc: str | None = None,
    cooldown_hours: float = 24.0,
    force: bool = False,
) -> dict[str, Any]:
    """Incremental batch audit backed by the verified-mods ledger.

    Reads user mods only. The single write is the ledger under ``ctx.state_root``.
    """
    from .orchestrator import (
        _call_internal,
        _discover_mod_dirs,
        _evaluate_patch_cooldown,
        diagnose_and_plan_mod,
    )

    mods_p = Path(mods_root).resolve()
    if not mods_p.exists():
        raise FileNotFoundError(f"mods_root does not exist: {mods_root}")
    eff_game = (game_id or "generic").lower()

    lpath = ledger_path(ctx.state_root)
    ledger, ledger_note = load_ledger(lpath)
    entries: dict[str, Any] = ledger["entries"]
    run_key = f"{eff_game}|{mods_p.as_posix()}"
    previous_run = ledger["runs"].get(run_key)

    core_audit = _call_internal(
        ctx,
        "env_audit_core_libs",
        game_id=eff_game,
        mods_root=str(mods_p),
        game_exe_dir=game_exe_dir,
        loader_root=loader_root,
    )
    conflict_rep = _call_internal(ctx, "ini_audit_conflicts", mods_root=str(mods_p), game_id=eff_game)
    cooldown = _evaluate_patch_cooldown(patch_release_utc, cooldown_hours)
    collisions = conflict_rep.get("hash_collisions", {})
    freeze_core = bool(core_audit.get("freeze_mod_writes"))
    context_sig = compute_context_sig(
        game_id=eff_game,
        gpu_vendor=gpu_vendor,
        catalog_path=catalog_path,
        rules_root=getattr(ctx, "rules_root", None),
    )
    ver = tool_version()
    now = _utc_now()

    mods_out: list[dict[str, Any]] = []
    verdict_counts: dict[str, int] = {}
    class_counts: dict[str, int] = {}
    skipped: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for mdir in _discover_mod_dirs(mods_p):
        key = ledger_key(eff_game, mods_p, mdir)
        seen_keys.add(key)
        sig, ini_count = compute_ini_sig(mdir)
        entry = entries.get(key)
        cls = classify_mod(entry, ini_sig=sig, context_sig=context_sig, mods_root=mods_p.as_posix())
        prefix = mdir.relative_to(mods_p).as_posix().lower() + "/"
        mod_coll = [
            h for h, info in collisions.items() if any(f.lower().startswith(prefix) for f in info.get("files", []))
        ]

        if cls == "unchanged" and not force and entry is not None:
            base_verdict = entry.get("base_verdict", entry.get("verdict", "healthy"))
            codes = [c for c in entry.get("issue_codes", []) if c != "HASH_COLLISION"]
            has_err = bool(entry.get("has_error_findings", False))
            step_count = entry.get("step_count", 0)
            top_issue = entry.get("top_issue")
            mod_game = entry.get("game_id", eff_game)
            audit_state = "skipped_unchanged"
        else:
            rep = diagnose_and_plan_mod(
                ctx,
                str(mdir),
                game_id=game_id,
                gpu_vendor=gpu_vendor,
                catalog_path=catalog_path,
                patch_release_utc=patch_release_utc,
                cooldown_hours=cooldown_hours,
                auto_stage_plans=False,
            )
            base_verdict = rep["verdict"]
            codes = issue_codes_from_report(rep)
            ds = rep.get("diagnostics_summary") or {}
            has_err = has_error_findings(base_verdict, ds)
            step_count = len(rep["playbook_steps"])
            top_issue = rep["playbook_steps"][0]["root_cause"] if rep["playbook_steps"] else None
            mod_game = rep["game_id"]
            audit_state = "forced" if force else cls
            verified = not has_err and base_verdict not in ("blocked_drm", "host_frozen")
            new_entry = {
                "mods_root": mods_p.as_posix(),
                "ini_sig": sig,
                "ini_count": ini_count,
                "context_sig": context_sig,
                "doctor_ver": ver,
                "verified": verified,
                "level": _level_for(base_verdict, verified),
                "verified_at": now if verified else (entry or {}).get("verified_at"),
                "audited_at": now,
                "base_verdict": base_verdict,
                "has_error_findings": has_err,
                "issue_codes": codes,
                "step_count": step_count,
                "top_issue": (top_issue or "")[:240] or None,
                "game_id": mod_game,
            }
            entries[key] = new_entry
            entry = new_entry

        class_counts[audit_state] = class_counts.get(audit_state, 0) + 1
        mod_risk = mod_collision_risk(collisions, mod_coll)
        verdict = apply_batch_overrides(
            base_verdict, freeze=freeze_core, colliding=bool(mod_risk["actionable_hashes"])
        )
        all_codes = sorted(set(codes) | ({"HASH_COLLISION"} if mod_coll else set()))
        status = status_for(verdict, has_err)
        verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1
        row = {
            "mod_name": mdir.name,
            "mod_root": str(mdir),
            "ledger_key": key,
            "game_id": mod_game,
            "verdict": verdict,
            "status": status,
            "audit": audit_state,
            "level": entry.get("level"),
            "step_count": step_count,
            "conflict_count": len(mod_coll),
            "colliding_hashes": mod_coll,
            "collision_risk_classes": mod_risk["risk_classes"],
            "top_issue": top_issue,
            "issue_codes": all_codes,
        }
        mods_out.append(row)
        if audit_state == "skipped_unchanged":
            skipped.append(
                {
                    "ledger_key": key,
                    "verdict": verdict,
                    "status": status,
                    "verified_at": entry.get("verified_at"),
                }
            )

    summary = build_status_summary(mods_out, previous_run)
    issue_code_counts = summary.pop("_issue_code_counts")
    status_counts = summary.pop("_status_counts")
    missing = sorted(
        k
        for k, e in entries.items()
        if k.startswith(f"{eff_game}/") and e.get("mods_root") == mods_p.as_posix() and k not in seen_keys
    )

    ledger["runs"][run_key] = {
        "at": now,
        "doctor_ver": ver,
        "mod_count": len(mods_out),
        "status_counts": status_counts,
        "issue_code_counts": issue_code_counts,
    }
    ledger["schema"] = LEDGER_SCHEMA
    ledger["updated_at"] = now

    if _is_within(lpath, mods_p):
        ledger_write = "skipped_state_root_inside_mods_root"
    else:
        save_ledger_atomic(lpath, ledger)
        ledger_write = "written"

    report = {
        "mods_root": str(mods_p),
        "game_id": eff_game,
        "freeze_mod_writes": bool(freeze_core or cooldown.get("active")),
        "major_patch_cooldown": cooldown,
        "core_lib_audit": core_audit,
        "hash_collision_count": conflict_rep.get("hash_collision_count", 0),
        "hash_collisions": collisions,
        "hash_risk_summary": conflict_rep.get("hash_risk_summary"),
        "duplicate_copies": batch_duplicate_copies(mods_p, getattr(ctx, "rules_root", None)),
        "mod_count": len(mods_out),
        "verdict_counts": verdict_counts,
        "batch_summary": summary,
        "incremental": {
            "mode": "force" if force else "incremental",
            "counts": class_counts,
            "audited_count": len(mods_out) - len(skipped),
            "skipped_unchanged_count": len(skipped),
            "skipped_unchanged": skipped,
            "ledger_entries_not_found": len(missing),
            "verified_policy": "verified only when no error-level findings (INI error/critical, hash cycle, DRM, host freeze)",
        },
        "ledger": {
            "path": str(lpath),
            "write": ledger_write,
            "doctor_ver": ver,
            "note": ledger_note,
        },
        "mods": mods_out,
    }
    return compact_batch_report(ctx, report)

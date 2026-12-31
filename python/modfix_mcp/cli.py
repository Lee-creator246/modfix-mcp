"""CLI entry point for modfix-mcp (doctor, serve, diagnose, repair, batch, rollback, harvest, render-preview, tools-check, migrate)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .catalog_store import discover_external_catalog_sources, harvest_verified_baseline
from .external_tools import build_tools_inventory
from .keybind_policy import REMAPPABLE_RULE_IDS
from .native_bridge import backend_info
from .orchestrator import diagnose_and_plan_mod, diagnose_mods_batch
from .render_preview import render_mesh_multiview
from .server import ModfixContext, serve_blocking


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_doctor() -> int:
    ctx = ModfixContext()
    repo_root = ctx.rules_root.parent
    games_dir = ctx.rules_root / "games"
    catalogs_dir = ctx.rules_root / "catalogs"
    rule_packs = sorted(p.stem for p in games_dir.glob("*.json")) if games_dir.exists() else []
    catalog_files = sorted(p.name for p in catalogs_dir.glob("*.json")) if catalogs_dir.exists() else []
    ext_cat = discover_external_catalog_sources(ctx.rules_root, state_root=None)
    inv = build_tools_inventory(state_root=None, repo_root=repo_root)
    info = {
        "version": __version__,
        "python": sys.version.split()[0],
        "native_bridge": backend_info(),
        "external_tools_detected": {k: v["path"] for k, v in inv.items()},
        "registered_tools_total": len(ctx.registry.list_all_tools()),
        "default_active_tools": len(ctx.registry.list_active_tools()),
        "rules_root_exists": ctx.rules_root.exists(),
        "game_rule_packs": rule_packs,
        "declarative_catalogs": catalog_files,
        "external_catalog_config": {
            "config_files_found": ext_cat["config_files_found"],
            "env_var_set": ext_cat["env_var_set"],
            "configured_dirs": [str(p) for p in ext_cat["catalog_dirs"]],
            "configured_game_files": {
                g: [str(p) for p in ps] for g, ps in ext_cat["game_files"].items()
            },
        },
    }
    _print_json(info)
    return 0


def cmd_tools_check(state_root: Path | None) -> int:
    ctx = ModfixContext(state_root=state_root)
    repo_root = ctx.rules_root.parent
    inv = build_tools_inventory(state_root=state_root, repo_root=repo_root)
    _print_json(
        {
            "version": __version__,
            "native_bridge": backend_info(),
            "portable_tools_dir": str((repo_root / ".tools").resolve()),
            "tools_config_candidates": [
                str((repo_root / "tools_config.json").resolve()),
                str(((state_root or (Path.cwd() / ".modfix")) / "tools_config.json").resolve()),
            ],
            "tools": inv,
        }
    )
    return 0


def cmd_diagnose(args: argparse.Namespace) -> int:
    ctx = ModfixContext(state_root=args.state_root)
    report = diagnose_and_plan_mod(
        ctx,
        mod_root=args.mod_root,
        game_id=args.game,
        gpu_vendor=args.gpu,
        target_api=args.api,
        loader_root=args.loader_root,
        mods_root=args.mods_root,
        game_exe_dir=args.game_exe_dir,
        catalog_path=args.catalog,
        patch_release_utc=args.patch_release_utc,
        cooldown_hours=args.cooldown_hours,
        auto_stage_plans=not args.no_stage,
    )
    _print_json(report)
    return 0


def cmd_repair(args: argparse.Namespace) -> int:
    ctx = ModfixContext(state_root=args.state_root)
    report = diagnose_and_plan_mod(
        ctx,
        mod_root=args.mod_root,
        game_id=args.game,
        gpu_vendor=args.gpu,
        target_api=args.api,
        loader_root=args.loader_root,
        mods_root=args.mods_root,
        game_exe_dir=args.game_exe_dir,
        catalog_path=args.catalog,
        patch_release_utc=args.patch_release_utc,
        cooldown_hours=args.cooldown_hours,
        auto_stage_plans=True,
    )

    if not args.apply or report["freeze_mod_writes"] or report["verdict"] == "blocked_drm":
        _print_json({"mode": "dry_run", "diagnosis": report})
        return 0

    applied_txs: list[dict[str, Any]] = []
    skipped_plans: list[dict[str, Any]] = []
    for sp in report.get("staged_plans", []):
        tx_res = ctx.invoke(
            "tx_apply_patch",
            {
                "plan_id": sp["plan_id"],
                "human_confirmed": bool(args.confirm),
            },
        )
        tx_data = tx_res["data"]
        if tx_res["ok"] and tx_data.get("status") == "committed":
            applied_txs.append(tx_data)
        else:
            skipped_plans.append({"plan_id": sp["plan_id"], "result": tx_data, "error": tx_res.get("error")})

    static_ver: dict[str, Any] | None = None
    rolled_back: list[dict[str, Any]] = []
    entry_inis = report.get("workspace_summary", {}).get("entry_inis") or []
    if applied_txs and entry_inis:
        ver_res = ctx.invoke(
            "verify_static_gate",
            {
                "mod_root": report["mod_root"],
                "entry_ini": entry_inis[0],
                "tx_id": applied_txs[0]["tx_id"],
                "game_id": report["game_id"],
                "gpu_vendor": args.gpu,
            },
        )
        static_ver = ver_res["data"]
        if not static_ver.get("static_verified") and not args.no_auto_rollback:
            for tx in reversed(applied_txs):
                rb = ctx.invoke("tx_rollback", {"tx_id": tx["tx_id"]})
                rolled_back.append(rb["data"])

    _print_json(
        {
            "mode": "rolled_back_on_verify_failure" if rolled_back else "applied",
            "mod_root": report["mod_root"],
            "game_id": report["game_id"],
            "applied_transactions": applied_txs,
            "skipped_plans": skipped_plans,
            "static_verification": static_ver,
            "auto_rolled_back": rolled_back,
        }
    )
    return 0 if not rolled_back else 2


def cmd_batch(args: argparse.Namespace) -> int:
    ctx = ModfixContext(state_root=args.state_root)
    if getattr(args, "incremental", False) or getattr(args, "force", False):
        from .verified_ledger import run_ledger_batch_audit

        report = run_ledger_batch_audit(
            ctx,
            mods_root=args.mods_root,
            game_id=args.game,
            gpu_vendor=args.gpu,
            loader_root=args.loader_root,
            game_exe_dir=args.game_exe_dir,
            catalog_path=args.catalog,
            patch_release_utc=args.patch_release_utc,
            cooldown_hours=args.cooldown_hours,
            force=args.force,
        )
        _print_json(report)
        return 0
    report = diagnose_mods_batch(
        ctx,
        mods_root=args.mods_root,
        game_id=args.game,
        gpu_vendor=args.gpu,
        loader_root=args.loader_root,
        game_exe_dir=args.game_exe_dir,
        catalog_path=args.catalog,
        patch_release_utc=args.patch_release_utc,
        cooldown_hours=args.cooldown_hours,
    )
    _print_json(report)
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    ctx = ModfixContext(state_root=args.state_root)
    res = ctx.invoke("tx_rollback", {"tx_id": args.tx_id, "force": args.force})
    if not res["ok"]:
        _print_json(res)
        return 1
    _print_json(res["data"])
    # A refused rollback changed nothing; exit non-zero so scripts notice.
    return 1 if str(res["data"].get("status", "")).startswith("rejected") else 0


def cmd_harvest(args: argparse.Namespace) -> int:
    ctx = ModfixContext()
    markers_file = ctx.rules_root / "managers" / "known_markers.json"
    markers = (
        list(json.loads(markers_file.read_text(encoding="utf-8")).get("ignored_markers", []))
        if markers_file.exists()
        else []
    )
    catalog = harvest_verified_baseline(
        source_dir=args.source_dir,
        game_id=args.game,
        ignored_markers=markers,
        include_disabled=args.include_disabled,
        fast_header_only=args.fast,
        anonymize=args.anonymize,
    )
    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(
            json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        catalog["written_to"] = str(out_p.resolve())
    _print_json(catalog)
    return 0


def cmd_render_preview(args: argparse.Namespace) -> int:
    res = render_mesh_multiview(
        Path(args.position_buf),
        Path(args.index_buf),
        Path(args.out_dir),
        pos_stride=args.pos_stride,
        ib_stride=args.ib_stride,
        width=args.size,
        height=args.size,
    )
    _print_json(res)
    return 0


def cmd_viewer(args: argparse.Namespace) -> int:
    ctx = ModfixContext(state_root=args.state_root)
    case_spec: dict[str, Any] = {
        "id": "case_1",
        "title": args.title or Path(args.mod_root).resolve().name,
        "game_id": args.game,
        "before_root": args.mod_root,
        "after_root": args.after_root,
        "base_model_root": args.base_root,
        "summary": args.summary or "",
        "repair_action": "修复前后对比" if args.after_root else "问题检视",
    }
    res = ctx.invoke(
        "mod_build_visual_viewer",
        {
            "output_html": args.output,
            "cases": [case_spec],
            "max_tex_size": args.max_tex_size,
        },
    )
    _print_json(res["data"] if res["ok"] else res)
    return 0 if res["ok"] else 1


def cmd_keybinds(args: argparse.Namespace) -> int:
    ctx = ModfixContext(state_root=args.state_root)
    audit_res = ctx.invoke(
        "ini_audit_keybinds",
        {
            "mod_root": args.mod_root,
            "game_id": args.game,
            "reserved_profile_path": args.reserved_profile,
        },
    )
    if not audit_res["ok"]:
        _print_json(audit_res)
        return 1
    audit_data = audit_res["data"]
    if not args.auto_adapt:
        _print_json(audit_data)
        return 0

    ops_by_file: dict[str, list[str]] = {}
    for d in audit_data.get("diagnostics", []):
        rel_f = d.get("file")
        if not rel_f:
            continue
        ops = ops_by_file.setdefault(rel_f, [])
        if d["rule_id"] == "KEY_PUNCT_OR_NUMPAD_VK" and "normalize_keybinds_vk" not in ops:
            ops.append("normalize_keybinds_vk")
        elif d["rule_id"] in REMAPPABLE_RULE_IDS and "remap_keybinds" not in ops:
            ops.append("remap_keybinds")

    staged: list[dict[str, Any]] = []
    applied: list[dict[str, Any]] = []
    for rel_f, ops in ops_by_file.items():
        if not ops:
            continue
        parsed = ctx.invoke("ini_parse_cst", {"mod_root": args.mod_root, "entry_ini": rel_f})
        cst_h = parsed["data"]["cst_handle"]
        plan = ctx.invoke(
            "patch_plan_ini",
            {
                "cst_handle": cst_h,
                "game_id": args.game,
                "operations": ops,
                "reserved_profile_path": args.reserved_profile,
                "mod_verified": args.mod_verified,
            },
        )["data"]
        if plan["status"] == "ready":
            staged.append({"file": rel_f, "plan_id": plan["plan_id"], "operations": ops})
            if args.apply:
                tx = ctx.invoke("tx_apply_patch", {"plan_id": plan["plan_id"]})["data"]
                applied.append(tx)

    _print_json(
        {
            "mode": "applied" if (args.apply and applied) else "dry_run",
            "audit": audit_data,
            "staged_plans": staged,
            "applied_transactions": applied,
        }
    )
    return 0


def cmd_optimize(args: argparse.Namespace) -> int:
    ctx = ModfixContext(state_root=args.state_root)
    scan = ctx.invoke("mod_scan_workspace", {"mod_root": args.mod_root, "game_id": args.game})["data"]
    all_inis = list(scan["entry_inis"]) + list(scan["companion_inis"])
    base_ops = ["clean_analyse_options", "prune_unused_missing_resources", "normalize_keybinds_vk"]
    if args.clamp_ib:
        base_ops.append("fix_ib_drawindexed_clamp")

    staged: list[dict[str, Any]] = []
    applied: list[dict[str, Any]] = []
    for rel_f in all_inis:
        parsed = ctx.invoke("ini_parse_cst", {"mod_root": args.mod_root, "entry_ini": rel_f})
        cst_h = parsed["data"]["cst_handle"]
        plan = ctx.invoke(
            "patch_plan_ini",
            {
                "cst_handle": cst_h,
                "game_id": args.game,
                "operations": base_ops,
            },
        )["data"]
        if plan["status"] == "ready":
            staged.append(
                {
                    "file": rel_f,
                    "plan_id": plan["plan_id"],
                    "requires_human_confirm": plan["requires_human_confirm"],
                    "unified_diff_preview": plan["unified_diff"][:1200],
                }
            )
            if args.apply:
                tx = ctx.invoke(
                    "tx_apply_patch",
                    {"plan_id": plan["plan_id"], "human_confirmed": bool(args.confirm)},
                )["data"]
                applied.append(tx)

    _print_json(
        {
            "mode": "applied" if (args.apply and applied) else "dry_run",
            "mod_root": scan["mod_root"],
            "game_id": args.game,
            "staged_plans": staged,
            "applied_transactions": applied,
        }
    )
    return 0


def _invoke_migration_tool(state_root: Path | None, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Run an F4 dump-migration tool handler directly (no family scoping, no 16 KB projection)."""
    ctx = ModfixContext(state_root=state_root)
    return ctx.registry.get(name).handler(**arguments)


def _copy_staged(staged: str, output: str | None) -> str | None:
    if not output:
        return None
    out_p = Path(output)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_bytes(Path(staged).read_bytes())
    return str(out_p.resolve())


def cmd_migrate(args: argparse.Namespace) -> int:
    try:
        if args.migrate_command == "snapshot":
            res = _invoke_migration_tool(
                args.state_root,
                "catalog_snapshot_resources",
                {
                    "dump_dir": args.dump_dir,
                    "game_id": args.game,
                    "game_version": args.game_version,
                    "anonymize": args.anonymize,
                },
            )
            staged = res["staged_snapshot_path"]
            summary: dict[str, Any] = {
                "game_id": res["game_id"],
                "game_version": res["game_version"],
                "resource_counts": res["resource_counts"],
                "staged_snapshot_path": staged,
            }
        elif args.migrate_command == "propose":
            res = _invoke_migration_tool(
                args.state_root,
                "catalog_propose_migrations",
                {
                    "old_source": args.old_source,
                    "new_source": args.new_source,
                    "game_id": args.game,
                    "from_version": args.from_version,
                    "to_version": args.to_version,
                    "focus_hashes": args.focus_hash or None,
                    "focus_mod_dir": args.focus_mod_dir,
                    "focus_only": args.focus_only,
                    "count_tolerance_pct": args.count_tolerance_pct,
                    "min_score": args.min_score,
                },
            )
            staged = res["staged_candidates_path"]
            cands = res.get("candidates", [])
            tiers: dict[str, int] = {}
            for c in cands:
                tiers[str(c.get("tier"))] = tiers.get(str(c.get("tier")), 0) + 1
            summary = {
                "game_id": res.get("game_id"),
                "from_version": res.get("from_version"),
                "to_version": res.get("to_version"),
                "candidate_count": len(cands),
                "ambiguous_count": sum(1 for c in cands if c.get("ambiguous")),
                "by_tier": dict(sorted(tiers.items())),
                "unchanged_count": len(res.get("unchanged", [])),
                "staged_candidates_path": staged,
            }
            if res.get("focus_report") is not None:
                summary["focus_report"] = {
                    k: v for k, v in res["focus_report"].items() if k != "items"
                }
        else:  # promote
            res = _invoke_migration_tool(
                args.state_root,
                "catalog_promote_migrations",
                {
                    "candidates_path": args.candidates_path,
                    "min_confidence": args.min_confidence,
                    "accept_hashes": args.accept or None,
                    "reject_hashes": args.reject or None,
                    "include_ambiguous": args.include_ambiguous,
                },
            )
            staged = res["staged_catalog_path"]
            summary = {
                "game_id": res.get("game_id"),
                "promoted_count": res["promoted_count"],
                "migrations": res["migrations"],
                "intra_step_chains": res.get("provenance", {}).get("intra_step_chains", []),
                "skipped_count": len(res.get("provenance", {}).get("skipped", [])),
                "staged_catalog_path": staged,
            }
    except (FileNotFoundError, ValueError) as exc:
        _print_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1
    written = _copy_staged(staged, args.output)
    if written:
        summary["written_to"] = written
    _print_json(summary)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="modfix-mcp",
        description="REA-style AI Mod Repair MCP Server & Orchestrator CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Inspect Python/Rust backend, external CLI tools, and rule packs")

    p_tools = sub.add_parser("tools-check", help="List open-source external tools, licenses, and install hints")
    p_tools.add_argument("--state-root", type=Path, default=None)

    p_serve = sub.add_parser("serve", help="Run MCP stdio server")
    p_serve.add_argument("--state-root", type=Path, default=None, help="Override .modfix state directory")

    for name, help_txt in (
        ("diagnose", "Run full read-only diagnosis & output an AI Repair Playbook"),
        ("repair", "Diagnose and optionally apply dry-run staged patches atomically with static verification"),
    ):
        p = sub.add_parser(name, help=help_txt)
        p.add_argument("mod_root", help="Path to target mod folder")
        p.add_argument("--game", default=None, help="gimi|srmi|zzmi|wwmi|efmi|generic")
        p.add_argument("--gpu", default="unknown", help="intel|nvidia|amd|unknown")
        p.add_argument("--api", default="dx11", help="dx11|dx12")
        p.add_argument("--loader-root", default=None)
        p.add_argument("--mods-root", default=None)
        p.add_argument("--game-exe-dir", default=None)
        p.add_argument("--catalog", default=None, help="Optional declarative hash catalog JSON")
        p.add_argument("--patch-release-utc", default=None)
        p.add_argument("--cooldown-hours", type=float, default=24.0)
        p.add_argument("--state-root", type=Path, default=None)
        if name == "diagnose":
            p.add_argument("--no-stage", action="store_true", help="Do not pre-stage dry-run plans")
        else:
            p.add_argument("--apply", action="store_true", help="Commit staged patches via tx_apply_patch")
            p.add_argument("--confirm", action="store_true", help="Approve human_confirmed plans")
            p.add_argument("--no-auto-rollback", action="store_true", help="Skip auto-rollback if static gate fails")

    p_batch = sub.add_parser("batch", help="Batch-audit an entire Mods/ tree into verdicts & collision summary")
    p_batch.add_argument("mods_root", help="Path to Mods/ root directory")
    p_batch.add_argument("--game", default=None)
    p_batch.add_argument("--gpu", default="unknown")
    p_batch.add_argument("--loader-root", default=None)
    p_batch.add_argument("--game-exe-dir", default=None)
    p_batch.add_argument("--catalog", default=None)
    p_batch.add_argument("--patch-release-utc", default=None)
    p_batch.add_argument("--cooldown-hours", type=float, default=24.0)
    p_batch.add_argument("--state-root", type=Path, default=None)
    p_batch.add_argument(
        "--incremental",
        action="store_true",
        help="Skip mods whose active INIs are unchanged since last verified (ledger in <state-root>)",
    )
    p_batch.add_argument(
        "--force",
        action="store_true",
        help="Re-audit every mod and refresh the verified-mods ledger",
    )

    p_rb = sub.add_parser("rollback", help="Atomically rollback a committed transaction by tx_id")
    p_rb.add_argument("tx_id")
    p_rb.add_argument("--state-root", type=Path, default=None)
    p_rb.add_argument(
        "--force",
        action="store_true",
        help="Roll back even if files were edited after the tx; edited contents are backed up first",
    )

    p_harv = sub.add_parser("harvest", help="Harvest verified working Mod(s) into a declarative baseline catalog JSON")
    p_harv.add_argument("source_dir")
    p_harv.add_argument("--game", required=True)
    p_harv.add_argument("--output", default=None, help="Output JSON catalog file path")
    p_harv.add_argument("--include-disabled", action="store_true")
    p_harv.add_argument("--fast", action="store_true", help="Use fast 148-byte DDS header inspection (skip mip CRC32C)")
    p_harv.add_argument("--anonymize", action="store_true", help="Strip local paths and mod folder names for safe sharing")

    p_kb = sub.add_parser("keybinds", help="Audit and optionally adapt [Key*] bindings via lossless CST")
    p_kb.add_argument("mod_root")
    p_kb.add_argument("--game", required=True)
    p_kb.add_argument("--reserved-profile", default=None, help="Optional custom reserved hotkeys JSON")
    p_kb.add_argument("--auto-adapt", action="store_true", help="Plan VK normalization and conflict-free key remapping")
    p_kb.add_argument("--apply", action="store_true", help="Commit staged keybind plans via tx_apply_patch")
    p_kb.add_argument(
        "--mod-verified",
        action="store_true",
        help="Allow remapping (mod already repaired, configured and key-tested)",
    )
    p_kb.add_argument("--state-root", type=Path, default=None)

    p_opt = sub.add_parser("optimize", help="Clean analyse_options, prune unused missing resources, and normalize keybind VK syntax")
    p_opt.add_argument("mod_root")
    p_opt.add_argument("--game", required=True)
    p_opt.add_argument("--clamp-ib", action="store_true", help="Also clamp provably out-of-bounds IB draw calls (requires --confirm)")
    p_opt.add_argument("--apply", action="store_true", help="Commit staged optimization plans via tx_apply_patch")
    p_opt.add_argument("--confirm", action="store_true", help="Approve human_confirmed plans (e.g. --clamp-ib)")
    p_opt.add_argument("--state-root", type=Path, default=None)

    p_ren = sub.add_parser("render-preview", help="Render 4-view offline PNG previews from Position.buf + .ib")
    p_ren.add_argument("position_buf")
    p_ren.add_argument("index_buf")
    p_ren.add_argument("--out-dir", required=True)
    p_ren.add_argument("--pos-stride", type=int, default=40)
    p_ren.add_argument("--ib-stride", type=int, default=None)
    p_ren.add_argument("--size", type=int, default=128)

    p_view = sub.add_parser("viewer", help="Build standalone interactive WebGL2 3D inspector & Before/After comparison HTML viewer")
    p_view.add_argument("mod_root", help="Before (original/problem) mod directory")
    p_view.add_argument("--game", required=True, help="gimi|srmi|zzmi|wwmi|efmi")
    p_view.add_argument("--after-root", default=None, help="Optional repaired mod directory for Before/After comparison")
    p_view.add_argument("--base-root", default=None, help="Optional base character reference mod directory to fill unmodified head/face/hair/body parts")
    p_view.add_argument("--output", required=True, help="Output self-contained .html path")
    p_view.add_argument("--title", default=None)
    p_view.add_argument("--summary", default=None)
    p_view.add_argument("--max-tex-size", type=int, default=768)
    p_view.add_argument("--state-root", type=Path, default=None)

    p_mig = sub.add_parser(
        "migrate", help="Hash migration after a game update: snapshot / propose / promote (FrameAnalysis dumps)"
    )
    mig_sub = p_mig.add_subparsers(dest="migrate_command", required=True)
    p_ms = mig_sub.add_parser("snapshot", help="Fingerprint a FrameAnalysis dump into a reusable snapshot JSON")
    p_ms.add_argument("dump_dir")
    p_ms.add_argument("--game", required=True)
    p_ms.add_argument("--game-version", default=None)
    p_ms.add_argument("--anonymize", action="store_true", help="Redact local paths for safe sharing")
    p_mp = mig_sub.add_parser("propose", help="Propose old->new hash candidates between two snapshots or dump dirs")
    p_mp.add_argument("old_source", help="Old snapshot JSON or dump dir")
    p_mp.add_argument("new_source", help="New snapshot JSON or dump dir")
    p_mp.add_argument("--game", required=True)
    p_mp.add_argument("--from-version", default=None)
    p_mp.add_argument("--to-version", default=None)
    p_mp.add_argument("--focus-hash", action="append", default=[], help="Hash your mods use (repeatable)")
    p_mp.add_argument("--focus-mod-dir", default=None, help="Mod folder whose INI hashes to focus on")
    p_mp.add_argument("--focus-only", action="store_true")
    p_mp.add_argument("--count-tolerance-pct", type=float, default=15.0)
    p_mp.add_argument("--min-score", type=float, default=0.35)
    p_mpr = mig_sub.add_parser("promote", help="Promote reviewed candidates into a catalog with migrations + migration_meta")
    p_mpr.add_argument("candidates_path")
    p_mpr.add_argument("--min-confidence", type=float, default=0.85)
    p_mpr.add_argument("--accept", action="append", default=[], help="Old hash to promote regardless of score (repeatable)")
    p_mpr.add_argument("--reject", action="append", default=[], help="Old hash never to promote (repeatable)")
    p_mpr.add_argument("--include-ambiguous", action="store_true")
    for p_m in (p_ms, p_mp, p_mpr):
        p_m.add_argument("--output", default=None, help="Also copy the full result JSON to this path")
        p_m.add_argument("--state-root", type=Path, default=None)

    args = parser.parse_args(argv)
    if args.command == "doctor":
        return cmd_doctor()
    if args.command == "tools-check":
        return cmd_tools_check(args.state_root)
    if args.command == "serve":
        serve_blocking(state_root=args.state_root)
        return 0
    if args.command == "diagnose":
        return cmd_diagnose(args)
    if args.command == "repair":
        return cmd_repair(args)
    if args.command == "batch":
        return cmd_batch(args)
    if args.command == "rollback":
        return cmd_rollback(args)
    if args.command == "harvest":
        return cmd_harvest(args)
    if args.command == "keybinds":
        return cmd_keybinds(args)
    if args.command == "optimize":
        return cmd_optimize(args)
    if args.command == "render-preview":
        return cmd_render_preview(args)
    if args.command == "viewer":
        return cmd_viewer(args)
    if args.command == "migrate":
        return cmd_migrate(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

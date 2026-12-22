"""Intent-aware render verdicts for F7 visual verification (pure logic, no I/O).

A render diff only means something once you know what the fix was supposed to do:

* ``restore_to_reference`` -- the fix should make the Mod look like a known-good *target*
  reference (e.g. original game asset extracted via ``asset_extract_reference``, or a golden render).
  Passes when every candidate view matches the target. The pre-fix snapshot can never stand in for
  the target, because the pre-fix state is usually the broken one.
* ``expected_change`` -- the fix is meant to change appearance (hash remap, shader / texture fix,
  exploded-mesh repair). The candidate must visibly differ from the pre-fix *baseline*. Without a
  target reference, "it changed" is not proof that it is now correct, so the verdict is
  ``inconclusive`` rather than ``pass``.
* ``no_visual_change`` -- the fix must not affect appearance (keybinds, perf tweaks, INI cleanup).
  Passes when the candidate still matches the baseline (or the reference if no baseline is given).

Every verdict is one of ``pass`` / ``fail`` / ``inconclusive``. Only ``pass`` may lead to
``render_verified = True``.
"""

from __future__ import annotations

from typing import Any

FIX_INTENTS: tuple[str, ...] = ("restore_to_reference", "expected_change", "no_visual_change")

OUTCOME_PASS = "pass"
OUTCOME_FAIL = "fail"
OUTCOME_INCONCLUSIVE = "inconclusive"


def resolve_fix_intent(
    fix_intent: str | None, *, has_reference: bool, has_baseline: bool
) -> tuple[str | None, str]:
    """Return ``(intent, source)`` where source is ``explicit`` / ``inferred`` / ``missing``.

    Only one case is safe to infer: a caller that supplies a target reference and no baseline is
    asking "does it look like this?", i.e. ``restore_to_reference``. A baseline alone is ambiguous
    (should the look stay the same or change?), so the intent stays missing.
    """
    if fix_intent is not None:
        if fix_intent not in FIX_INTENTS:
            raise ValueError(
                f"Unknown fix_intent '{fix_intent}'. Expected one of: {', '.join(FIX_INTENTS)}"
            )
        return fix_intent, "explicit"
    if has_reference and not has_baseline:
        return "restore_to_reference", "inferred"
    return None, "missing"


def _usable(cmp: dict[str, Any] | None) -> bool:
    return bool(cmp) and "error" not in cmp


def _within(cmp: dict[str, Any], max_mean: float, max_peak: float) -> bool:
    return cmp["mean_error"] <= max_mean and cmp["peak_error"] <= max_peak


def _changed(cmp: dict[str, Any], min_mean: float, min_peak: float) -> bool:
    return cmp["mean_error"] > min_mean or cmp["peak_error"] > min_peak


def _verdict(outcome: str, status: str, reason: str, **extra: Any) -> dict[str, Any]:
    return {"render_outcome": outcome, "status": status, "reason": reason, **extra}


def judge_render_outcome(
    *,
    fix_intent: str | None,
    intent_source: str,
    views: list[dict[str, Any]],
    has_reference: bool,
    has_baseline: bool,
    vlm_defects: list[str],
    max_mean_error: float,
    max_peak_error: float,
    min_change_mean_error: float,
    min_change_peak_error: float,
) -> dict[str, Any]:
    """Decide pass / fail / inconclusive for already-computed per-view comparisons.

    Each entry of ``views`` may carry ``vs_reference`` (candidate vs target), ``vs_baseline``
    (candidate vs pre-fix) and ``baseline_vs_reference`` comparisons. A comparison is either a
    metrics dict (``mean_error`` / ``peak_error``) or ``{"error": "<reason>"}``.

    Each view gets ``ok`` (bool) and, where relevant, ``matches_reference`` / ``changed_from_baseline``
    annotations written in place.
    """
    base = {"fix_intent": fix_intent, "fix_intent_source": intent_source}

    if fix_intent is None:
        return {
            **base,
            **_verdict(
                OUTCOME_INCONCLUSIVE,
                "fix_intent_required",
                "Only a pre-fix baseline was given; pass fix_intent (expected_change or "
                "no_visual_change) or a known-good target reference to judge the render.",
            ),
        }

    if fix_intent == "restore_to_reference" and not has_reference:
        return {
            **base,
            **_verdict(
                OUTCOME_INCONCLUSIVE,
                "target_reference_missing",
                "restore_to_reference needs a known-good target reference; the pre-fix baseline "
                "cannot serve as the target.",
            ),
        }
    if fix_intent == "expected_change" and not (has_baseline or has_reference):
        return {
            **base,
            **_verdict(
                OUTCOME_INCONCLUSIVE,
                "baseline_missing",
                "expected_change needs the pre-fix baseline (or a target reference) to compare against.",
            ),
        }
    if fix_intent == "no_visual_change" and not (has_baseline or has_reference):
        return {
            **base,
            **_verdict(
                OUTCOME_INCONCLUSIVE,
                "baseline_missing",
                "no_visual_change needs the pre-fix baseline (or a reference) to compare against.",
            ),
        }

    # Any comparison we needed but could not compute makes the run inconclusive (not a pass).
    needs_ref = fix_intent == "restore_to_reference" or (
        fix_intent == "expected_change" and has_reference
    )
    needs_base = (fix_intent == "expected_change" and not has_reference) or (
        fix_intent == "no_visual_change" and has_baseline
    )
    needs_ref = needs_ref or (fix_intent == "no_visual_change" and not has_baseline)

    errored: list[int] = []
    for idx, v in enumerate(views):
        if (needs_ref and not _usable(v.get("vs_reference"))) or (
            needs_base and not _usable(v.get("vs_baseline"))
        ):
            errored.append(idx)

    # Annotate views.
    for v in views:
        ref_cmp = v.get("vs_reference")
        base_cmp = v.get("vs_baseline")
        if _usable(ref_cmp):
            v["matches_reference"] = _within(ref_cmp, max_mean_error, max_peak_error)
        if _usable(base_cmp):
            v["changed_from_baseline"] = _changed(
                base_cmp, min_change_mean_error, min_change_peak_error
            )
            v["unchanged_from_baseline"] = _within(base_cmp, max_mean_error, max_peak_error)
        bvr = v.get("baseline_vs_reference")
        if _usable(bvr):
            v["baseline_matched_reference"] = _within(bvr, max_mean_error, max_peak_error)

    summary: dict[str, Any] = {"total_views": len(views)}

    if vlm_defects:
        for v in views:
            v["ok"] = False
        return {
            **base,
            **summary,
            **_verdict(
                OUTCOME_FAIL,
                "vlm_defects_reported",
                f"{len(vlm_defects)} blocking visual defect note(s) were reported.",
            ),
        }

    if errored:
        for idx, v in enumerate(views):
            v["ok"] = False if idx in errored else v.get("ok", False)
        return {
            **base,
            **summary,
            **_verdict(
                OUTCOME_INCONCLUSIVE,
                "comparison_error",
                f"{len(errored)} view(s) could not be compared (missing file, decode error or "
                "dimension mismatch).",
                errored_views=errored,
            ),
        }

    if fix_intent == "restore_to_reference" or (fix_intent == "expected_change" and has_reference):
        for v in views:
            v["ok"] = bool(v["matches_reference"])
        passed = sum(1 for v in views if v["ok"])
        summary["passed_views"] = passed
        extra: dict[str, Any] = {}
        if has_baseline and all(v.get("baseline_matched_reference") for v in views):
            extra["note"] = "baseline_already_matched_reference"
        if fix_intent == "expected_change" and has_baseline:
            extra["changed_views"] = sum(1 for v in views if v.get("changed_from_baseline"))
        if passed == len(views):
            return {
                **base,
                **summary,
                **extra,
                **_verdict(OUTCOME_PASS, "verified", "Every view matches the target reference."),
            }
        return {
            **base,
            **summary,
            **extra,
            **_verdict(
                OUTCOME_FAIL,
                "visual_regression_failed",
                f"{len(views) - passed} of {len(views)} view(s) differ from the target reference.",
            ),
        }

    if fix_intent == "expected_change":
        changed = sum(1 for v in views if v["changed_from_baseline"])
        for v in views:
            # A view is "ok" only in the weak sense that it moved; the run can't pass without a target.
            v["ok"] = bool(v["changed_from_baseline"])
        summary["changed_views"] = changed
        if changed == 0:
            return {
                **base,
                **summary,
                **_verdict(
                    OUTCOME_FAIL,
                    "expected_change_not_observed",
                    "The fix was expected to change appearance, but every view still matches the "
                    "pre-fix baseline.",
                ),
            }
        return {
            **base,
            **summary,
            **_verdict(
                OUTCOME_INCONCLUSIVE,
                "change_detected_unconfirmed",
                f"{changed} of {len(views)} view(s) changed from the pre-fix baseline, but without a "
                "known-good target reference the new look cannot be confirmed as correct.",
            ),
        }

    # no_visual_change
    key = "unchanged_from_baseline" if has_baseline else "matches_reference"
    for v in views:
        v["ok"] = bool(v[key])
    passed = sum(1 for v in views if v["ok"])
    summary["passed_views"] = passed
    if passed == len(views):
        return {
            **base,
            **summary,
            **_verdict(
                OUTCOME_PASS,
                "verified",
                "Every view is unchanged, as expected for a fix with no visual impact.",
            ),
        }
    return {
        **base,
        **summary,
        **_verdict(
            OUTCOME_FAIL,
            "unexpected_visual_change",
            f"{len(views) - passed} of {len(views)} view(s) changed, but the fix should not affect "
            "appearance.",
        ),
    }

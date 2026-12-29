"""Optional quality pipeline around the unchanged chunk reviewer and verdict.

Large PRs receive broad context and full candidate verification. Smaller PRs
skip context analysis and verify only new, high-risk candidates.
"""
from __future__ import annotations

import json
import os
import time

from review.claude_runner import KOREAN_GRACE_S
from review.failure import log
from review.prompt import build_prompt
from review.quality_context import describe_pr, enabled, context_prompt, shared_context
from review.quality_session import CONTEXT, phase_paths, session
from review.quality_verify import candidates, high_risk, verify
from review.quality_audit import emit


def _write_audit(paths, audit):
    path = os.path.join(paths["work"], "quality.json")
    try:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(audit, f, ensure_ascii=False, indent=2)
        os.replace(path + ".tmp", path)
        return True
    except (OSError, UnicodeError) as exc:
        log("품질 검증 artifact 기록 실패: %s" % type(exc).__name__)
        return False


def review_chunks(chunks, ctx, scope, cfg, paths, env, head, deadline, run_all):
    # Off is an exact bypass. A small clean PR never needs a verifier session.
    audit = {"mode": cfg["quality_mode"], "enabled": False}
    if cfg["quality_mode"] == "off":
        _write_audit(paths, audit)
        return run_all(chunks, [build_prompt(c, ctx) for c in chunks], cfg, paths, env, deadline), audit
    manifest = describe_pr(scope["pr_files"], cfg)
    if not enabled(manifest, cfg):
        results = run_all(chunks, [build_prompt(c, ctx) for c in chunks], cfg, paths, env, deadline)
        try:
            selected = [c for c in candidates(results, chunks, scope["changed"], cfg, scope["previous"],
                                              scope.get("deleted_files"))
                        if high_risk(c, cfg)]
        except Exception as exc:
            audit["candidate_inventory_error"] = type(exc).__name__
            log("품질 검증 후보 목록 실패: %s" % type(exc).__name__)
            _write_audit(paths, audit)
            return results, audit
        if not selected:
            _write_audit(paths, audit)
            return results, audit
        audit.update(enabled=True, manifest=manifest, context_analysis=None,
                     verification_scope="high_risk")
        log("차단 가능/고위험 새 지적 검증: 후보 %d" % len(selected))
        verify_end = min(deadline, time.monotonic() + cfg["quality_verify_budget_s"])
        return _verify(results, chunks, scope, shared_context(manifest, None), ctx,
                       cfg, paths, env, head, verify_end, audit, selected)

    audit.update(enabled=True, manifest=manifest, context_analysis=None, decisions=[],
                 verification_scope="all")
    left = max(0, deadline - time.monotonic())
    # Never reserve a second pass at the expense of the primary review on a short budget.
    # The review runner's existing Korean re-ask grace can consume some of the reserve.
    reserve = min(cfg["quality_verify_budget_s"], int(left * 0.12))
    if reserve < KOREAN_GRACE_S + 60:
        reserve = 0
    review_end = deadline - reserve
    context_limit = min(cfg["quality_session_s"], int(left * 0.04))
    analysis = None
    if context_limit >= 30:
        try:
            analysis = session(CONTEXT, 0, [e["path"] for e in manifest["files"]],
                               context_prompt(ctx["pr_title"], manifest, ctx.get("pr_description", "")), cfg,
                               phase_paths(paths, CONTEXT), env,
                               min(review_end, time.monotonic() + context_limit))
        except Exception as exc:
            log("전체 맥락 분석 실패 — 파일 목록만 사용: %s" % type(exc).__name__)
    audit["context_analysis"] = analysis
    shared = shared_context(manifest, analysis)
    # Keep the full-PR manifest as context only. Existing per-chunk restrictions still apply.
    ctx = dict(ctx, pr_context=shared)
    log("큰 PR 품질 검증 (%s): 전체 맥락 %s, 검증 예약 %ds" %
        (cfg["quality_mode"], "분석 완료" if analysis else "파일 목록", reserve))
    primary_cfg = dict(cfg, deadline_s=max(1, int(review_end - time.monotonic())))
    results = run_all(chunks, [build_prompt(c, ctx) for c in chunks],
                      primary_cfg, paths, env, review_end)
    return _verify(results, chunks, scope, shared, ctx, cfg, paths, env, head, deadline, audit)


def _verify(results, chunks, scope, shared, ctx, cfg, paths, env, head, deadline, audit,
            selected=None):
    try:
        filtered, decisions = verify(results, chunks, scope, shared, ctx["rules"],
                                     cfg, paths, env, head, deadline, all_candidates=selected)
    except Exception as exc:
        # Enrichment failure must not erase review results or affect existing issue rechecks.
        log("새 지적 검증 실패 — 기존 결과 유지: %s" % type(exc).__name__)
        audit["error"] = type(exc).__name__
        filtered, decisions = results, []
        # Even if the verifier unexpectedly raises, retain the eligible original
        # candidates in the audit as unverified, rather than reporting zero.
        try:
            inventory = selected if selected is not None else candidates(
                results, chunks, scope["changed"], cfg, scope["previous"], scope.get("deleted_files"))
            decisions = [{"id": c["id"], "finding": c["finding"], "verification": None,
                          "disposition": "keep_unverified", "suppressed": False}
                         for c in inventory]
        except Exception as inventory_exc:
            audit["candidate_inventory_error"] = type(inventory_exc).__name__
            log("품질 검증 후보 목록 실패: %s" % type(inventory_exc).__name__)
    audit["decisions"] = decisions
    audit["suppressed"] = sum(d["suppressed"] for d in decisions)
    audit["would_suppress"] = sum(d["disposition"].startswith("suppress_") for d in decisions)
    artifact_written = _write_audit(paths, audit)
    if not artifact_written and audit["suppressed"]:
        # Never remove a finding without preserving the reason for later inspection.
        log("검증 기록을 저장할 수 없어 새 지적 원문 유지")
        audit["suppressed"] = 0
        audit["error"] = "audit write failed"
        for d in decisions:
            d["suppressed"] = False
        filtered = results
    # The final log is the durable audit when GHES cannot upload artifacts.
    # Record the actual outcome only after any rollback.
    log("새 지적 검증: 후보 %d · 결과 수신 %d · 게시 제외 %d (제외 후보 %d)" %
        (len(decisions), sum(d["verification"] is not None for d in decisions),
         audit["suppressed"], audit["would_suppress"]))
    emit(audit, head, artifact_written)
    return filtered, audit

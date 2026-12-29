"""CLI: PR + previous bot state -> scope -> chunks -> claude per chunk -> verdict -> post."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Dict, List, Optional

from review import cli_util as cu
from review import rules, report, coverage, publish_report, final_summary
from review import scope as sc
from review.aggregate import merge, split_inline
from review.claude_cmd import write_agents_file
from review.claude_runner import run_all
from review.config import KIT_DIR, load_config
from review.diff_split import build_chunks, line_map
from review.failure import log, post, report_failure
from review.github_api import GitHub, GitHubError
from review.gitutil import GitError, git, revision_hint
from review.ledger import apply_waivers, assign_recheck, pending_after, prompt_lists, shown_lines
from review.previous import anchor_of
from review.prompt import orphan_split
from review.quality import review_chunks
from review.render import issue_marker, parse_state, render_body, render_inline, state_marker
from review.validate import normalize_state

LLM_ENV = ("AI_REVIEW_LLM_BASE_URL", "AI_REVIEW_LLM_API_KEY")
ONLINE_ENV = ("GITHUB_API_URL", "GITHUB_REPOSITORY", "AI_REVIEW_BOT_PAT", "AI_REVIEW_BOT_NAME")
AGENT_MD = os.path.join(KIT_DIR, "agent", "pr-reviewer.md")
# The state marker of the review this process posted last (`main` resets it): the mention
# phase starts from it, as a listing right after the post may not show that review yet.
LAST_POSTED: Optional[dict] = None
# True when the review phase of this process tried to post its review and it did not get
# stored as far as it knows (refused, or the outcome unknown): the mention phase stays out.
POST_FAILED = False


def _fail(msg: str) -> int:
    print("ai-review: error: " + msg, file=sys.stderr, flush=True)
    return 2


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python3 -m review", description="AI PR review")
    p.add_argument("--repo", default=".", help="checked-out PR repository")
    p.add_argument("--base", help="base sha (default: PR base)")
    p.add_argument("--head", help="head sha (default: PR head)")
    p.add_argument("--pr", type=int, help="pull request number (online mode)")
    p.add_argument("--dry-run", action="store_true", help="print the review, post nothing")
    p.add_argument("--config", help="extra config JSON file")
    p.add_argument("--set", action="append", default=[], metavar="KEY=JSON",
                   help="config override (repeatable)")
    p.add_argument("--out-dir", help="work dir (default $RUNNER_TEMP/ai-review)")
    p.add_argument("--state-file", help="dry-run: previous State JSON")
    p.add_argument("--pr-title", help="dry-run: planned PR title")
    p.add_argument("--pr-description", help="dry-run: planned PR description")
    return p


def _missing(args, env) -> List[str]:
    need = [k for k in LLM_ENV if not env.get(k)]
    if args.dry_run:
        return need + ["--" + k for k in ("base", "head") if not getattr(args, k)]
    return need + [k for k in ONLINE_ENV if not env.get(k)] + ([] if args.pr else ["--pr"])


def _inputs(args, env, cfg):
    """Return (gh, base, head, title, description, prev)."""
    if args.dry_run:
        return (None, args.base, args.head, args.pr_title or "", args.pr_description or "",
                cu.read_state_file(args.state_file))
    gh = GitHub(env["GITHUB_API_URL"], env["AI_REVIEW_BOT_PAT"], env["GITHUB_REPOSITORY"], args.pr)
    gh.report_mode = cfg["publish_mode"] == "report"
    gh.compact_mode = cfg["publish_mode"] == "compact"
    gh.include_report_state = True
    pr = gh.get_pr()
    base, head = args.base or pr["base"]["sha"], args.head or pr["head"]["sha"]
    bot = env["AI_REVIEW_BOT_NAME"]
    prev = normalize_state(gh.latest_state(bot))
    return gh, base, head, pr.get("title") or "", pr.get("body") or "", apply_waivers(prev, gh.dismissed_ids(bot))


def main(argv: Optional[List[str]] = None) -> int:
    global LAST_POSTED, POST_FAILED
    LAST_POSTED, POST_FAILED = None, False
    t0 = time.monotonic()
    args = _parser().parse_args(argv)
    env = dict(os.environ)
    try:
        cfg = load_config(args.config, cu.parse_overrides(args.set))
    except (KeyError, ValueError, OSError) as e:
        return _fail("invalid config: %s" % e)
    missing = _missing(args, env)
    if missing:
        return _fail("missing required environment/arguments: " + ", ".join(missing))
    deadline = t0 + cfg["deadline_s"]
    out_dir = os.path.abspath(args.out_dir or cu.default_out_dir(env))
    repo = os.path.abspath(args.repo)
    gh = head = None
    pending = False
    try:
        gh, base, head, title, description, prev = _inputs(args, env, cfg)
        report_mode = cfg["publish_mode"] == "report"
        if prev and ((report_mode and prev.get("review_base") != base)
                     or (not report_mode and prev.get("review_base"))):
            # Re-review a changed base or a migrated native marker, but retain known issues.
            prev = dict(prev, complete=False, approvable=False, seen={}, seen_files={},
                        seen_hunks={})
        if gh and report_mode:
            POST_FAILED = True
            publish_report.begin(gh, head, base)
            pending = True
        if gh and (report_mode or gh.compact_mode):
            if git(repo, "rev-parse", "HEAD").strip() != head or git(repo, "status", "--porcelain", "--untracked-files=no").strip():
                raise ValueError("compact/report mode requires checkout of the pinned PR head with no tracked changes")
        scope = sc.determine(repo, base, head, prev, cfg)
        scope["base"] = base
        # Excluded-only pushes still need a gate for the new SHA.
        if cfg["publish_mode"] in ("compact", "report") and scope["mode"] == "unchanged" and prev and (
                prev["sha"] != head or not prev.get("complete")
                or (report_mode and prev.get("review_base") != base)):
            scope["mode"] = "incremental"
    except GitHubError as e:
        log("GitHub 조회 실패: %s" % e)
        _clear_report_pending(gh, head, pending)
        return 1
    except (GitError, OSError, ValueError) as e:
        print("ai-review: error: %s" % e, file=sys.stderr, flush=True)
        _clear_report_pending(gh, head, pending)
        return 1
    try:
        return _review(args, env, cfg, t0, deadline, out_dir, repo, gh, head, title, description, scope)
    except Exception as e:  # unexpected bug: never leave the PR without a comment
        # In report mode the pending status must never turn into an approval on failure,
        # nor should exceptional runs create new PR comments.
        if gh and gh.report_mode:
            try:
                gh.review_status(head, "error", "AI review execution failed")
            except GitHubError:
                pass
            return report_failure(None, head, e)
        return report_failure(gh, head, e)


def _clear_report_pending(gh, head: Optional[str], pending: bool) -> None:
    """In report mode, a setup failure must not leave the pending gate behind."""
    if not (gh and head and pending):
        return
    try:
        gh.review_status(head, "error", "AI review execution failed")
    except GitHubError:
        pass


def _pending(review: dict, ids: List[str]) -> List[str]:
    """Pending ids of issues that are still open after this run (a closed one needs no recheck)."""
    live = {p["id"] for p in review["previous"] if p["status"] in ("open", "unclear")}
    return [i for i in ids if i in live]


WEAK_MSG = "이전 커밋을 찾을 수 없어 위치 추적이 약해짐"


def _log_left_out(orphan_ids: List[str], recheck_ids: List[str]) -> None:
    """Orphans the prompt leaves out (list cap) and rechecks that did not fit."""
    if orphan_ids:
        log("고아 이슈 %d건은 프롬프트 목록에서 제외됨: %s" % (len(orphan_ids), ", ".join(orphan_ids)))
    if recheck_ids:
        log("다시 확인할 이슈 %d건을 이번 실행에 담지 못함 (크기 제한 또는 조각 제한, 다음 실행에서 다시 확인): %s"
            % (len(recheck_ids), ", ".join(recheck_ids)))


def _log_cut(review: dict, recheck: dict) -> None:
    """Open issues whose recheck item had a region line too long to show whole: their
    `resolved` report cannot count, and no later run can show more, so they are not pending."""
    live = {p["id"] for p in review["previous"] if p["status"] in ("open", "unclear")}
    pending = set(review["recheck_pending"])
    for items in recheck.values():
        for i in items:
            if i.get("region_cut") and i["id"] in live and i["id"] not in pending:
                log("줄이 너무 길어 재검토 불가: %s" % i["id"])


def _cut_files(scope: dict, chunks: List[dict]) -> List[str]:
    """Files with a line too long for a chunk: cut in this run (any chunk) or stored as cut and
    still in the head. Each is logged: with the line when it was cut in this run."""
    rows = [(p, n) for c in chunks for p, lines in (c.get("cut") or {}).items() for n in lines]
    for p, n in rows:
        log("줄이 너무 길어 일부만 검토함: %s:%d" % (p, n))
    now = {p for p, _ in rows}
    for p in scope.get("cut_files") or ():
        if p not in now:
            log("줄이 너무 길어 일부만 검토함: %s" % p)
    return sorted(now | set(scope.get("cut_files") or ()))


def _log_matches(review: dict) -> None:
    """Each finding swallowed by the ledger, each link the model made (and the resolved
    report it overrode), and each new finding kept next to a known issue (open or closed)."""
    for d in review.get("duplicates") or []:
        if d.get("folded"):
            continue  # logged below with its detail
        log("기존 이슈와 중복되어 생략: %s:%s (이슈 %s)" % (d["file"], d["line"], d["dup_of"]))
    for d in review.get("folded") or []:
        log("기존 이슈에 합쳐진 지적: %s:%s %s (%s) %s — %s" % (
            d["file"], d["line"], d["severity"], d["dup_of"], d["title"], d["detail"]))
    for d in review.get("overlap") or []:
        log("겹치는 조각의 같은 지적 생략: %s:%s %s" % (d["file"], d["line"], d["title"]))
    for x in review.get("links") or []:
        log("기존 이슈에 연결: %s:%s (이슈 %s)" % (x["file"], x["line"], x["id"]))
    for x in (review.get("links") or []) + (review.get("evidence") or []):
        if x.get("reopened"):
            log("같은 문제가 다시 지적되어 %s: %s:%s (이슈 %s)"
                % ("확인 필요 상태를 미해결로 전환" if x.get("was_unclear") else "해결 보고를 무시",
                   x["file"], x["line"], x["id"]))
    for f in (review.get("findings") or []) + (review.get("duplicates") or []):
        if f.get("same_as_ignored"):
            log("same_as 무시: 지정한 이슈보다 심각함 — %s:%s (이슈 %s)"
                % (f["file"], f["line"], f["same_as_ignored"]))
    for f in review.get("findings") or []:
        if f.get("near_issue"):
            log("기존 이슈 근처의 새 지적: %s:%s (이슈 %s)"
                % (f["file"], f["line"], f["near_issue"]))
        if f.get("near_closed"):
            log("해결/면제된 이슈 근처의 새 지적: %s:%s (이슈 %s)"
                % (f["file"], f["line"], f["near_closed"]))


def _chunk_rules(repo: str, chunks: List[dict], cfg: dict) -> Dict[int, list]:
    """{chunk index: [(path, text)]} of the guideline files that apply; omitted ones are logged."""
    docs = rules.load_docs(repo)
    out: Dict[int, list] = {}
    for c in chunks:
        chosen, omitted = rules.select(docs, c["files"], cfg["rules_max_chars"])
        out[c["index"]] = chosen
        if omitted:
            log("생략된 지침: " + ", ".join(omitted))
    return out


def _review(args, env, cfg, t0, deadline, out_dir, repo, gh, head, title, description, scope) -> int:
    if scope["mode"] == "unchanged":
        log("새로 리뷰할 변경 없음 — 리뷰를 건너뜀")
        if gh and gh.report_mode:
            global POST_FAILED
            POST_FAILED = True
            try:
                publish_report.refresh(gh, env["AI_REVIEW_BOT_NAME"], head, scope["base"], scope["prev"])
            except GitHubError as e:
                log("리포트/상태 갱신 실패: %s" % e)
                return 1
            POST_FAILED = False
        return 0
    settle = scope["mode"] == "settle"  # a new waiver on a fully reviewed head: no model call
    mode_ko = {"full": "전체 리뷰", "incremental": "증분 리뷰", "settle": "면제 반영"}[scope["mode"]]
    log("리뷰 범위: %s (%s, 대상 파일 %d개)" % (mode_ko, scope["range"], len(scope["targets"])))
    os.makedirs(out_dir, exist_ok=True)
    chunks, skipped, truncated = build_chunks(scope["targets"], cfg)
    log("조각 %d개 · 생략 파일 %d개 · 잘린 파일 %d개" % (len(chunks), len(skipped), len(truncated)))
    if scope["weak_tracking"]:
        log(WEAK_MSG)
    previous = sc.settle_previous(scope) if settle else scope["previous"]
    recheck, left_out = assign_recheck(chunks, previous, scope["blobs"], cfg)
    for c in chunks:
        c["has_rechecks"] = bool(recheck.get(c["index"]))
    only = {t["path"] for t in scope["targets"] if t.get("recheck_only")}
    ledger, orphans = prompt_lists(previous, scope["closed"])
    _log_left_out(orphan_split(orphans)[1], left_out)
    results: List[dict] = []
    quality = {}
    if chunks:
        ctx = {"chunk_total": len(chunks), "mode": scope["mode"], "range": scope["range"],
               "pr_title": title, "pr_description": description, "previous": previous, "ledger": ledger, "orphans": orphans,
               "recheck": recheck,
               "added": scope["added"], "deleted": scope["deleted"],
               "deleted_files": scope["deleted_files"], "explore_budget": cfg["explore_budget"]}
        ctx["rules"] = _chunk_rules(repo, chunks, cfg)
        paths = {"repo": repo, "work": out_dir,
                 "agents_file": write_agents_file(AGENT_MD, out_dir),
                 "revision_hint": revision_hint(repo, scope["base"], head)}
        results, quality = review_chunks(chunks, ctx, scope, cfg, paths, env, head, deadline, run_all)
    review = merge(results, cfg, previous, scope["changed"],
                   scope["reviewable"] == 0 and not settle,
                   skipped=skipped, anchor=anchor_of(scope["blobs"]), truncated=truncated,
                   chunk_files={c["index"]: c["files"] for c in chunks},
                   closed=scope["closed"], shown=shown_lines(chunks, recheck),
                   recheck_only=only, left_out=left_out, cut=_cut_files(scope, chunks),
                   deleted_files=scope["deleted_files"])
    review["coverage"] = coverage.summarize(scope, chunks, results, review)
    if quality.get("enabled"):
        review["quality"] = {k: quality[k] for k in ("mode", "suppressed", "would_suppress") if k in quality}
    review["recheck_pending"] = _pending(review, pending_after(
        recheck, left_out, results, chunks, skipped, truncated, only))
    _log_cut(review, recheck)
    # Pending rechecks are unresolved coverage, even if every scheduled chunk finished.
    if review["recheck_pending"]:
        review["coverage"]["status"] = "PARTIAL"
    if review["coverage"]["status"] in ("PARTIAL", "FAILED"):
        review["approvable"] = False
        if review["event"] == "APPROVE":
            review["event"] = "COMMENT"
    review["waived_now"] = int((scope["prev"] or {}).get("waived_now") or 0)
    _log_matches(review)
    review["final_summary"] = final_summary.generate(review, scope["mode"], cfg, repo, out_dir, env, deadline)
    log("summary-audit " + json.dumps(dict(head=head, **review["final_summary"]), ensure_ascii=False))
    inline, body_only = split_inline(review["findings"],
                                     line_map(scope["pr_files"], "right_lines"))
    state = (sc.settle_state(head, review, scope) if settle
             else sc.next_state(head, review, scope, chunks, results))
    if cfg["publish_mode"] == "report":
        state["review_base"] = scope["base"]
    if cfg["publish_mode"] in ("compact", "report"):
        if chunks:
            state["review_evidence"] = {"sha": head, "text": coverage.brief(review["coverage"], review["final_summary"])}
        elif (scope.get("prev") or {}).get("review_evidence"):
            state["review_evidence"] = scope["prev"]["review_evidence"]
        # No inline posts: all new findings are in the canonical report.
        body_only = inline + body_only
        inline = []
    meta = {"model": env.get("AI_REVIEW_MODEL") or cfg["model"], "chunks": len(chunks),
            "duration_s": time.monotonic() - t0, "range": scope["range"], "mode": scope["mode"],
            "reviewed": review["coverage"]["complete_files"], "skipped": skipped,
            "head": head, "publish_mode": cfg["publish_mode"]}
    body = render_body(review, body_only, meta, state)
    fallback = render_body(review, inline + body_only, meta, state)
    comments = [{"path": f["file"], "line": f["line"], "side": "RIGHT",
                 "body": render_inline(f) + issue_marker(f["id"])} for f in inline]
    remaining = report.from_review(review)
    report.write_snapshot(out_dir, head, review["event"], remaining,
                          mode=scope["mode"], complete=review["complete"],
                          approvable=review["approvable"], chunk_summaries=review["summaries"],
                          coverage=review["coverage"], final_summary=review["final_summary"])
    log("검토 완전성: %s · 대상 파일 %d/%d · 완료 조각 %d/%d · 도구 오류 %d · 복구 미확인 %d" % (
        review["coverage"]["status"], len(review["coverage"]["complete_files"]),
        review["coverage"]["target_files"], review["coverage"]["complete_chunks"], len(chunks),
        review["coverage"]["tool_health"]["errors"], review["coverage"]["tool_health"]["unconfirmed"]))
    # GHES may not support artifact upload; retain the complete run-local evidence in logs too.
    log("coverage-audit " + json.dumps(dict(head=head, **review["coverage"]), ensure_ascii=False))
    log("판정: %s · 잔여 %d건 · 새 지적 %d건 (inline %d) · 미완료 조각 %d개" % (
        review["event"], len(remaining), len(review["findings"]), len(inline), len(review["incomplete"])))
    cu.append_step_summary(env, results)
    payload = {"event": review["event"], "body": body, "comments": comments}
    with open(os.path.join(out_dir, "review.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    if args.dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
        log("dry-run: 게시하지 않음")
        return 0
    POST_FAILED = True  # until the review is stored

    def posted() -> None:
        global LAST_POSTED, POST_FAILED
        LAST_POSTED, POST_FAILED = parse_state(body), False
    if gh.report_mode:
        try:
            result = publish_report.publish(gh, env["AI_REVIEW_BOT_NAME"], head, scope["base"],
                                            review["event"], body)
            log("리포트 갱신 완료: %s" % result.get("html_url"))
            posted()
            return 1 if review["failed_all"] else 0
        except GitHubError as e:
            log("리포트/상태 게시 실패: %s" % e)
            return 1
    if gh.compact_mode:
        # A report-mode ledger must not be overwritten by a display-only report
        # until the native vote and its ledger have actually been stored.
        migrating = bool((scope.get("prev") or {}).get("review_base"))
        if migrating:
            try:
                gh.assert_current(head, scope["base"])
            except GitHubError as e:
                log("리포트/상태 게시 실패: %s" % e)
                return 1
            rc = post(gh, env, head, review, body, [], body, posted)
            if rc or POST_FAILED:
                return rc or 1
            try:
                gh.assert_current(head, scope["base"])
                gh.upsert_report(env["AI_REVIEW_BOT_NAME"], body)
            except GitHubError as e:
                log("리포트 갱신 실패: %s" % e)
                return 1
            return 0
        try:
            gh.assert_current(head, scope["base"])
            result = gh.upsert_report(env["AI_REVIEW_BOT_NAME"], body)
            gh.assert_current(head, scope["base"])
        except GitHubError as e:
            log("리포트 갱신 실패: %s" % e)
            return 1
        # Keep the native vote and authoritative ledger (including dismissal/waiver
        # semantics). Only the small receipt accumulates, not the full report or inline threads.
        receipt = "AI 리뷰 판정: %s · [최신 리포트](%s)\n\n%s" % (
            review["event"], result.get("html_url") or "", state_marker(state))
        return post(gh, env, head, review, receipt, [], receipt, posted)
    return post(gh, env, head, review, body, comments, fallback, posted)


if __name__ == "__main__":
    sys.exit(main())

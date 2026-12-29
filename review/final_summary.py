"""Presentation-only PR synthesis. Never changes the already-computed review or ledger."""
from __future__ import annotations

import json
import os
import re
import sys
import time

from review import report
from review.claude_cmd import SessionKind, build_command, build_env, write_agents_file
from review.claude_runner import run_process
from review.config import KIT_DIR
from review.effort import select_effort
from review.stream_log import StreamLogger

MAX_CHECKS = 4
CHECK_CHARS = 180
# Separate budgets keep the final ledger visible even on an unusually large review.
NOTE_BUDGET = 36000
ISSUE_BUDGET = 12000
FILE_BUDGET = 5000
INTERNAL_LABEL = re.compile(r"(?i)(?<![A-Za-z0-9_])(?:c\d+|chunk\s+\d+|(?:조각|청크)\s*\d+)(?![A-Za-z0-9_])")


def normalize(obj):
    """Reject an invalid answer rather than slicing prose in the middle of a sentence."""
    if not isinstance(obj, dict) or "checks" not in obj or set(obj) - {"checks", "issue_summaries"}:
        return None
    rows = obj["checks"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_CHECKS:
        return None
    checks = []
    for row in rows:
        if (not isinstance(row, str) or not row.strip() or len(row) > CHECK_CHARS
                or "\n" in row or "\r" in row or INTERNAL_LABEL.search(row)
                or not re.search(r"[가-힣]", row)):
            return None
        text = " ".join(row.split())
        if text not in checks:
            checks.append(text)
    return checks


def _issue_summaries(rows, allowed):
    """An unknown, repeated or malformed ID cannot supply a different issue's text."""
    summaries, seen = {}, set()
    for row in rows if isinstance(rows, list) else ():
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or key not in allowed:
            continue
        if key in seen:
            summaries.pop(key, None)
            continue
        seen.add(key)
        if set(row) != {"id", "sentence"}:
            continue
        sentence = report.issue_sentence(row["sentence"])
        if sentence and not INTERNAL_LABEL.search(sentence):
            summaries[key] = sentence
    return summaries


def _extract(result, allowed=()):
    if not result or result.get("is_error") or result.get("subtype") != "success":
        return None
    obj = result.get("structured_output")
    checks = normalize(obj)
    if not checks:
        return None
    return {"checks": checks, "issue_summaries": _issue_summaries(obj.get("issue_summaries"), allowed)}


SUMMARY = SessionKind("pr-summary", os.path.join(KIT_DIR, "config", "final-summary-schema.json"),
                      _extract, "", "", "summary", False, lambda _: True,
                      lambda a, b: None, "final-summary", "agents-summary.json",
                      "explore_budget", "final_summary_timeout_s", "summary_effort")


def _bounded(rows, budget):
    """Preserve complete input records; disclose any omitted records, not truncated strings."""
    kept = []
    remaining = budget
    for row in rows:
        size = len(json.dumps(row, ensure_ascii=False)) + 2
        if size <= remaining:
            kept.append(row)
            remaining -= size
    return {"items": kept, "omitted": len(rows) - len(kept)}


def _issue_inputs(issues):
    """Fit identities first, then add complete evidence fields without slicing text."""
    rows = [{k: i.get(k) for k in ("id", "file", "line", "title", "status", "source", "side")
             if k != "side" or i.get("side")} for i in issues]
    selected = _bounded(rows, ISSUE_BUDGET)
    by_id = {i.get("id"): i for i in issues}
    remaining = ISSUE_BUDGET - sum(len(json.dumps(row, ensure_ascii=False)) + 2
                                   for row in selected["items"])
    for row in selected["items"]:
        issue = by_id[row["id"]]
        for key, field in (("detail", "detail"), ("note", "note"), ("previous_excerpt", "excerpt")):
            value = issue.get(field)
            if not value:
                continue
            cost = len(json.dumps({key: value}, ensure_ascii=False))
            if cost <= remaining:
                row[key] = value
                remaining -= cost
    return selected


def _data(review, mode):
    cov = review["coverage"]
    issues = report.from_review(review)
    data = {
        "mode": mode,
        "final_event": review["event"],
        "coverage": {"status": cov["status"], "target_files": cov["target_files"],
                     "completed_files": len(cov["complete_files"]),
                     "incomplete_files": _bounded(cov["incomplete_files"], FILE_BUDGET)},
        "final_issue_counts": report.counts(issues),
        "final_issues": _issue_inputs(issues),
        # These notes are not authoritative findings. The final issue list above
        # is from the post-quality-gate, deduplicated ledger.
        "review_notes": _bounded([{"status": n["status"], "summary": n["summary"],
                                   "limitation": n["limitation"]}
                                  for n in cov["notes"] if n["summary"]], NOTE_BUDGET),
    }
    return data


def build_prompt(data):
    return "확정된 리뷰 결과 (데이터):\n" + json.dumps(data, ensure_ascii=False)


def generate(review, mode, cfg, repo, out_dir, env, deadline):
    """One bounded, isolated call, no exploration or retries. Return an audit record."""
    if not any(n["summary"] for n in review["coverage"]["notes"]):
        return {"status": "no_notes", "checks": []}
    if not cfg["final_summary_timeout_s"]:
        return {"status": "disabled", "checks": []}
    # No reservation from the reviewer/quality gate, and never exceed its deadline.
    end = min(time.monotonic() + cfg["final_summary_timeout_s"], deadline - 5)
    if end - time.monotonic() < 0.5:
        return {"status": "deadline", "checks": []}
    try:
        data = _data(review, mode)
        if not data["review_notes"]["items"]:
            return {"status": "no_notes", "checks": []}
        prompt = build_prompt(data)
        agents = write_agents_file(os.path.join(KIT_DIR, "agent", "pr-summary.md"), out_dir, SUMMARY)
        root = os.path.join(out_dir, SUMMARY.work_dir)
        state, conf = os.path.join(root, "state"), os.path.join(root, "config")
        for directory in (state, conf):
            os.makedirs(directory, exist_ok=True)
        local_cfg = dict(cfg, explore_budget=0, max_turns=3)
        effort = select_effort(cfg, "summary_effort", {})
        child = build_env(local_cfg, repo, state, conf, env, effort=effort)
        cmd = build_command(local_cfg, agents, kind=SUMMARY, allow_explore=False)
        logger = StreamLogger("summary", out=sys.stdout)
        info = {}
        limit = end - time.monotonic()
        if limit < 0.5:
            return {"status": "deadline", "checks": []}
        logger.start("PR 종합 요약 · effort=%s" % effort)
        status = run_process(cmd, child, repo, prompt, limit, logger,
                             os.path.join(root, "stream.jsonl"), info)
        logger.finish(status)
        stats = logger.stats()
        if status != "exited":
            return {"status": status, "checks": []}
        if info.get("rc") != 0 or info.get("stream_parse_error"):
            return {"status": "failed", "checks": []}
        allowed = {i["id"] for i in data["final_issues"]["items"]}
        out = _extract(stats.get("result"), allowed)
        return dict(out, status="ok") if out else {"status": "invalid_output", "checks": []}
    except Exception as exc:
        # Display-only enrichment must never prevent publication of the real result.
        return {"status": "failed", "checks": [], "error": type(exc).__name__}

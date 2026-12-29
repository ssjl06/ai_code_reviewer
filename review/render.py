"""Render the PR review: Korean body, inline comments, state marker, step summary."""
from __future__ import annotations

import json
import re

from review.ledger import SEV_RANK
from review import coverage, report

MARKER = "ai-review-state"
MAX_BODY = 60000
_OPEN = "<!-- " + MARKER + " "
_HEADS = {"APPROVE": "✅ 승인", "REQUEST_CHANGES": "❌ 변경 요청", "COMMENT": "💬 코멘트"}
_SEVS = ["critical", "major", "minor", "info"]
_CUT = "\n\n(본문 길이 제한으로 일부 생략)"
FOLDED_MAX = 20     # entries of the folded section
FOLDED_DETAIL = 200  # characters of detail shown per entry
_PREV_HEAD = "### 이전 지적 처리 현황"
_FOLDED_HEAD = "### 기존 이슈에 합쳐진 지적"
_LATE_HEADS = ("### 리뷰 범위",)
_SEV_KO = {"critical": "치명", "major": "중대", "minor": "경미", "info": "참고"}
_CAT_KO = {"bug": "버그", "security": "보안", "concurrency": "동시성", "memory": "메모리",
           "performance": "성능", "api-misuse": "API 오용", "maintainability": "유지보수",
           "docs": "문서"}
# chunk termination codes (claude_runner: "<main cause>" or "<main cause> → <fallback outcome>")
_CAUSES = {"timeout": "시간 초과", "deadline": "전체 시간 한도 도달", "max_turns": "턴 한도 도달",
           "budget": "탐색 예산 소진(가드 중단)", "time": "탐색 시간 소진(가드 중단)",
           "denied": "거부된 호출 반복(가드 중단)",
           "diff not reviewed": "변경 줄을 읽고 판단하지 못함",
           "diff_reviewed missing": "diff_reviewed 필드 누락 또는 불리언 아님",
           "no structured output": "구조화 출력 없음",
           "invalid output": "출력 형식 오류",
           "essential context missing": "중요한 코드 근거 미확인",
           "tool evidence unconfirmed": "탐색 도구 실패 복구 또는 결과 수신 미확인",
           "stream parse error": "리뷰 스트림 처리 오류"}


def severity_label(sev) -> str:
    """Korean display label; internal values, schema and state stay English."""
    return _SEV_KO.get(sev, str(sev))


def category_label(cat) -> str:
    return _CAT_KO.get(cat, str(cat))


def state_marker(state: dict) -> str:
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    return "<!-- %s %s -->" % (MARKER, raw.replace("--", "\\u002d\\u002d"))


def parse_state(body):
    if not body:
        return None
    i = body.rfind(_OPEN)  # the real marker is the footer, always last
    if i < 0:
        return None
    j = body.find(" -->", i)
    if j < 0:
        return None
    try:
        state = json.loads(body[i + len(_OPEN):j])
    except ValueError:
        return None
    return state if isinstance(state, dict) else None


_ISSUE_TAIL = re.compile(r"<!-- ai-review-issue ([0-9A-Za-z_-]+) -->\Z")
_REPLY_TAIL = re.compile(r"<!-- ai-review-reply (\{[^{}]*\}) -->\Z")
MENTION_KEY = re.compile(r"[irv]:\d+\Z")  # also used by validate


def issue_marker(issue_id: str) -> str:
    """Hidden tail of an inline comment: which ledger issue the comment belongs to."""
    return "\n\n<!-- ai-review-issue %s -->" % issue_id


def parse_issue_marker(body):
    """The issue id of a marker at the very end of `body`, else None."""
    m = _ISSUE_TAIL.search(body.rstrip()) if isinstance(body, str) else None
    return m.group(1) if m else None


def reply_marker(key: str) -> str:
    """Hidden tail of a reply: the mention key it answers."""
    return "<!-- ai-review-reply %s -->" % json.dumps({"c": key}, separators=(",", ":"))


def parse_reply(body):
    """The mention key of a reply marker at the very end of `body`, else None."""
    m = _REPLY_TAIL.search(body.rstrip()) if isinstance(body, str) else None
    if not m:
        return None
    try:
        raw = json.loads(m.group(1))
    except ValueError:
        return None
    key = raw.get("c") if isinstance(raw, dict) else None
    return key if isinstance(key, str) and MENTION_KEY.match(key) else None


def _safe(text: str) -> str:
    """Neutralize HTML comment delimiters in LLM-controlled text."""
    return text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def render_inline(f: dict) -> str:
    head = "**[%s · 확신 %s · %s]** %s" % (severity_label(f["severity"]), f["confidence"],
                                          category_label(f["category"]), f["title"])
    if f.get("needs_check"):
        head += " ⚠️ 확인 필요"
    out = head + "\n\n"
    if f.get("near_closed"):
        out += "(해결/면제된 이슈 %s 근처의 새 지적)\n\n" % f["near_closed"]
    out += f["detail"]
    if f.get("suggestion"):
        out += "\n\n**제안**\n" + f["suggestion"]
    return _safe(out)


def _paths(paths) -> str:
    return ", ".join("`%s`" % p for p in paths)


def _reason(review: dict) -> str:
    if review["event"] == "REQUEST_CHANGES":
        prev = [p for p in review.get("previous", [])
                if p.get("blocking") and p.get("status") == "open"]
        blocking = [f for f in review["findings"] if f.get("blocking")] + prev
        cnt = {s: sum(1 for f in blocking if f["severity"] == s) for s in _SEVS}
        breakdown = ", ".join("%s %d" % (severity_label(s), cnt[s])
                              for s in _SEVS if s in ("critical", "major") or cnt[s])
        text = "머지 차단 %d건 (%s)" % (len(blocking), breakdown)
        return text + (" · 이전 미해결 %d건 포함" % len(prev) if prev else "")
    if review.get("failed_all"):
        return "AI 리뷰 실패"
    if review.get("no_targets"):
        return "리뷰 대상 변경 없음"
    if review.get("unclear_blocking"):
        return "이전 차단 지적 확인 필요"
    if review.get("incomplete"):
        return "검토하지 못한 변경 범위 있음"
    if review.get("recheck_pending"):
        return "기존 이슈 재검토 미완료"
    # only the gaps that count (`aggregate.merge`): a recheck-only file does not
    gaps = review.get("gaps")
    if any(gaps is None or p in gaps for p in review.get("skipped") or ()):
        return "리뷰 범위 제한으로 생략된 파일 있음"
    if any(gaps is None or p in gaps for p in review.get("truncated") or ()):
        return "리뷰 범위 제한으로 일부 변경 생략"
    if review.get("cut"):
        return "줄이 너무 길어 일부만 검토한 파일: " + _paths(review["cut"])
    if (review.get("coverage") or {}).get("status") in ("PARTIAL", "FAILED"):
        return "검토 수행 상태 불완전"
    return "차단 사유 없음"


def remaining_summary(issues: list) -> str:
    c = report.counts(issues)
    rows = ["**현재 알려진 잔여 이슈: %d건** (이번 신규 %d · 기존 미해결 %d · 기존 확인 필요 %d)" %
            (c["remaining"], c["new"], c["previous_open"], c["previous_unclear"]),
            "", "| 심각도 | 잔여 전체 | 이번 신규 | 기존 미해결 | 기존 확인 필요 |",
            "|---|---|---|---|---|"]
    severities = _SEVS + ([None] if any(i.get("severity") not in _SEVS for i in issues) else [])
    for sev in severities:
        group = [i for i in issues if (i.get("severity") == sev if sev else i.get("severity") not in _SEVS)]
        n = report.counts(group)
        rows.append("| %s | %d | %d | %d | %d |" %
                    (severity_label(sev) if sev else "미분류", n["remaining"], n["new"],
                     n["previous_open"], n["previous_unclear"]))
    if not issues:
        rows.append("\n현재 장부에 남은 이슈 없음 (검토 범위 및 판정 근거 참조).")
    return "\n".join(rows)


_ACTIVE_HEAD = "### 현재 잔여 이슈 목록"


def _location(i: dict) -> str:
    path = i.get("file", "")
    if i.get("side") == "FILE":
        return path + " (파일 삭제)"
    return "%s:%s%s" % (path, i.get("line", "?"), " (삭제 전)" if i.get("side") == "LEFT" else "")


def remaining_list(issues: list, budget=None, summaries=None) -> str:
    """Display one sentence per issue, or its title. Raw excerpts are for rechecks only."""
    if not issues:
        return ""
    rows = []
    for i in issues:
        state = "신규" if i["source"] == "new" else (
            "기존 확인 필요" if i["status"] == "unclear" else "기존 미해결")
        flag = (" · 차단 여부 재확인" if i["status"] == "unclear" else " · 차단") if i.get("blocking") else ""
        if i.get("needs_check"):
            flag += " · 확인 필요"
        key = i.get("id", "-")
        sentence = (summaries or {}).get(key) if summaries is not None else i.get("display_summary")
        title = " ".join((i.get("title") or "").split())
        text = report.issue_sentence(sentence) or (title if 0 < len(title) <= 180 else "(제목 생략)")
        row = "- [%s · %s%s] `%s` `%s` %s" % (
            severity_label(i.get("severity") or "미분류"), state, flag, key,
            _location(i), text)
        rows.append(_safe(row))
    result = _ACTIVE_HEAD
    for n, row in enumerate(rows):
        suffix = "\n외 %d건 (전체 목록: 실행 결과 open-issues.json)" % (len(rows) - n)
        tail = ("\n외 %d건 (전체 목록: 실행 결과 open-issues.json)" %
                (len(rows) - n - 1)) if n + 1 < len(rows) else ""
        if budget is not None and len(result) + len(row) + len(tail) + 1 > budget:
            return result + suffix if len(result) + len(suffix) <= budget else suffix.strip()
        result += "\n" + row
    return result


def _head(review: dict) -> str:
    head = "## 🤖 AI Code Review — %s\n**판정 근거:** %s\n\n%s" % (
        _HEADS[review["event"]], _reason(review), remaining_summary(report.from_review(review)))
    if (review.get("incomplete") or review.get("gaps") or review.get("cut")
            or review.get("failed_all")):
        head += "\n\n⚠️ 이번 검토에 미완료 또는 생략 범위가 있어 추가 이슈가 남아 있을 수 있습니다."
    return head


def _cause_label(error: str) -> str:
    """Korean label for a runner error code; unknown text passes through."""
    main, sep, fb = error.partition(" → ")
    if not sep:
        return _CAUSES.get(main, main)
    step = "결론 단계 생략" if fb == "deadline" else "결론 단계 실패"
    return "%s → %s (%s)" % (_CAUSES.get(main, main), step, _CAUSES.get(fb, fb))


def _folded_section(folded: list, shown: int = FOLDED_MAX) -> str:
    """The folded findings, most severe first: `shown` entries (at most FOLDED_MAX, at least
    one) and a line for the rest."""
    ordered = sorted(folded, key=lambda f: (SEV_RANK.get(f.get("severity"), len(SEV_RANK)),
                                            -f.get("confidence", 0), f["file"], f["line"]))
    shown = max(1, min(shown, FOLDED_MAX))
    lines = []
    for f in ordered[:shown]:
        dup = f["dup_of"]
        where = dup if dup.startswith("이번 실행") else "이슈 " + dup
        detail = " ".join((f.get("detail") or "").split())[:FOLDED_DETAIL]
        lines.append("- `%s` %s %s → %s: %s" % (_location(f),
                                                  severity_label(f.get("severity")),
                                                  f.get("title") or "(제목 생략)", where, detail))
    if len(ordered) > shown:
        lines.append("외 %d건 (로그 참조)" % (len(ordered) - shown))
    return "%s (%d건)\n%s" % (_FOLDED_HEAD, len(ordered), "\n".join(lines))


def _sections(review: dict, body_only: list, meta: dict, state: dict = None,
              short_prev: bool = False, folded_shown: int = FOLDED_MAX) -> list:
    secs = []
    prev = review.get("previous") or []
    if prev:
        n = report.counts(report.from_review(dict(findings=[], previous=prev)))
        resolved = [p for p in prev if p.get("status") == "resolved"]
        lines = ["해결 %d건 · 미해결 %d건 · 확인 필요 %d건" %
                 (len(resolved), n["previous_open"], n["previous_unclear"])]
        if short_prev and resolved:
            lines.append("외 %d건 (해결 목록 생략)" % len(resolved))
        elif not short_prev:
            lines += ["- ✅ 해결 `%s` %s%s" % (_location(p),
                       p.get("title") or "(제목 생략)", " — " + p["note"] if p.get("note") else "")
                      for p in resolved]
        secs.append(_PREV_HEAD + "\n" + "\n".join(lines))
    if review.get("waived_now"):
        secs.append("면제 %d건" % review["waived_now"])
    plain = [d for d in review.get("duplicates") or [] if not d.get("folded")]
    if plain:
        secs.append("기존 이슈와 중복되어 생략 %d건" % len(plain))
    if review.get("folded"):
        secs.append(_folded_section(review["folded"], folded_shown))
    if (state or {}).get("dropped_closed"):
        secs.append("오래된 종료 이슈 기록 %d건 삭제" % state["dropped_closed"])
    check = [f for f in review["findings"] if f.get("needs_check")]
    if check:
        secs.append("### 확인 필요 (confidence < %d)\n" % review.get("block_confidence", 80) + "\n".join(
            "- `%s` %s%s" % (_location(f), f["title"],
                                " (이슈 %s 근처)" % f["near_closed"] if f.get("near_closed") else "")
            for f in check))
    if body_only:
        heading = "### 이번 신규 지적 (상세)" if meta.get("publish_mode") in ("report", "compact") else "### inline으로 달 수 없는 지적"
        secs.append(heading + "\n" + "\n\n".join(
            "`%s`\n%s" % (_location(f), render_inline(f)) for f in body_only))
    quality = review.get("quality") or {}
    if quality.get("suppressed"):
        secs.append("근거 검증으로 새 지적 후보 %d건 제외 (실행 로그 quality-audit 및 quality.json에 기록)" % quality["suppressed"])
    scope = "리뷰 %d files · 생략 %d files" % (len(meta.get("reviewed", [])), len(meta.get("skipped", [])))
    if meta.get("skipped"):
        scope += " (%s)" % ", ".join("`%s`" % p for p in meta["skipped"])
    if review.get("truncated"):
        scope += " · 잘림 %d files (%s)" % (len(review["truncated"]), ", ".join(
            "`%s`" % p for p in review["truncated"]))
    if review.get("cut"):
        scope += " · 줄 잘림 %d files (%s)" % (len(review["cut"]), _paths(review["cut"]))
    secs.append("### 리뷰 범위\n" + scope)
    return secs


def _summary_section(review):
    summary = review.get("final_summary") or {}
    checks = summary.get("checks") or []
    sections = []
    if summary.get("status") == "ok" and checks:
        sections.append("### 주요 검토 내용 (모델 보고)\n" + "\n".join("- " + s for s in checks))
    elif summary.get("status") in ("failed", "invalid_output", "timeout", "deadline"):
        sections.append("주요 검토 내용의 종합 요약을 생성하지 못했습니다. 판정과 잔여 이슈는 실제 검토 결과를 따릅니다.")
    # Do not lose a model-reported limitation just because it was not a hard
    # coverage failure. Deduplicate and show whole notes with no execution IDs.
    notes = dict.fromkeys(" ".join(n["limitation"].split())
                          for n in (review.get("coverage") or {}).get("notes", [])
                          if n.get("limitation") and n["limitation"].strip())
    if notes:
        shown = [n for n in notes if len(n) <= 180 and not re.search(
            r"(?i)\b(?:c\d+|chunk\s+\d+)\b|(?:조각|청크)\s*\d+", n)][:3]
        rows = ["### 검토 유의 사항 (모델 보고)"] + ["- " + n for n in shown]
        if len(shown) < len(notes):
            rows.append("추가 유의 사항 %d건 (실행 로그 coverage-audit 참조)" % (len(notes) - len(shown)))
        sections.append("\n".join(rows))
    return "\n\n".join(sections)


def _incomplete_files(cov):
    """Expose affected files, not the runner's execution partition or raw errors."""
    files = cov.get("incomplete_files") or []
    if not files:
        return ""
    rows = ["**검토 미완료 파일: %d개**" % len(files)]
    for path in files[:8]:
        # Use known codes only; arbitrary subprocess errors belong in the audit.
        causes = cov.get("file_errors", {}).get(path, [])
        labels = sorted({_CAUSES.get(c.partition(" → ")[0], "검토 미완료") for c in causes})
        suffix = " — " + ", ".join(labels) if labels else ""
        rows.append("- `%s`%s" % (path, suffix))
    if len(files) > 8:
        rows.append("외 %d개 파일 (실행 로그 coverage-audit 참조)" % (len(files) - 8))
    return "\n".join(rows)


def render_body(review: dict, body_only: list, meta: dict, state: dict) -> str:
    mins, secs = divmod(int(round(meta["duration_s"])), 60)
    footer = "<sub>%s · %dm%02ds · %s</sub>\n%s" % (
        meta["model"], mins, secs, meta["range"], state_marker(state))

    issues = report.from_review(review)
    head = _safe(_head(review))
    if meta.get("publish_mode") == "report":
        head += "\n\nAI 판정은 별도 Commit Status로 게시합니다. GitHub의 사람 승인 및 CI 검사를 대체하지 않습니다."
    cov = review.get("coverage")
    if cov:
        head += ("\n\n**검토 수행 상태: %s** · 대상 파일 %d/%d"
                 "\n\nCommit: `%s` · 정적 코드 검토만 수행 (빌드/테스트 결과와 별도)"
                 % (cov["status"], len(cov["complete_files"]), cov["target_files"],
                    meta.get("head", state.get("sha", ""))))
        incomplete = _incomplete_files(cov)
        if incomplete:
            head += "\n\n" + _safe(incomplete)
        if review.get("recheck_pending"):
            head += "\n\n기존 이슈 %d건의 재검토가 아직 완료되지 않았습니다." % len(review["recheck_pending"])
    evidence = state.get("review_evidence")
    if evidence and cov and not cov["chunks"]:
        head += _safe("\n\n**이전 자동 검토 (Commit %s · 모델 보고 포함)**\n%s" %
                      (evidence["sha"], coverage.public_brief(evidence["text"])))
    summary = _safe(_summary_section(review))
    summaries = (review.get("final_summary") or {}).get("issue_summaries", {})
    if cov and not cov.get("chunks"):
        summaries = None  # A waiver-only update can reuse the stored sentences.
    active = remaining_list(issues, summaries=summaries)

    def build(**kw):
        return [_safe(p) for p in _sections(review, body_only, meta, state, **kw)]

    def join(parts):
        return "\n\n".join([p for p in parts if p] + [footer])

    parts = build()
    full = join([head, summary, active] + parts)
    if len(full) <= MAX_BODY:
        return full
    parts = build(short_prev=True)
    full = join([head, summary, active] + parts)
    if len(full) <= MAX_BODY:
        return full

    budget = MAX_BODY - len(footer) - len(_CUT) - 2
    if budget <= 0:  # a marker alone is too big: caller handles posting failure
        return footer
    if len(head) > budget:  # pathological marker, outside the normal 40k target
        return head[:budget] + _CUT + "\n\n" + footer
    kept = [head]
    def room():
        return budget - sum(len(p) + 2 for p in kept)

    folded = review.get("folded") or []
    minimum = _safe(_folded_section(folded, 1)) if folded else ""
    reserve = len(minimum) + 2 if minimum else 0
    if active:
        limit = max(0, room() - reserve)
        compact = remaining_list(issues, limit, summaries)
        if len(compact) <= room():
            kept.append(compact)
    if summary and len(summary) + 2 <= room() - reserve:
        kept.insert(1, summary)
    early = [p for p in parts if not p.startswith((_FOLDED_HEAD,) + _LATE_HEADS)]
    late = [p for p in parts if p.startswith(_LATE_HEADS)]
    for p in early:
        r = room() - reserve
        if len(p) <= r:
            kept.append(p)
        elif r > 100:
            kept.append(p[:r])
    if folded:
        for n in range(FOLDED_MAX, 0, -1):
            part = _safe(_folded_section(folded, n))
            if len(part) <= room():
                kept.append(part)
                break
    for p in late:
        r = room()
        if len(p) <= r:
            kept.append(p)
        elif r > 100:
            kept.append(p[:r])
    return "\n\n".join(kept) + _CUT + "\n\n" + footer


def _cell(text) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def render_step_summary(results: list) -> str:
    rows = ["| chunk | status | turns | wall | LLM | tools | tool calls | denied | tokens in/out |",
            "|---|---|---|---|---|---|---|---|---|"]
    for r in sorted(results, key=lambda x: x["index"]):
        s = r.get("stats") or {}
        status = r["status"] + (" (%s)" % _cell(r["error"]) if r.get("error") else "")
        rows.append("| %d | %s | %s | %.1fs | %.1fs | %.1fs | %s | %s | %s/%s |" % (
            r["index"] + 1, status, s.get("turns", 0), s.get("wall_s", 0), s.get("llm_s", 0),
            s.get("tool_s", 0), s.get("tool_calls", 0), s.get("denied", 0),
            s.get("in_tokens", 0), s.get("out_tokens", 0)))
    return "\n".join(rows) + "\n"

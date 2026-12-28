#!/usr/bin/env python3
"""Fake `claude -p`: fake_claude.py [--scenario S] [--resume-scenario S] [--log F] <claude argv...>"""
import json
import os
import re
import subprocess
import sys
import time

OUT = {"summary": "s", "findings": [{"file": "a.c", "line": 1, "severity": "major",
                                     "confidence": 90, "category": "bug", "title": "t",
                                     "detail": "d"}],
       "previous_findings": [], "incomplete_reason": None, "diff_reviewed": True}
BAD_FINDING = {"line": "x", "severity": "major", "confidence": 90, "title": "no file"}

BLOCKING = {"file": "src/k.cu", "line": 2, "severity": "major", "confidence": 85,
            "category": "memory", "title": "배열 범위를 벗어난 접근",
            "detail": "p[1]은 길이 1 버퍼에서 범위를 벗어난다."}

EN_FINDING = {"file": "src/k.cu", "line": 2, "severity": "major", "confidence": 85,
              "category": "memory", "title": "Out-of-bounds read",
              "detail": "`p[1]` reads past the end of a one-element buffer.",
              "suggestion": "Check the length before indexing."}
ENGLISH = {"summary": "Found one out-of-bounds read in the kernel.", "findings": [EN_FINDING],
           "previous_findings": [], "incomplete_reason": None, "diff_reviewed": True}
KO_FINDING = dict(EN_FINDING, title="범위를 벗어난 읽기",
                  detail="`p[1]`은 길이 1 버퍼의 끝을 넘어 읽는다.",
                  suggestion="인덱싱 전에 길이를 확인한다.")
KOREAN = dict(ENGLISH, summary="커널에서 범위를 벗어난 읽기 1건을 찾았다.", findings=[KO_FINDING])
KOREAN_MOVED = dict(KOREAN, findings=[dict(KO_FINDING, line=3)])
KOREAN_ASK = "서술 필드만 한국어로"  # marker phrase of review.prompt.KOREAN_PROMPT


MENTION = {"reply": "확인했습니다. 이 이슈는 철회해도 됩니다.",
           "verdicts": [{"id": "a1", "withdraw": True, "reason": "호출부에서 길이를 검사한다"}],
           "new_issues": [], "guideline": None, "wants": None}
MENTION_EN = dict(MENTION, reply="Checked. This issue can be withdrawn.",
                  verdicts=[{"id": "a1", "withdraw": True, "reason": "The caller checks the length"}])
MENTION_ASK = "reply, reason"  # marker phrase of review.prompt.MENTION_KOREAN


def scenario_output(scn, stdin):
    if scn == "blocking":
        return {"summary": "차단 1건", "findings": [BLOCKING], "previous_findings": [],
                "incomplete_reason": None, "diff_reviewed": True}
    ids = re.findall(r'"id": "([^"]+)"', stdin)  # previous findings JSON in the prompt
    return {"summary": "해결 확인", "findings": [],
            "previous_findings": [{"id": i, "status": "resolved"} for i in ids],
            "incomplete_reason": None, "diff_reviewed": True}


def scripted_output(stdin, log):
    """Scenario "script": `script.json` next to the call log holds a JSON list of rules `{"when": substring or
    null, "findings": [...], "resolve": [ids], "resolve_rechecked": bool}`. The first rule whose
    `when` occurs in the prompt answers; a prompt no rule matches gets an empty answer. A rule with
    `"unreviewed": true` answers `diff_reviewed: false`, which makes the chunk `partial`."""
    with open(os.path.join(os.path.dirname(log), "script.json"), encoding="utf-8") as f:
        rules = json.load(f)
    rule = next((r for r in rules if not r.get("when") or r["when"] in stdin), {})
    ids = list(rule.get("resolve", []))
    if rule.get("resolve_rechecked"):  # the ids of the recheck sections of the prompt
        ids += re.findall(r"^이슈 (\w+), ", stdin, re.M)
    return {"summary": "s", "findings": rule.get("findings", []),
            "previous_findings": [{"id": i, "status": "resolved"} for i in ids],
            "incomplete_reason": None, "diff_reviewed": not rule.get("unreviewed")}


def _silent():
    return {"summary": "s", "findings": [], "previous_findings": [], "incomplete_reason": None,
            "diff_reviewed": True}


def mention_script(argv, stdin, log):
    """Scenario "mscript": `mention.json` next to the call log holds `{"review": review output
    or null, "mention": [rules]}`. A review session answers `review` (null: no findings). A
    mention session answers the first rule whose `when` (substring or null) occurs in the
    prompt: `out` (null: no structured output), after `sleep` seconds; `withdraw_all` adds a
    `withdraw: true` verdict for every 8-hex id in the prompt."""
    with open(os.path.join(os.path.dirname(log), "mention.json"), encoding="utf-8") as f:
        spec = json.load(f)
    if "pr-mention" not in argv:
        return spec.get("review") or _silent()
    rule = next((r for r in spec.get("mention") or []
                 if not r.get("when") or r["when"] in stdin), {})
    if rule.get("sleep"):
        time.sleep(rule["sleep"])
    out = rule.get("out")
    if out is not None and rule.get("withdraw_all"):
        ids = dict.fromkeys(re.findall(r"(?<![0-9a-f])[0-9a-f]{8}(?![0-9a-f])", stdin))
        out = dict(out, verdicts=[{"id": i, "withdraw": True, "reason": "철회"} for i in ids])
    return out


def quality_output(argv, stdin, scenario):
    agent = argv[argv.index("--agent") + 1]
    if agent == "pr-context":
        return {"summary": "호출부에서 입력을 검증하는 리팩터링과 다른 결함이 섞여 있다.",
                "change_type": "mixed", "relationships": ["caller.cu -> k.cu"],
                "uncertainties": []}
    if agent == "pr-verify":
        if scenario == "quality_failed":
            return None
        rows = json.loads(stdin.split("검증 대상 (데이터):\n", 1)[1])
        out = []
        for item in rows:
            if item["file"] == "src/k.cu":
                quote = "if (n < 2) return 0;" if scenario != "quality_forged" else "if (n < 99) return 0;"
                out.append({"id": item["id"], "level": "refuted",
                            "reason": "호출부의 길이 사전 조건이 위반되지 않는다.",
                            "evidence": [{"file": "src/caller.cu", "line": 2, "quote": quote}]})
            elif item["file"] == "src/u.cu":
                out.append({"id": item["id"], "level": "speculative",
                            "reason": "변경된 변수의 이름은 실제 오동작을 만들지 않는다.", "evidence": []})
            else:
                out.append({"id": item["id"], "level": "confirmed",
                            "reason": "null 포인터 역참조가 실제로 실행된다.", "evidence": []})
        return {"decisions": out}
    findings = []
    if "diff --git a/src/k.cu b/src/k.cu" in stdin:
        findings.append(BLOCKING)
    if "diff --git a/src/u.cu b/src/u.cu" in stdin:
        findings.append({"file": "src/u.cu", "line": 1, "severity": "minor", "confidence": 99,
                         "category": "maintainability", "title": "변수 이름 개선", "detail": "이름 개선 권장."})
    if "diff --git a/src/bug.cu b/src/bug.cu" in stdin:
        findings.append({"file": "src/bug.cu", "line": 2, "severity": "critical", "confidence": 99,
                         "category": "memory", "title": "null 포인터 역참조", "detail": "nullptr 역참조."})
    return {"summary": "새 지적 %d건" % len(findings), "findings": findings,
            "previous_findings": [], "incomplete_reason": None, "diff_reviewed": True}


def emit(ev):
    print(json.dumps(ev), flush=True)


def result(sid, subtype="success", **extra):
    ev = {"type": "result", "subtype": subtype, "is_error": subtype != "success", "num_turns": 2,
          "duration_ms": 10, "duration_api_ms": 5, "session_id": sid}
    ev.update(extra)
    emit(ev)


def budget_stop(sid, answer=False):
    """Call Read through the real guard hook until it stops the session, like claude would."""
    guard = os.path.join(os.environ["AI_REVIEW_KIT"], "review", "hooks", "guard.py")
    path = os.path.join(os.environ["AI_REVIEW_REPO_ROOT"], "a.c")
    denied = 0
    for n in range(1, 100):
        tid = "tu-%d" % n
        emit({"type": "assistant", "session_id": sid, "message": {"id": "m%d" % n, "content": [
            {"type": "tool_use", "id": tid, "name": "Read", "input": {"file_path": path}}]}})
        ev = {"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": path}}
        out = subprocess.run(["python3", "-I", guard], input=json.dumps(ev), text=True,
                             capture_output=True, env=os.environ).stdout
        hook = json.loads(out) if out.strip() else {}
        reason = (hook.get("hookSpecificOutput") or {}).get("permissionDecisionReason")
        emit({"type": "user", "session_id": sid, "message": {"content": [
            {"type": "tool_result", "tool_use_id": tid, "is_error": bool(reason),
             "content": "PreToolUse:Read hook error: %s" % reason if reason else "x"}]}})
        if hook.get("continue") is False:  # observed claude 2.1.x: success, empty result
            return result(sid, result="", terminal_reason="hook_stopped")
        if reason:
            denied += 1
            if denied == 3:
                # Parallel over-budget requests return errors; the model still gets a turn.
                return result(sid, structured_output=OUT) if answer else result(sid, "error_max_turns")


def main():
    argv = sys.argv[1:]
    opts = {"--scenario": "ok", "--resume-scenario": "ok", "--log": None}
    while argv and argv[0] in opts:
        opts[argv[0]] = argv[1]
        argv = argv[2:]
    stdin = sys.stdin.read()
    if opts["--log"]:
        with open(opts["--log"], "a", encoding="utf-8") as f:
            f.write(json.dumps({"argv": argv, "stdin": stdin,
                                "stop_at": os.environ.get("AI_REVIEW_STOP_AT"),
                                "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
                                "effort": os.environ.get("CLAUDE_CODE_EFFORT_LEVEL"),
                                "env_keys": sorted(os.environ)}) + "\n")
    scn = opts["--resume-scenario"] if "--resume" in argv else opts["--scenario"]
    sid = argv[argv.index("--resume") + 1] if "--resume" in argv else "sess-fake"
    if "pr-summary" in argv:
        # The summary is a different, presentation-only structured response.
        if scn == "summary_crash":
            sys.exit(2)
        if scn == "summary_invalid":
            result(sid, structured_output={"checks": ["조각 1의 결과"]})
        elif scn == "summary_hang":
            time.sleep(60)
        else:
            data = json.loads(stdin.split("\n", 1)[1])
            summaries = [{"id": i["id"], "sentence": "길이가 1인 버퍼에서 두 번째 원소를 읽습니다."}
                         for i in data["final_issues"]["items"] if i["file"] == "src/k.cu"]
            result(sid, structured_output={"checks": ["커널 호출 관계와 배열 접근을 확인했다.",
                                                      "변경 사항의 사용처를 검토했다."],
                                           "issue_summaries": summaries})
        return
    if "pr-verify" in argv and scn not in ("quality", "quality_failed", "quality_forged"):
        # Unrelated review fixtures keep their original findings. The verifier has
        # its own schema and should not consume the primary review's scripted reply.
        result(sid, structured_output={"decisions": []})
        return
    if scn == "crash":
        print("boom: crashed", file=sys.stderr)
        sys.exit(2)
    emit({"type": "system", "subtype": "init", "session_id": sid, "model": "fake"})
    if scn == "hang":
        time.sleep(60)
    elif scn == "ok":
        result(sid, structured_output=OUT)
    elif scn in ("tool_unconfirmed", "tool_recovered", "tool_invalid", "tool_error_resume",
                "tool_typo", "tool_alternative", "tool_unrelated", "tool_forged_recovery",
                "tool_alternative_resume"):
        def tool(tid, inp, error, name="Read"):
            emit({"type": "assistant", "session_id": sid, "message": {"id": tid, "content": [
                {"type": "tool_use", "id": tid, "name": name, "input": inp}]}})
            emit({"type": "user", "session_id": sid, "message": {"content": [
                {"type": "tool_result", "tool_use_id": tid, "is_error": bool(error),
                 "content": error or "ok"}]}})
        inp = {"file_path": "" if scn == "tool_invalid" else "src/kk.cu" if scn == "tool_typo" else "src/k.cu"}
        tool("t1", inp, "File does not exist" if scn == "tool_typo" else "I/O error")
        output = dict(_silent(), summary="커널 호출 관계와 배열 접근을 확인했다.")
        if scn == "tool_recovered":
            tool("t2", inp, None)
        if scn == "tool_typo":
            tool("t2", {"file_path": "src/k.cu", "limit": 5}, None)
        if scn in ("tool_alternative", "tool_unrelated", "tool_forged_recovery", "tool_alternative_resume"):
            tool("t2", {"pattern": "kernel", "path": "src"}, None, "Grep")
            if scn != "tool_unrelated":
                output["evidence_recoveries"] = [{"failed_id": "t1",
                    "evidence_id": "t2" if scn == "tool_alternative" else "invented",
                    "reason": "커널 호출 관계를 검색 결과에서 확인했다."}]
        if scn in ("tool_error_resume", "tool_alternative_resume"):
            result(sid, "error_max_turns")
        else:
            result(sid, structured_output=output)
    elif scn == "tool_recovery_answer":
        result(sid, structured_output=dict(_silent(), evidence_recoveries=[
            {"failed_id": "t1", "evidence_id": "t2", "reason": "검색 결과에서 호출 관계를 확인했다."}]))
    elif scn == "essential_missing":
        result(sid, structured_output=dict(_silent(), essential_context_missing=True,
                                           incomplete_reason="호출부의 실제 수명 계약을 확인하지 못함"))
    elif scn == "noted":
        result(sid, structured_output=dict(OUT, incomplete_reason="탐색 예산 부족"))
    elif scn == "unreviewed":
        result(sid, structured_output=dict(OUT, diff_reviewed=False,
                                           incomplete_reason="변경 줄을 판단하지 못했다"))
    elif scn in ("silent", "summary_crash", "summary_invalid", "summary_hang"):
        result(sid, structured_output={"summary": "s", "findings": [],
                                       "previous_findings": [], "incomplete_reason": None,
                                       "diff_reviewed": True})
    elif scn in ("blocking", "resolved"):
        result(sid, structured_output=scenario_output(scn, stdin))
    elif scn in ("quality", "quality_failed", "quality_forged"):
        out = quality_output(argv, stdin, scn)
        if out is None:
            result(sid, "error_max_turns")
        else:
            result(sid, structured_output=out)
    elif scn == "script":
        result(sid, structured_output=scripted_output(stdin, opts["--log"]))
    elif scn == "mscript":
        out = mention_script(argv, stdin, opts["--log"])
        if out is None:
            result(sid, "error_max_turns")
        else:
            result(sid, structured_output=out)
    elif scn == "english":
        result(sid, structured_output=ENGLISH)
    elif scn == "english_then_korean":  # the fallback answer is English, the re-ask is Korean
        result(sid, structured_output=KOREAN if KOREAN_ASK in stdin else ENGLISH)
    elif scn in ("korean", "korean_moved"):  # resume answers only the Korean re-ask prompt
        if KOREAN_ASK in stdin:
            result(sid, structured_output=KOREAN if scn == "korean" else KOREAN_MOVED)
        else:
            result(sid, "error_max_turns")
    elif scn == "mention":
        result(sid, structured_output=MENTION)
    elif scn == "mention_en":
        result(sid, structured_output=MENTION_EN)
    elif scn == "mention_korean":  # resume answers only the Korean re-ask prompt
        result(sid, structured_output=MENTION if MENTION_ASK in stdin else MENTION_EN)
    elif scn in ("budget_stop", "time_stop", "budget_answer"):  # stop type depends on env
        budget_stop(sid, answer=scn == "budget_answer")
    elif scn == "max_then_submit":
        if "접수되지 않았다" in stdin:
            result(sid, structured_output=OUT)
        else:
            result(sid, "error_max_turns")
    elif scn == "max_turns":
        result(sid, "error_max_turns")
    elif scn == "broken":
        result(sid, result="not json at all")
    elif scn == "prose_then_submit":  # prose until told the answer was not received
        if "접수되지 않았다" in stdin:
            result(sid, structured_output=OUT)
        else:
            result(sid, result="리뷰를 마쳤습니다.")
    elif scn == "text_json":
        result(sid, result="Here: " + json.dumps(OUT) + " done")
    elif scn in ("text_missing", "text_null", "text_false_str"):  # plain text, no schema
        raw = {k: v for k, v in OUT.items() if k != "diff_reviewed"}
        if scn != "text_missing":
            raw["diff_reviewed"] = None if scn == "text_null" else "false"
        result(sid, result="Here: " + json.dumps(raw) + " done")
    elif scn == "text_json_bad":
        bad = dict(OUT, findings=OUT["findings"] + [BAD_FINDING])
        result(sid, result="Here: " + json.dumps(bad) + " done")


main()

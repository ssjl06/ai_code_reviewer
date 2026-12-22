"""Run-local execution evidence, not a proof of semantic correctness.

A chunk's target was supplied in the prompt; a completed chunk additionally returned
a usable, affirmative review result and passed the runner's evidence checks.
"""
from collections import Counter


def summarize(scope, chunks, results, review):
    by_index = {r["index"]: r for r in results}
    expected = {t["path"] for t in scope["targets"]}
    statuses = Counter()
    files = {}
    notes = []
    tools = Counter()
    for c in chunks:
        r = by_index.get(c["index"], {})
        status = r.get("status", "failed")
        statuses[status] += 1
        for path in c["files"]:
            files.setdefault(path, []).append(status)
        out = r.get("output") or {}
        stats = r.get("stats") or {}
        tools.update(stats.get("tool_health") or {})
        notes.append({"chunk": c["index"] + 1, "status": status,
                      "summary": out.get("summary") or "",
                      "limitation": out.get("incomplete_reason"),
                      "error": r.get("error"),
                      "tool_health": stats.get("tool_health") or {}})
    # Aggregate deliberately exempts already-reviewed files included only to
    # recheck issue regions. A skipped unrelated hunk in such a file is not a gap.
    omitted = set(review.get("gaps") or ()) | set(review.get("cut") or ())
    complete_files = sorted(p for p in expected if files.get(p)
                            and all(s == "ok" for s in files[p]) and p not in omitted)
    if not chunks and scope["mode"] == "settle":
        status = "CARRIED_FORWARD"
    elif not expected and not chunks:
        status = ("CARRIED_FORWARD" if (scope.get("prev") or {}).get("complete")
                  and review.get("approvable") else "NO_TARGETS")
    elif chunks and not any(r.get("output") for r in results):
        status = "FAILED"
    elif (review.get("complete") and review.get("approvable")
          and len(complete_files) == len(expected) and statuses["ok"] == len(chunks)):
        status = "COMPLETE"
    else:
        status = "PARTIAL"
    return {"status": status, "target_files": len(expected),
            "complete_files": complete_files, "incomplete_files": sorted(expected - set(complete_files)),
            "chunks": len(chunks), "complete_chunks": statuses["ok"],
            "tool_health": {k: tools[k] for k in ("errors", "recovered", "denied", "invalid", "unconfirmed", "pending")},
            "notes": notes}


def brief(cov):
    """Bounded last-automatic-run evidence for mention-driven ledger updates."""
    lines = ["%s · 대상 파일 %d/%d · 완료 조각 %d/%d" % (
        cov["status"], len(cov["complete_files"]), cov["target_files"],
        cov["complete_chunks"], cov["chunks"])]
    t = cov["tool_health"]
    lines.append("도구 오류 %d · 동일 호출 복구 %d · 복구 미확인 %d · 응답 미수신 %d" %
                 (t["errors"], t["recovered"], t["unconfirmed"], t["pending"]))
    lines.extend("c%d: %s" % (n["chunk"], " ".join(n["summary"].split())[:200])
                 for n in cov["notes"][:4] if n["summary"])
    return "\n".join(lines)[:1200]

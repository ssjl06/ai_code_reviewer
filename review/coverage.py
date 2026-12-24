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
    file_errors = {}
    tools = Counter()
    for c in chunks:
        r = by_index.get(c["index"], {})
        status = r.get("status", "failed")
        statuses[status] += 1
        for path in c["files"]:
            files.setdefault(path, []).append(status)
            if status != "ok":
                file_errors.setdefault(path, set()).add(r.get("error") or "review incomplete")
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
            "tool_health": {k: tools[k] for k in ("errors", "recovered", "denied", "invalid", "unconfirmed",
                                                  "pending", "missing_path", "equivalent_recovered",
                                                  "reported_recovered")},
            "file_errors": {p: sorted(v) for p, v in sorted(file_errors.items())},
            "notes": notes}


def brief(cov, summary=None):
    """Compact, public-facing evidence for later mention-driven ledger updates."""
    lines = ["%s · 대상 파일 %d/%d" % (
        cov["status"], len(cov["complete_files"]), cov["target_files"])]
    checks = (summary or {}).get("checks") or []
    lines.extend("- " + check for check in checks)
    return "\n".join(lines)


def public_brief(text):
    """Old markers embed per-chunk notes and tool counts. Do not surface them again."""
    if " · 완료 조각 " in text:
        return text.split("\n", 1)[0].split(" · 완료 조각 ", 1)[0]
    return text

"""Read-only context and finding-verification sessions; same guard and runner as review."""
from __future__ import annotations

import os
import time
from typing import Optional

from review.claude_cmd import SessionKind, write_agents_file
from review.claude_runner import run_chunk
from review.config import KIT_DIR
from review.failure import log
from review.prompt import SUBMIT_RULE
from review.validate import _extract

LEVELS = ("confirmed", "supported", "speculative", "refuted", "unverified")


def normalize_context(obj) -> Optional[dict]:
    if not isinstance(obj, dict) or not isinstance(obj.get("summary"), str) or not obj["summary"].strip():
        return None
    if obj.get("change_type") not in ("feature", "fix", "refactor", "mixed", "unknown"):
        return None
    out = {"summary": obj["summary"][:1000], "change_type": obj["change_type"]}
    for k in ("relationships", "uncertainties"):
        rows = obj.get(k)
        if not isinstance(rows, list) or any(not isinstance(x, str) for x in rows):
            return None
        out[k] = [s[:500] for s in rows[:10]]
    return out


def _evidence(e):
    if not isinstance(e, dict):
        return None
    path, line, quote = e.get("file"), e.get("line"), e.get("quote")
    if not (isinstance(path, str) and 0 < len(path) <= 500 and type(line) is int
            and line > 0 and isinstance(quote, str) and 4 <= len(quote.strip()) and len(quote) <= 400
            and "\n" not in quote and "\r" not in quote):
        return None
    return {"file": path, "line": line, "quote": quote}


def normalize_verification(obj) -> Optional[dict]:
    if not isinstance(obj, dict) or not isinstance(obj.get("decisions"), list):
        return None
    rows = []
    for d in obj["decisions"]:
        if not isinstance(d, dict) or not isinstance(d.get("id"), str):
            continue
        level, reason, evidence = d.get("level"), d.get("reason"), d.get("evidence")
        if (level not in LEVELS or not isinstance(reason, str) or not reason.strip()
                or len(reason) > 1200 or not isinstance(evidence, list) or len(evidence) > 3):
            # Preserve its ID as an invalid decision: a duplicate cannot overwrite it.
            rows.append({"id": d["id"], "invalid": True})
            continue
        ev = [_evidence(e) for e in evidence]
        if any(x is None for x in ev):
            rows.append({"id": d["id"], "invalid": True})
            continue
        rows.append({"id": d["id"], "level": level, "reason": reason, "evidence": ev})
    return {"decisions": rows}


def _extract_context(result):
    return _extract(result, normalize_context, "change_type")


def _extract_verification(result):
    return _extract(result, normalize_verification, "decisions")


def _kind(name, extract, label):
    return SessionKind("pr-" + name, os.path.join(KIT_DIR, "config", name + "-schema.json"),
                       extract, "지금까지 확인한 근거만으로 결론을 제출하라. " + SUBMIT_RULE,
                       SUBMIT_RULE, label, False, lambda _: True, lambda a, b: None,
                       name, "agents-" + name + ".json", "quality_explore_budget", "quality_session_s",
                       "quality_" + name + "_effort")


CONTEXT = _kind("context", _extract_context, "ctx")
VERIFY = _kind("verify", _extract_verification, "v")


def phase_paths(paths, kind):
    return dict(paths, agents_file=write_agents_file(
        os.path.join(KIT_DIR, "agent", kind.agent_name + ".md"), paths["work"], kind))


def session(kind, index, files, prompt, cfg, paths, env, deadline):
    """Separate config/session dirs, bounded by the absolute phase deadline.

    A failed/invalid output is optional enrichment failure, not successful verification.
    """
    now = time.monotonic()
    deadline = min(deadline, now + cfg["quality_session_s"])
    left = deadline - now
    if left < 2:
        return None
    # The original runner shares the attempt and fallback deadline. Limit extra turns as well.
    local = dict(cfg, max_turns=cfg["quality_explore_budget"] + 4)
    item = {"index": index, "files": files, "est_tokens": len(prompt) / 3.5}
    try:
        r = run_chunk(item, prompt, None, local, paths, env,
                      timeout_s=left * 0.75, deadline=deadline, kind=kind)
        if r.get("status") == "ok" and r.get("error") != "timeout":
            return r["output"]
        log("품질 보조 단계 %s%d 미완료: %s" % (kind.label, index + 1, r.get("error")))
    except Exception as exc:
        log("품질 보조 단계 %s%d 실패: %s" % (kind.label, index + 1, type(exc).__name__))
    return None

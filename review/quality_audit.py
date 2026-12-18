"""Durable, machine-readable quality decisions in the normal review log.

The artifact still contains the full verifier evidence and PR context. The log
contains every candidate and reason, without dumping raw prompts or code samples.
"""
from __future__ import annotations

from collections import Counter
import json

from review.failure import log
from review.quality_session import LEVELS

# JSON already escapes ASCII control characters (including CR/LF and ESC).
# Escape additional Unicode line separators, controls and bidi formatting too,
# so model-controlled text is always data on a single physical log line.
_ESCAPE = {c: "\\u%04x" % c for c in (
    *range(0x7f, 0xa0), 0x061c, 0x200e, 0x200f, 0x2028, 0x2029,
    *range(0x202a, 0x202f), *range(0x2066, 0x206a),
)}


def _line(kind, row):
    payload = json.dumps(row, ensure_ascii=False).translate(_ESCAPE)
    # A malformed JSON model response may contain a lone surrogate.
    payload = payload.encode("utf-8", errors="backslashreplace").decode("utf-8")
    log("quality-audit %s %s" % (kind, payload))


def _outcome(record, mode):
    action, decision = record["disposition"], record["verification"]
    if record["suppressed"]:
        return action
    if action.startswith("suppress_"):
        return "kept_shadow" if mode == "shadow" else "kept_audit_failure"
    if action == "keep_unverified":
        if decision is None:
            return "kept_no_valid_verification"
        if decision["level"] == "refuted":
            return "kept_refutation_evidence_not_validated"
        return "kept_verifier_unverified"
    return action


def emit(audit, head, artifact_written):
    """Log final applied decisions after artifact persistence/rollback, not proposals."""
    rows = audit["decisions"]
    mode = audit["mode"]
    levels, dispositions, outcomes = Counter(), Counter(), Counter()
    for record in rows:
        decision = record["verification"]
        level = decision["level"] if decision is not None else "missing"
        outcome = _outcome(record, mode)
        levels[level] += 1
        dispositions[record["disposition"]] += 1
        outcomes[outcome] += 1
        # Keep full normalized finding and reason, but not free-form model
        # streams, PR manifest samples or the exact source quotes.
        verification = (None if decision is None else {
            "level": level, "reason": decision["reason"],
            "evidence": [{"file": e["file"], "line": e["line"]}
                         for e in decision["evidence"]],
        })
        _line("candidate", {
            "head": head, "mode": mode, "id": record["id"],
            "finding": record["finding"], "verification": verification,
            "disposition": record["disposition"], "suppressed": record["suppressed"],
            "outcome": outcome,
        })
    _line("summary", {
        "head": head, "mode": mode, "candidates": len(rows),
        "received": len(rows) - levels["missing"],
        "would_suppress": audit["would_suppress"],
        "suppressed": audit["suppressed"], "kept": len(rows) - audit["suppressed"],
        "levels": {k: levels[k] for k in (*LEVELS, "missing")},
        "dispositions": dict(sorted(dispositions.items())),
        "outcomes": dict(sorted(outcomes.items())),
        "artifact_written": artifact_written, "error": audit.get("error"),
        "candidate_inventory_complete": not audit.get("candidate_inventory_error"),
    })

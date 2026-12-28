"""Deterministic snapshot of all known unresolved issues, independent of inline comments."""
from __future__ import annotations

import json
import os
import re

from review.ledger import SEV_RANK


def issue_sentence(value):
    """Accept only a short, visibly finished Korean sentence. Never complete a fragment."""
    if not isinstance(value, str) or len(value) > 180 or len(value.splitlines()) != 1:
        return ""
    text = " ".join(value.split())
    if not re.search(r"[가-힣][다요]\.$", text) or re.search(r"[.!?]\s|…|\.\.\.|[<>]", text):
        return ""
    return text


def _ordered(issues):
    return sorted(issues, key=lambda i: (not i.get("blocking"),
                  SEV_RANK.get(i.get("severity"), len(SEV_RANK)),
                  i.get("file", ""), i.get("line", 0), i.get("id", "")))


def from_review(review):
    return _ordered([dict(f, source="new", status="open") for f in review["findings"]]
                    + [dict(p, source="previous") for p in review.get("previous", [])
                       if p.get("status") in ("open", "unclear")])


def from_state(state, new_ids=(), current=True, fresh_ids=()):
    """A stale/legacy marker cannot confirm an old issue on the current head."""
    new_ids, fresh = set(new_ids), set(new_ids) | set(fresh_ids)
    unclear = state.get("unclear")
    return _ordered([dict(i, source="new" if i["id"] in new_ids else "previous",
                         status=("unclear" if i["id"] not in fresh and
                                 (not current or unclear is None or i["id"] in unclear)
                                 else "open"))
                     for i in state.get("issues", []) if i.get("status", "open") == "open"])


def counts(issues):
    new = sum(i["source"] == "new" for i in issues)
    unclear = sum(i["source"] == "previous" and i["status"] == "unclear" for i in issues)
    return {"remaining": len(issues), "new": new, "previous_open": len(issues) - new - unclear,
            "previous_unclear": unclear,
            "blocking": sum(bool(i.get("blocking")) and i["status"] == "open" for i in issues),
            "unclear_blocking": sum(bool(i.get("blocking")) and i["status"] == "unclear"
                                    for i in issues)}


def write_snapshot(directory, head, event, issues, **metadata):
    """Unabridged known ledger even if the GitHub body is shortened."""
    path = os.path.join(directory, "open-issues.json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(dict(head=head, event=event, counts=counts(issues), issues=issues,
                       **metadata), f, ensure_ascii=False, indent=2)
    os.replace(path + ".tmp", path)

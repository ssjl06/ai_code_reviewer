"""Bounded diff excerpts and source quotation checks for finding verification."""
from __future__ import annotations

import re
import time

from review.diff_split import excluded, split_hunks
from review.gitutil import git

MAX_BLOB_BYTES = 512 * 1024
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_OLD_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


def changed_excerpt(file, line):
    """Nearby original PR diff (before and after, including deletion anchors).

    A candidate can be in a very large hunk: include a small row window around
    its review line rather than handing the verifier the entire chunk again.
    The full diff remains accessible through the read-only git tools.
    """
    if not file:
        return ""
    header, hunks = split_hunks(file["text"])
    deleted = file.get("status") == "D"
    if deleted and not hunks:
        return header[:500]
    best = None
    for h in hunks:
        header = h.split("\n", 1)[0]
        m = (_OLD_HUNK if deleted else _HUNK).match(header)
        if not m:
            continue
        start, count = int(m[1]), int(m[2] or 1)
        end = start + max(count - 1, 0)
        distance = max(start - line, line - end, 0)
        if best is None or distance < best[0]:
            best = distance, start, h
        if distance == 0:
            break
    if best is None:
        return ""
    _, current, hunk = best
    rows = hunk.split("\n")
    middle, closest = 1, float("inf")
    for i, row in enumerate(rows[1:], 1):
        if row.startswith(("+", " ", "-")):
            d = abs(current - line)
            if d < closest:
                closest, middle = d, i
        if row.startswith(("-" if deleted else "+", " ")):
            current += 1
    lo, hi = max(1, middle - 8), min(len(rows), middle + 9)
    excerpt = [rows[0][:240]]
    if lo > 1:
        excerpt.append("[earlier rows omitted]")
    excerpt.extend(r[:220] + (" …" if len(r) > 220 else "") for r in rows[lo:hi])
    if hi < len(rows):
        excerpt.append("[later rows omitted]")
    return "\n".join(excerpt)


def _safe_path(path):
    return (not path.startswith("/") and chr(92) not in path and not any(x in path for x in ("\0", "\r", "\n"))
            and all(p not in ("", ".", "..") for p in path.split("/")))


class HeadEvidence:
    """Check quoted source lines against the pinned head.

    This authenticates the quoted text, not the semantic argument. Unknown/oversized
    files or a deadline leave the candidate unchanged.
    """
    def __init__(self, repo, head, blobs, cfg, deadline):
        self.repo, self.head, self.cfg, self.deadline = repo, head, cfg, deadline
        self.cache = dict(blobs)

    def _lines(self, path):
        if not _safe_path(path) or excluded(path, self.cfg):
            return []
        if path not in self.cache:
            self.cache[path] = []
            try:
                left = self.deadline - time.monotonic()
                if left < 1:
                    return []
                obj = self.head + ":" + path
                size = int(git(self.repo, "cat-file", "-s", obj, timeout=min(5, left)).strip())
                left = self.deadline - time.monotonic()
                if size > MAX_BLOB_BYTES or size < 0 or left < 1:
                    return []
                text = git(self.repo, "cat-file", "blob", obj, timeout=min(5, left))
                self.cache[path] = text.split("\n")
            except (RuntimeError, ValueError, OSError):
                return []
        return self.cache[path]

    def valid(self, evidence):
        if not evidence:
            return False
        for e in evidence:
            lines = self._lines(e["file"])
            if not (0 < e["line"] <= len(lines)
                    and lines[e["line"] - 1].strip() == e["quote"].strip()):
                return False
        return True

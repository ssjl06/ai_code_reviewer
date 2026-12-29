"""Parse unified diffs and pack them into prioritized, size-limited chunks."""
from __future__ import annotations

import fnmatch
import math
import os
import re
from typing import Dict, List, Optional, Set, Tuple

MARKER = "\n[truncated by ai-review]\n"
ROW_CUT = " …[ai-review: 줄이 너무 길어 잘림]"  # a row cut to fit a chunk (`_units`)
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_OLD_START = re.compile(r"^@@ -(\d+)")
SRC_EXT = {".c", ".cc", ".cpp", ".cu", ".cuh", ".h", ".hpp", ".py", ".go", ".rs",
           ".java", ".js", ".ts", ".tsx", ".jsx", ".sh", ".cs", ".kt", ".swift"}
DOC_EXT = {".md", ".rst", ".txt", ".adoc"}
BUILD_EXT = {".yml", ".yaml", ".cmake", ".toml", ".gradle", ".mk"}
BUILD_NAMES = {"makefile", "cmakelists.txt", "dockerfile", "setup.py", "setup.cfg",
               "requirements.txt"}


def _unquote(s: str) -> str:
    s = s.strip()
    if not (len(s) >= 2 and s[0] == '"' and s[-1] == '"'):
        return s
    out, i, body = bytearray(), 0, s[1:-1]
    esc = {"n": 10, "t": 9, "r": 13, "a": 7, "b": 8, "f": 12, "v": 11}
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            m = re.match(r"[0-7]{1,3}", body[i + 1:i + 4])
            if m:
                out.append(int(m.group(0), 8) & 255)
                i += 1 + len(m.group(0))
                continue
            out.append(esc.get(nxt, ord(nxt) & 127))
            i += 2
            continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _strip_prefix(p: str) -> str:
    p = _unquote(p.split("\t")[0] if not p.startswith('"') else p)
    return p[2:] if p[:2] in ("a/", "b/") else p


def _git_line_paths(rest: str) -> Tuple[str, str]:
    if rest.startswith('"'):
        end = 1
        while rest[end] != '"' or rest[end - 1] == "\\":
            end += 1
        return _strip_prefix(rest[:end + 1]), _strip_prefix(rest[end + 1:].strip())
    if ' "b/' in rest:
        a, b = rest.split(' "b/', 1)
        return _strip_prefix(a), _strip_prefix('"b/' + b)
    half = (len(rest) - 1) // 2
    if rest[half] == " " and rest[:half][2:] == rest[half + 1:][2:]:
        return _strip_prefix(rest[:half]), _strip_prefix(rest[half + 1:])
    a, _, b = rest.partition(" b/")
    return _strip_prefix(a), _strip_prefix("b/" + b)


def _parse_one(text: str) -> dict:
    lines = text.split("\n")
    old, new = _git_line_paths(lines[0][len("diff --git "):])
    status, binary, added, right, nl = "M", False, [], [], 0
    left, old_line, in_hunk = [], 0, False
    for ln in lines[1:]:
        if in_hunk and not ln.startswith("@@"):
            if ln.startswith("+"):
                added.append(nl); right.append(nl); nl += 1
            elif ln.startswith(" "):
                right.append(nl); nl += 1
            elif ln.startswith("-") and status == "D":
                left.append(old_line)
                old_line += 1
            continue
        m = HUNK_RE.match(ln)
        if m:
            in_hunk, nl = True, int(m.group(1))
            old_line = int(_OLD_START.match(ln).group(1))
        elif ln.startswith("new file mode"):
            status = "A"
        elif ln.startswith("deleted file mode"):
            status = "D"
        elif ln.startswith("rename from "):
            status, old = "R", _unquote(ln[12:])
        elif ln.startswith("rename to "):
            status, new = "R", _unquote(ln[10:])
        elif ln.startswith("Binary files") or ln.startswith("GIT binary patch"):
            binary = True
    path = old if status == "D" else new
    return {"path": path, "old_path": old if status == "R" else None,
            "status": status, "binary": binary, "text": text,
            "added_lines": added, "right_lines": right, "left_lines": left}


def parse_unified_diff(text: str) -> List[dict]:
    parts = re.split(r"(?m)^(?=diff --git )", text)
    return [_parse_one(p) for p in parts if p.startswith("diff --git ")]


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / 3.5)


def priority(path: str) -> int:
    low = path.lower()
    name, ext = os.path.basename(low), os.path.splitext(low)[1]
    parts = low.split("/")[:-1]
    if name in BUILD_NAMES:  # before doc extensions: CMakeLists.txt is not a doc
        return 1
    if ext in DOC_EXT or "docs" in parts:
        return 3
    if (set(parts) & {"test", "tests"} or name.startswith("test_")
            or os.path.splitext(name)[0].endswith("_test")):
        return 2
    if ext in BUILD_EXT or ".github" in parts:
        return 1
    return 0 if ext in SRC_EXT else 4


def split_hunks(text: str) -> Tuple[str, List[str]]:
    pieces = re.split(r"(?m)^(?=@@ )", text)
    return pieces[0], pieces[1:]


def _cut_row(header: str, h: str, limit: int, deleted: bool = False) -> Optional[Tuple[str, int]]:
    """A hunk of one content row (plus an optional `\\ No newline` row) over the limit, with
    the row cut to fit (its prefix kept, ROW_CUT marks the cut): `(hunk, review line)`.
    None for any other hunk."""
    rows = h.split("\n")
    body = rows[1:-1] if rows[-1] == "" else rows[1:]
    content = [i for i, r in enumerate(body) if not r.startswith("\\")]
    m = HUNK_RE.match(rows[0])
    if not m or len(content) != 1:
        return None
    k = content[0]
    rest = sum(len(r) + 1 for i, r in enumerate(body) if i != k)
    room = int(limit * 3.5) - len(header) - len(rows[0]) - 1 - rest - len(ROW_CUT) - 1
    body[k] = body[k][:max(room, 1)] + ROW_CUT
    line = _OLD_START.match(rows[0]) if deleted else m
    return rows[0] + "\n" + "".join(r + "\n" for r in body), int(line.group(1))


def _units(f: dict, limit: int) -> List[Tuple[str, str, str, Optional[int]]]:
    """`(path, unit, full unit, cut line)`: a hunk over the limit with one row is kept with
    the row cut (`full unit` holds it whole, `cut line` is its review line); any other
    hunk over the limit is cut at a row boundary and ends with MARKER."""
    text = f["text"] if f["text"].endswith("\n") else f["text"] + "\n"
    if estimate_tokens(text) <= limit:
        return [(f["path"], text, text, None)]
    header, hunks = split_hunks(text)
    out = []
    for h in hunks or [""]:
        unit, full, line = header + h, header + h, None
        if estimate_tokens(unit) > limit:
            row = _cut_row(header, h, limit, f["status"] == "D")
            if row is not None:
                unit, line = header + row[0], row[1]
            else:
                room = int(limit * 3.5) - len(header) - len(MARKER)
                cut = h[:max(room, 0)]
                if "\n" in cut:
                    cut = cut[:cut.rindex("\n")]
                unit = full = header + cut + MARKER
        out.append((f["path"], unit, full, line))
    return out


def glob_match(path: str, glob: str) -> bool:
    """The exclude-glob test for one glob: fnmatch on the path and on "/" + path."""
    return fnmatch.fnmatch(path, glob) or fnmatch.fnmatch("/" + path, glob)


def excluded(path: str, cfg: dict) -> bool:
    """True when `path` matches an exclude glob: the review does not cover it."""
    return any(glob_match(path, g) for g in cfg["exclude_globs"])


def reviewable(f: dict, cfg: dict) -> bool:
    return not f["binary"] and not excluded(f["path"], cfg)


def review_lines(f: dict) -> List[int]:
    """A deleted file has only old-side lines. For an empty file use 1 as a file-level
    reference in the model schema, never as a GitHub line number."""
    if f["status"] == "D":
        return f["left_lines"] or [1]
    return f["right_lines"]


def build_chunks(files: List[dict], cfg: dict) -> Tuple[List[dict], List[str], List[str]]:
    """(chunks, skipped paths, truncated paths: cut as a last resort -> review incomplete).
    Each chunk has `cut`, `{path: [review lines of rows cut to fit]}` (`_units`), and, when
    that is not empty, `full_diff`: the diff with those rows whole, for fingerprints."""
    limit = cfg["chunk_max_tokens"]
    targets = [f for f in files if reviewable(f, cfg)]
    targets.sort(key=lambda f: (priority(f["path"]), os.path.dirname(f["path"]),
                                os.path.splitext(os.path.basename(f["path"]))[0], f["path"]))
    packed: List[dict] = []
    truncated: List[str] = []
    for f in targets:
        for path, unit, full, line in _units(f, limit):
            truncated += [path] if MARKER in unit and path not in truncated else []
            if not (packed and estimate_tokens(packed[-1]["diff"] + unit) <= limit):
                packed.append({"files": [], "diff": "", "full": "", "cut": {}})
            p = packed[-1]
            if path not in p["files"]:
                p["files"].append(path)
            p["diff"], p["full"] = p["diff"] + unit, p["full"] + full
            if line is not None:
                p["cut"].setdefault(path, []).append(line)
    keep = packed[:cfg["max_chunks"]]
    skipped: List[str] = []
    for p in packed[cfg["max_chunks"]:]:
        skipped.extend(x for x in p["files"] if x not in skipped)
    chunks = []
    for i, p in enumerate(keep):
        c = {"index": i, "files": p["files"], "diff": p["diff"],
             "est_tokens": estimate_tokens(p["diff"]), "cut": p["cut"]}
        if p["cut"]:
            c["full_diff"] = p["full"]
        chunks.append(c)
    return chunks, skipped, truncated


def line_map(files: List[dict], key: str) -> Dict[str, Set[int]]:
    return {f["path"]: set(f[key]) for f in files}

"""Turn Claude Code stream-json stdout lines into timed, human-readable log lines."""
from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from collections import Counter

from review.hooks.guard import missing_path, repo_path

_LOCK = threading.Lock()
_MAX = 120
_GUARD_MARKERS = ("outside repo", "not allowed", "unparseable command", "guard error", "탐색 예산",
                  "탐색 시간", "실행할 수 없", "거부된 호출", "쓸 수 없다")


def _trunc(s, n=_MAX):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n]


def _tok(n):
    return "%.1fk" % (n / 1000.0) if n >= 1000 else str(int(n))


def _summarize(name, inp):
    inp = inp if isinstance(inp, dict) else {}
    if name == "Read":
        s = str(inp.get("file_path", ""))
        for k in ("offset", "limit"):
            if k in inp:
                s += " %s=%s" % (k, inp[k])
    elif name == "Grep":
        s = 'pattern="%s"' % inp.get("pattern", "")
        if inp.get("path"):
            s += " path=%s" % inp["path"]
    elif name == "Glob":
        s = str(inp.get("pattern", ""))
    elif name == "Bash":
        s = str(inp.get("command", ""))
    else:
        s = json.dumps(inp, ensure_ascii=False, separators=(",", ":"))
    return _trunc(s)


def _content_text(content):
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
    return "" if content is None else str(content)


_EXPLORE = {"Read": "file_path", "Grep": "pattern", "Glob": "pattern", "Bash": "command"}


def _tool_key(name, inp):
    """Opaque retry identity, not the actual tool arguments (which can contain code)."""
    valid = (name in _EXPLORE and isinstance(inp, dict)
             and isinstance(inp.get(_EXPLORE[name]), str)
             and bool(inp[_EXPLORE[name]].strip()))
    key = hashlib.sha256(json.dumps([name, inp], sort_keys=True,
                                    ensure_ascii=True).encode()).hexdigest()
    return key, valid


def _read_scope(name, inp, root):
    """Opaque canonical Read scope plus requested line range (no source content)."""
    if name != "Read" or not isinstance(inp, dict):
        return None
    path = repo_path(inp.get("file_path"), root)
    if path is None:
        return None
    offset, limit = inp.get("offset", 1), inp.get("limit")
    if type(offset) is not int or offset < 1 or (limit is not None and
                                                (type(limit) is not int or limit < 1)):
        return None
    other = {k: v for k, v in inp.items() if k not in ("file_path", "offset", "limit")}
    key = _tool_key(name, dict(other, file_path=path))[0]
    return key, offset, limit


def _covers(success, failed):
    if success["key"] == failed["key"]:
        return True
    a, b = success.get("read_scope"), failed.get("read_scope")
    if not a or not b or a[0] != b[0]:
        return False
    # Do not assume an unspecified/default limit covers a larger explicit range.
    return a[1:] == b[1:] or (a[2] is not None and b[2] is not None
                             and a[1] <= b[1] and a[1] + a[2] >= b[1] + b[2])


def tool_health(events, recoveries=()):
    """Count exact/equivalent retries and model-reported alternative evidence separately.

    A reported recovery needs unique IDs from this session's real stream, a later
    successful exploration result, and a nonempty explanation of the recovered fact.
    The relationship between the evidence and the conclusion remains model-reported.
    """
    errors, recovered, invalid, denied = 0, 0, 0, 0
    missing = reported = equivalent = 0
    unresolved = []
    pending = 0
    ids = Counter(e.get("id") for e in events if e.get("id"))
    positions = {e["id"]: i for i, e in enumerate(events) if e.get("id") and ids[e["id"]] == 1}
    claims = {}
    for claim in recoveries or ():
        if not isinstance(claim, dict):
            continue
        failed, evidence, reason = (claim.get(k) for k in ("failed_id", "evidence_id", "reason"))
        if not all(isinstance(v, str) and v.strip() for v in (failed, evidence, reason)):
            continue
        i, j = positions.get(failed), positions.get(evidence)
        if (i is not None and j is not None and i < j and events[j]["valid"]
                and events[j]["outcome"] == "success"
                and events[i].get("session") == events[j].get("session")):
            claims.setdefault(i, j)
    for i, e in enumerate(events):
        outcome = e["outcome"]
        if outcome == "pending":
            pending += int(e["valid"])
        elif outcome == "success" and e["valid"]:
            remaining = []
            for k, failed in unresolved:
                if _covers(e, failed):
                    recovered += 1
                    equivalent += int(e["key"] != failed["key"])
                elif claims.get(k) == i:
                    recovered += 1
                    reported += 1
                else:
                    remaining.append((k, failed))
            unresolved = remaining
        elif outcome == "success":
            continue
        else:
            errors += 1
            if outcome == "denied":
                denied += 1
            elif outcome in ("invalid", "missing_path") or not e["valid"]:
                invalid += 1
                missing += int(outcome == "missing_path")
            else:
                unresolved.append((i, e))
    return {"errors": errors, "recovered": recovered, "denied": denied,
            "invalid": invalid, "unconfirmed": len(unresolved), "pending": pending,
            "missing_path": missing, "equivalent_recovered": equivalent,
            "reported_recovered": reported}


class StreamLogger:
    def __init__(self, label, out=sys.stdout, clock=time.monotonic,
                 now=lambda: time.strftime("%H:%M:%S"), repo_root=None):
        self.label, self.out, self.clock, self.now = label, out, clock, now
        self.session_id = None
        self.repo_root = repo_root
        self._t0 = self._mark = self._last = 0.0
        self._wall = None
        self._seen = {}      # message id -> True
        self._tools = {}     # tool_use id -> (n, name, clock)
        self._n_tools = 0
        self._tool_events = []
        self._tool_ids = set()
        self._s = {"turns": 0, "llm_s": 0.0, "tool_s": 0.0, "tool_calls": 0, "denied": 0,
                   "in_tokens": 0, "out_tokens": 0, "wall_s": 0.0, "result": None}

    def _p(self, msg):
        with _LOCK:
            print("%s [%s] %s" % (self.now(), self.label, msg), file=self.out, flush=True)

    def note(self, msg):
        self._p(msg)

    def start(self, info):
        self._t0 = self._mark = self._last = self.clock()
        self._p("● start  %s" % info)

    def feed(self, line):
        line = line.rstrip("\r\n")
        if not line.strip():
            return
        try:
            ev = json.loads(line)
            if not isinstance(ev, dict):
                raise ValueError
        except ValueError:
            self._p("· %s" % line)
            return
        t = self._last = self.clock()
        if ev.get("session_id"):
            self.session_id = ev["session_id"]
        kind = ev.get("type")
        if kind == "assistant":
            self._assistant(ev.get("message") or {}, t)
        elif kind == "user":
            self._user(ev.get("message") or {}, t)
        elif kind == "result":
            self._result(ev, t)

    def _assistant(self, msg, t):
        mid = msg.get("id")
        if mid not in self._seen:
            self._seen[mid] = True
            u = msg.get("usage") or {}
            tin, tout = u.get("input_tokens", 0) or 0, u.get("output_tokens", 0) or 0
            lat = t - self._mark
            self._s["llm_s"] += lat
            self._s["in_tokens"] += tin
            self._s["out_tokens"] += tout
            self._s["turns"] += 1
            rate = "  (%d tok/s)" % round(tout / lat) if lat > 0 and tout else ""
            self._p("◆ LLM    %.1fs  in=%s out=%s%s" % (lat, _tok(tin), _tok(tout), rate))
        self._mark = t
        for b in msg.get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                tid = b.get("id")
                if tid in self._tool_ids:
                    continue
                self._tool_ids.add(tid)
                self._n_tools += 1
                self._s["tool_calls"] += 1
                name = b.get("name", "?")
                key, valid = _tool_key(name, b.get("input"))
                inp = b.get("input")
                event = {"key": key, "valid": valid, "outcome": "pending", "id": tid,
                         "session": self.session_id}
                if valid:
                    scope = _read_scope(name, inp, self.repo_root)
                    if scope:
                        event["read_scope"] = scope
                    if missing_path(name, inp, self.repo_root):
                        event["path_absent"] = True
                self._tool_events.append(event)
                self._tools[tid] = (self._n_tools, name, t, event)
                self._p("▶ T%d %s  %s" % (self._n_tools, b.get("name", "?"),
                                          _summarize(b.get("name"), b.get("input"))))

    def _user(self, msg, t):
        content = msg.get("content")
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict) or b.get("type") != "tool_result":
                continue
            n, name, t_use, event = self._tools.pop(b.get("tool_use_id"), ("?", "?", t, None))
            dt = t - t_use
            self._s["tool_s"] += dt
            text = _content_text(b.get("content"))
            if b.get("is_error"):
                guard = any(m in text for m in _GUARD_MARKERS)
                # An error string alone cannot prove the file was absent.
                message = text.strip().lower()
                # Claude can wrap a native input/validation error in a tool_use_error tag.
                if message.startswith("<tool_use_error>"):
                    message = message[len("<tool_use_error>"):].lstrip()
                if message.startswith("error:"):
                    message = message[len("error:"):].lstrip()
                missing = (event is not None and event.get("path_absent") and
                           (message.startswith(("file does not exist", "file not found",
                                                     "path does not exist", "no such file or directory"))
                            or "존재하지 않는 경로는" in text))
                invalid = message.startswith("inputvalidationerror:")
                outcome = ("missing_path" if missing else "denied" if guard else
                           "invalid" if invalid else "error")
                if event is not None:
                    event["outcome"] = outcome
                if guard:
                    self._s["denied"] += 1
                self._p("✖ T%s %s  %.1fs  %s: %s" % (n, name, dt, outcome,
                                                    _trunc(text)))
            else:
                if event is not None:
                    event["outcome"] = "success"
                self._p("✔ T%s %s  %.1fs  %d lines" % (n, name, dt, len(text.splitlines())))
        self._mark = t

    def _result(self, ev, t):
        self._s["result"] = ev
        self._wall = t - self._t0
        u = ev.get("usage") or {}  # per-message usage is 0 through LiteLLM
        self._s["in_tokens"] = self._s["in_tokens"] or u.get("input_tokens", 0) or 0
        self._s["out_tokens"] = self._s["out_tokens"] or u.get("output_tokens", 0) or 0
        if isinstance(ev.get("num_turns"), int):
            self._s["turns"] = ev["num_turns"]
        so = ev.get("structured_output")
        findings = len(so.get("findings") or []) if isinstance(so, dict) else 0
        api = (ev.get("duration_api_ms") or 0) / 1000.0
        self._p("■ done   %s  turns=%s  findings=%d  wall=%.1fs  api=%.1fs"
                % (ev.get("subtype", "?"), self._s["turns"], findings, self._wall, api))

    def finish(self, status, error=None):
        if self._s["result"] is not None:
            return
        self._wall = self.clock() - self._t0
        self._p("■ done   %s%s" % (status, "  %s" % error if error else ""))

    def stats(self):
        s = dict(self._s)
        s["tool_events"] = [dict(e) for e in self._tool_events]
        s["tool_health"] = tool_health(s["tool_events"])
        s["wall_s"] = self._wall if self._wall is not None else self._last - self._t0
        return s

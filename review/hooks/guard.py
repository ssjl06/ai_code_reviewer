"""PreToolUse guard: confine Claude to read-only access inside the repo and enforce an explore budget.

Self-contained (stdlib only); run as `python3 -I review/hooks/guard.py` with hook JSON on stdin.
"""
import difflib
import fcntl
import hashlib
import json
import os
import re
import shlex
import sys
import time

EXPLORE_TOOLS = {"Read", "Grep", "Glob", "Bash"}
GIT_SUBCOMMANDS = {"diff", "log", "show", "blame", "grep", "ls-files"}
BUDGET_REASON = "탐색 예산 소진. 탐색 도구는 더 호출하지 말고 지금 StructuredOutput 도구로 최종 결과를 제출하라."
STOP_REASON = "탐색 예산 소진 — 결론 단계로 전환"
STOP_FILE = "budget-stop"  # exploration ended; runner can still receive StructuredOutput
DENY_REASON = "거부된 호출이 반복됨. 탐색 도구는 더 호출하지 말고 지금 StructuredOutput 도구로 최종 결과를 제출하라."
DENY_STOP_REASON = "거부된 호출 반복 — 결론 단계로 전환"
DENY_STOP_FILE = "deny-stop"  # like STOP_FILE, for a stop after too many rule denials
TIME_REASON = "탐색 시간 소진. 탐색 도구는 더 호출하지 말고 지금 StructuredOutput 도구로 최종 결과를 제출하라."
TIME_STOP_REASON = "탐색 시간 소진 — 결론 단계로 전환"
TIME_STOP_FILE = "time-stop"  # like STOP_FILE, for a stop at AI_REVIEW_STOP_AT
ANSWER_TOOL = "StructuredOutput"  # how --json-schema delivers the final answer: never stopped
_STOPS = {STOP_REASON: BUDGET_REASON, TIME_STOP_REASON: TIME_REASON, DENY_STOP_REASON: DENY_REASON}
_SHELL_META = set(";|&><$`(){}*?[]\\\n\r")
_DIFFISH = ("--stat --shortstat --numstat --name-only --name-status --no-color --oneline -p --patch "
            "--no-patch --follow -M -w --word-diff --abbrev-commit --diff-filter= --format= --pretty=")
_HIST = _DIFFISH + " --since= --until= --author= --grep= --merges --no-merges --graph --all -n"
# subcommand -> (exact flags and "--name=" prefixes for value flags, regex for numeric forms)
_OPTS = {
    "diff": (_DIFFISH + " --cached --staged", r"-U\d+|-\d+"),
    "show": (_DIFFISH, r"-U\d+|-\d+"),
    "log": (_HIST, r"-n\d+|-\d+|-U\d+"),
    "grep": ("-n -i -w -l -c -e -E -F --line-number --ignore-case --files-with-matches "
             "--count -C -A -B", r"-[CAB]\d+|-\d+"),
    "blame": ("-w -e --porcelain --line-porcelain -L", r"-L\d+,[+-]?\d+"),
    "ls-files": ("--cached --others --exclude-standard", r"(?!)"),
}


def _option_ok(sub, tok):
    flags, numeric = _OPTS[sub]
    allowed = flags.split()
    if tok in allowed or re.fullmatch(numeric, tok):
        return True
    name, eq, _ = tok.partition("=")
    return bool(eq) and name + "=" in allowed


def _operand_ok(tok):
    if tok.startswith(("/", "~")):
        return False
    return ".." not in re.split(r"[/:]", tok)


def _git_ancestor_operand(tok):
    """Allow literal Git rev~N, not shell home expansion or arbitrary tildes."""
    rev, sep, path = tok.partition(":")
    if tok.startswith(("-", "~", "/")) or (sep and ("~" in path or not path)):
        return False
    # A revision or range; ~ is only allowed as an ancestry suffix.
    return all(re.fullmatch(r"[A-Za-z0-9_@][A-Za-z0-9_@./-]*(?:[~^][0-9]*)*",
                            part) for part in re.split(r"\.{2,3}", rev))


def _deny(what, hint):
    """Rule-denial text for the model: not allowed, budget not charged, what to do instead."""
    return ("%s 쓸 수 없다. 탐색 예산은 차감되지 않았다. %s 같은 호출은 다시 시도하지 마라." % (what, hint))


_OUTSIDE_HINT = "저장소 밖의 파일은 읽을 수 없다. 저장소 안의 파일을 Read, Grep, Glob으로 보며 리뷰를 계속하라."
_NO_RUN_HINT = ("빌드, 실행, 테스트는 할 수 없고 필요하지도 않다. Read, Grep, Glob과 읽기 전용 git으로 "
                "코드를 읽고 판단하며 리뷰를 계속하라.")
_TOOL_HINTS = (
    ("cat head tail sed awk less more wc", "파일 읽기는 Read를 쓰고 리뷰를 계속하라."),
    ("ls find tree", "파일 찾기는 Glob을 쓰고 리뷰를 계속하라."),
    ("grep rg ag", "내용 검색은 Grep을 쓰고 리뷰를 계속하라."),
)


def _first_word_hint(command):
    words = command.split()
    first = words[0] if words else ""
    for names, hint in _TOOL_HINTS:
        if first in names.split():
            return hint
    return None


def check_path(path, root):
    """Deny reason if `path` resolves (symlinks included) outside `root`, else None."""
    if path is None:
        return None
    real_root = os.path.realpath(root)
    p = os.path.expanduser(path)
    if not os.path.isabs(p):
        p = os.path.join(real_root, p)
    real = os.path.realpath(p)
    try:
        inside = os.path.commonpath([real, real_root]) == real_root
    except ValueError:
        inside = False
    return None if inside else _deny("이 호출은", _OUTSIDE_HINT)


def repo_path(path, root):
    """Canonical in-repo path, or None for an invalid/outside path."""
    if not root or not isinstance(path, str) or not path.strip() or "\x00" in path:
        return None
    if check_path(path, root):
        return None
    return os.path.realpath(os.path.join(root, os.path.expanduser(path)))


def missing_path(tool, inp, root):
    """Only a verified ENOENT/ENOTDIR is a missing-path probe, not an I/O error."""
    if tool not in ("Read", "Grep", "Glob") or not isinstance(inp, dict):
        return None
    path = repo_path(inp.get("file_path" if tool == "Read" else "path"), root)
    if path is None:
        return None
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return path
    except OSError:
        pass  # Permission, I/O, etc. are not proof that a path does not exist.
    return None


def _missing_hint(path, root):
    """Bounded, in-repo suggestions; never rewrite the model's call."""
    parent, name = os.path.split(path)
    candidates = []
    try:
        with os.scandir(parent) as entries:
            for i, entry in enumerate(entries):
                if i >= 512:
                    break
                if repo_path(entry.path, root) is not None:
                    candidates.append(entry.name)
    except OSError:
        pass
    close = difflib.get_close_matches(name, candidates, n=3, cutoff=0.6)
    hint = ("실제로 존재하지 않는 경로다. 같은 경로를 재시도하지 말고 diff 또는 Glob/Grep 결과에서 "
            "정확한 경로를 확인하라. 판단에 필요하지 않으면 바로 리뷰를 계속하라.")
    if close:
        hint += " 같은 디렉터리의 후보(파일명 데이터): " + json.dumps(
            [os.path.relpath(os.path.join(parent, p), root) for p in close], ensure_ascii=True)
    return hint


def check_glob_pattern(pattern):
    if "{" in pattern or pattern.startswith(("/", "~")) or ".." in re.split(r"[\\/]", pattern):
        return _deny("이 패턴은", _OUTSIDE_HINT)
    return None


def check_bash(command):
    words = command.split()
    is_git = len(words) > 0 and words[0] == "git"
    tool_hint = _first_word_hint(command)
    if any(c in _SHELL_META for c in command):
        if tool_hint:
            return _deny("이 명령은", tool_hint)
        if is_git:
            return _deny("이 명령은", "명령은 한 번에 하나만, 파이프나 리다이렉트 없이 쓰고 리뷰를 계속하라.")
        return _deny("이 명령은", _NO_RUN_HINT)
    try:
        tokens = shlex.split(command)
    except ValueError:
        if tool_hint:
            return _deny("이 명령은", tool_hint)
        return _deny("이 명령은", "따옴표를 맞춘 단순한 명령 하나로 쓰고 리뷰를 계속하라." if is_git else _NO_RUN_HINT)
    if len(tokens) < 2 or tokens[0] != "git" or tokens[1] not in GIT_SUBCOMMANDS:
        if tool_hint:
            return _deny("이 명령은", tool_hint)
        if tokens[:1] == ["git"]:
            return _deny("이 git 명령은", "git은 %s만 쓸 수 있다. 리뷰를 계속하라."
                         % "/".join(sorted(GIT_SUBCOMMANDS)))
        return _deny("이 명령은", _NO_RUN_HINT)
    for t in tokens[2:]:
        if t == "--":
            continue
        if "~" in t and not _git_ancestor_operand(t):
            return _deny("이 명령은", "Git 조상 리비전(HEAD~1 등)만 사용할 수 있다. " + _OUTSIDE_HINT)
        if t.startswith("-"):
            if not _option_ok(tokens[1], t):
                return _deny("git 옵션 %s은(는)" % t, "그 옵션을 빼고 리뷰를 계속하라.")
        elif not _operand_ok(t):
            return _deny("이 명령은", _OUTSIDE_HINT)
    return None


def _bump(prefix, session_id, state_dir):
    """Add one to the session's counter file `<prefix>-<session>.json` and return the new count."""
    os.makedirs(state_dir, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")
    with open(os.path.join(state_dir, "%s-%s.json" % (prefix, safe)), "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        raw = f.read()
        try:
            count = int(json.loads(raw)["count"]) if raw.strip() else 0
        except (ValueError, KeyError, TypeError):
            count = 0
        count += 1
        f.seek(0)
        f.truncate()
        f.write(json.dumps({"count": count}))
        return count


def _session_marker(state_dir, marker, session_id):
    return os.path.join(state_dir, marker + "-" + hashlib.sha256(
        (session_id or "").encode()).hexdigest())


def _mark_stop(state_dir, marker, session_id):
    # Global marker for runner diagnostics, session-local marker for the guard.
    open(_session_marker(state_dir, marker, session_id), "a").close()
    open(os.path.join(state_dir, marker), "a").close()


def _call_key(event):
    """Short hash of the call's identity: tool name + tool input as canonical JSON, with the
    whitespace of a Bash command collapsed."""
    inp = event.get("tool_input")
    if not isinstance(inp, dict):
        inp = {}
    if isinstance(inp.get("command"), str):
        inp = dict(inp, command=" ".join(inp["command"].split()))
    blob = json.dumps({"tool": event.get("tool_name"), "input": inp}, sort_keys=True,
                      ensure_ascii=False, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:12]


def check_denials(reason, event, state_dir, repeat_limit, total_limit):
    """Count one rule denial for the session: `reason` until the same call has been denied
    `repeat_limit` times or `total_limit` denials of any kind have happened, then
    DENY_STOP_REASON (and DENY_STOP_FILE) for that and every later denial."""
    key = _call_key(event)
    os.makedirs(state_dir, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", event.get("session_id") or "unknown")
    with open(os.path.join(state_dir, "denied-%s.json" % safe), "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        raw = f.read()
        try:
            data = json.loads(raw) if raw.strip() else {}
            total = int(data["count"])
            seen = {str(k): int(v) for k, v in data["seen"].items()}
        except (ValueError, KeyError, TypeError, AttributeError):
            total, seen = 0, {}
        total += 1
        seen[key] = seen.get(key, 0) + 1
        f.seek(0)
        f.truncate()
        f.write(json.dumps({"count": total, "seen": seen}))
    if seen[key] < repeat_limit and total <= total_limit:
        return reason
    _mark_stop(state_dir, DENY_STOP_FILE, event.get("session_id"))
    return DENY_STOP_REASON


def check_budget(session_id, state_dir, budget):
    """Count atomically. Every overrun is denied, never terminate the session."""
    count = _bump("budget", session_id, state_dir)
    if count >= budget:
        _mark_stop(state_dir, STOP_FILE, session_id)
    if count <= budget:
        return None
    return STOP_REASON


def check_time(env):
    """TIME_STOP_REASON (and TIME_STOP_FILE) once the epoch time in AI_REVIEW_STOP_AT has
    passed; a missing or empty value means no time stop."""
    stop_at = env.get("AI_REVIEW_STOP_AT")
    if not stop_at or time.time() < float(stop_at):
        return None
    state_dir = env["AI_REVIEW_STATE_DIR"]
    os.makedirs(state_dir, exist_ok=True)
    open(os.path.join(state_dir, TIME_STOP_FILE), "a").close()
    return TIME_STOP_REASON


def decide(event, env):
    tool = event.get("tool_name")
    if tool == ANSWER_TOOL:
        return None
    stop = check_time(env)
    if stop:
        return stop
    if tool not in EXPLORE_TOOLS:
        return None
    state = env["AI_REVIEW_STATE_DIR"]
    sid = event.get("session_id")
    # Once exploration is closed, even an invalid/parallel call cannot reopen it.
    if os.path.exists(_session_marker(state, STOP_FILE, sid)):
        return STOP_REASON
    if os.path.exists(_session_marker(state, DENY_STOP_FILE, sid)):
        return DENY_STOP_REASON
    inp = event.get("tool_input") or {}
    root = env["AI_REVIEW_REPO_ROOT"]
    reason = None
    if tool == "Read":
        reason = check_path(inp.get("file_path"), root)
    elif tool == "Grep":
        reason = check_path(inp.get("path"), root)
    elif tool == "Glob":
        reason = check_path(inp.get("path"), root)
        if reason is None and inp.get("pattern"):
            reason = check_glob_pattern(inp["pattern"])
    else:
        reason = check_bash(inp.get("command") or "")
    if reason is None:
        missing = missing_path(tool, inp, root)
        if missing:
            reason = _deny("존재하지 않는 경로는", _missing_hint(missing, root))
    if reason:
        repeat = int(env.get("AI_REVIEW_DENY_REPEAT_LIMIT", "3"))
        total = int(env.get("AI_REVIEW_DENY_TOTAL_LIMIT", "20"))
        return check_denials(reason, event, env["AI_REVIEW_STATE_DIR"], repeat, total)
    budget = int(env.get("AI_REVIEW_EXPLORE_BUDGET", "6"))
    return check_budget(event.get("session_id", ""), env["AI_REVIEW_STATE_DIR"], budget)


def _audit(state_dir, event, decision, reason):
    try:
        os.makedirs(state_dir, exist_ok=True)
        rec = {"ts": time.time(), "session_id": event.get("session_id"),
               "tool": event.get("tool_name"), "input": event.get("tool_input"),
               "decision": decision, "reason": reason}
        with open(os.path.join(state_dir, "guard-audit.jsonl"), "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def output(reason):
    """Deny only exploration. A parallel batch must never abort StructuredOutput."""
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": _STOPS.get(reason, reason)}}


def _feedback(event, env):
    """Post-tool feedback, not a permission decision. IDs link recovery to real results."""
    tool, tid, sid = (event.get(k) for k in ("tool_name", "tool_use_id", "session_id"))
    if tool not in EXPLORE_TOOLS or not isinstance(tid, str) or not tid or not sid:
        return None
    kind = event["hook_event_name"]
    state = env["AI_REVIEW_STATE_DIR"]
    marker = os.path.join(state, "tool-failure-" + hashlib.sha256(sid.encode()).hexdigest())
    if kind == "PostToolUseFailure":
        missing = missing_path(tool, event.get("tool_input"), env["AI_REVIEW_REPO_ROOT"])
        if missing:
            text = _missing_hint(missing, env["AI_REVIEW_REPO_ROOT"])
        else:
            os.makedirs(state, exist_ok=True)
            with open(marker, "a"):
                pass
            text = ("탐색 호출 실패 참조 ID: %s. 오류 원인을 확인하고 필요한 근거만 다른 인자나 "
                    "Read/Grep/Glob/읽기 전용 git으로 확보하라. 동일 호출을 반복할 필요는 없다. "
                    "대체 호출로 확인했다면 최종 evidence_recoveries에 실패 ID, 성공 ID와 "
                    "확인한 사실을 기록하라. 필수 근거가 여전히 없으면 essential_context_missing을 "
                    "true로 보고하라." % tid)
            if tool == "Bash" and env.get("AI_REVIEW_REVISION_HINT") and any(
                    msg in str(event.get("error", "")).lower() for msg in
                    ("bad revision", "unknown revision", "ambiguous argument", "bad object")):
                text += "\n" + env["AI_REVIEW_REVISION_HINT"]
    elif os.path.isfile(marker):
        text = "탐색 성공 참조 ID: %s. 실패한 검증의 대체 근거로 실제 사용한 경우에만 참조하라." % tid
    else:
        text = ""
    # The last permitted call can be enough; tell the model to answer without
    # requiring it to waste a turn attempting one more call.
    if os.path.isfile(_session_marker(state, STOP_FILE, sid)):
        text = (text + "\n" + BUDGET_REASON).strip()
    elif os.path.isfile(_session_marker(state, DENY_STOP_FILE, sid)):
        text = (text + "\n" + DENY_REASON).strip()
    if not text:
        return None
    return {"hookSpecificOutput": {"hookEventName": kind, "additionalContext": text}}


def main():
    event = {}
    try:
        event = json.loads(sys.stdin.read())
        if not isinstance(event, dict):
            raise ValueError("event not an object")
        if event.get("hook_event_name") in ("PostToolUse", "PostToolUseFailure"):
            try:
                feedback = _feedback(event, os.environ)
                if feedback:
                    print(json.dumps(feedback, ensure_ascii=False))
            except Exception:
                pass  # Advisory hook; never block or alter a tool result.
            return 0
        reason = decide(event, os.environ)
    except Exception as e:
        reason = "guard error: %s" % type(e).__name__
    state_dir = os.environ.get("AI_REVIEW_STATE_DIR")
    if state_dir:
        _audit(state_dir, event if isinstance(event, dict) else {},
               "stop" if reason in _STOPS else "deny" if reason else "allow", reason)
    if reason:
        print(json.dumps(output(reason), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

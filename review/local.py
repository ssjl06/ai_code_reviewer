"""Pre-push review: run the CI engine in dry-run mode, never publish a review.

Use a clean committed checkout, explicit target ref, and private per-run outputs.
Unlike the low-level CLI, a successful execution is not necessarily an approval.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Optional, List

from review.config import KIT_DIR, load_config
from review.cli_util import parse_overrides
from review.render import parse_state
from review.validate import normalize_state


def _git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                       text=True, timeout=120)
    if p.returncode:
        raise ValueError("git %s failed: %s" % (args[0], p.stderr.strip()))
    return p.stdout.strip()


def _commit(repo, ref):
    return _git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")


def _clean(repo):
    return not _git(repo, "status", "--porcelain", "--untracked-files=all",
                    "--ignore-submodules=none")


def _env():
    env = dict(os.environ)
    url, key = "AI_REVIEW_LLM_BASE_URL", "AI_REVIEW_LLM_API_KEY"
    if not env.get(url) and not env.get(key):
        # Only a complete explicitly configured session pair; never mix credentials
        # across endpoints or fall back to the public Anthropic service.
        session_url = env.get("ANTHROPIC_BASE_URL")
        session_key = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")
        if session_url and session_key:
            env[url], env[key] = session_url, session_key
    if not env.get(url) or not env.get(key):
        raise ValueError("configure AI_REVIEW_LLM_BASE_URL and AI_REVIEW_LLM_API_KEY "
                         "(or both ANTHROPIC_BASE_URL and session token) for the approved endpoint")
    for name in ("AI_REVIEW_BOT_PAT", "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_STEP_SUMMARY"):
        env.pop(name, None)
    return env


def _read(path):
    with path.open(encoding="utf-8") as f:
        value = json.load(f)
    if not isinstance(value, dict):
        raise ValueError("expected JSON object: %s" % path.name)
    return value


def _write(path, value):
    with path.open("w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.write("\n")


def _policy_id(args, env):
    """Prevent incremental reuse after a policy, model, endpoint or metadata change."""
    cfg = load_config(args.config, parse_overrides(args.set))
    digest = hashlib.sha256(json.dumps(
        [cfg, env.get("AI_REVIEW_MODEL") or cfg["model"], env["AI_REVIEW_LLM_BASE_URL"],
         args.pr_title, args.pr_description], sort_keys=True).encode("utf-8"))
    for sub in ("review", "agent", "config"):
        for path in sorted((Path(KIT_DIR) / sub).rglob("*")):
            if path.is_file() and path.suffix in (".py", ".md", ".json"):
                digest.update(str(path.relative_to(KIT_DIR)).encode("utf-8") + b"\0")
                digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _previous(directory, repo, base, head, policy):
    """Reuse only an explicit earlier local run of this checkout and target."""
    old = _read(directory / "local-result.json")
    if (old.get("repo") != str(repo) or old.get("base") != base
            or old.get("policy") != policy
            or old.get("event") not in ("APPROVE", "REQUEST_CHANGES", "COMMENT")):
        raise ValueError("previous run must be a valid review of this checkout, base and review policy/metadata; "
                         "omit --previous-run for a full review")
    state = normalize_state(parse_state(_read(directory / "review.json")["body"]))
    if not state or state["sha"] != old.get("head"):
        raise ValueError("previous run has no valid state marker")
    if state["sha"] == head:
        raise ValueError("HEAD is unchanged; omit --previous-run for a fresh full review")
    # Do not silently reuse a ledger from an unrelated or amended branch.
    if _git(repo, "merge-base", state["sha"], head) != state["sha"]:
        raise ValueError("previous reviewed HEAD is not an ancestor; run a full review")
    return state


def _out_dir(repo):
    temp = Path(tempfile.gettempdir()).resolve()
    if temp == repo or repo in temp.parents:
        raise ValueError("set TMPDIR outside the checkout")
    return Path(tempfile.mkdtemp(prefix="ai-review-", dir=str(temp)))


def _result(out, repo, base, head, args, rc, policy):
    result = {"repo": str(repo), "base": base, "head": head,
              "policy": policy,
              "event": "NO_RESULT", "exit_code": 4, "engine_exit_code": rc,
              "out_dir": str(out)}
    if args.previous_run:
        result["previous_run"] = str(args.previous_run.resolve())
    try:
        if not _clean(repo) or _commit(repo, "HEAD") != head or _commit(repo, args.base) != base:
            result["reason"] = "checkout or target ref changed during review; rerun"
        elif rc:
            result.update(reason="review engine failed", exit_code=2 if rc == 2 else 1)
        else:
            snapshot = _read(out / "open-issues.json")
            payload = _read(out / "review.json")
            event = snapshot.get("event")
            if (snapshot.get("head") != head or event != payload.get("event")
                    or event not in ("APPROVE", "REQUEST_CHANGES", "COMMENT")):
                raise ValueError("mismatched review artifacts")
            if event == "APPROVE" and not (snapshot.get("complete") is True
                                           and snapshot.get("approvable") is True):
                raise ValueError("incomplete approval artifact")
            result.update(event=event, exit_code={"APPROVE": 0, "REQUEST_CHANGES": 3,
                                                   "COMMENT": 4}[event],
                          counts=snapshot["counts"], complete=snapshot["complete"],
                          approvable=snapshot["approvable"], mode=snapshot["mode"],
                          coverage=snapshot.get("coverage"))
    except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
        result["reason"] = ("no valid fresh result; check engine logs, "
                            "or rerun without --previous-run if skipped")
    _write(out / "local-result.json", result)
    print("LOCAL_REVIEW_RESULT " + json.dumps(result, ensure_ascii=False), flush=True)
    return result["exit_code"]


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", default=".", help="developer checkout")
    p.add_argument("--base", required=True, help="local ref of intended PR target (e.g. origin/main)")
    p.add_argument("--config", help="same extra config as CI")
    p.add_argument("--set", action="append", default=[], metavar="KEY=JSON")
    p.add_argument("--pr-title", default="", help="planned PR title")
    p.add_argument("--pr-description", default="", help="planned PR description")
    p.add_argument("--previous-run", type=Path, help="earlier local output directory; opt-in incremental review")
    args = p.parse_args(argv)
    try:
        repo = Path(_git(args.repo, "rev-parse", "--show-toplevel")).resolve()
        head, base = _commit(repo, "HEAD"), _commit(repo, args.base)
        _git(repo, "merge-base", base, head)  # fail early for an unrelated/shallow checkout
        if not _clean(repo):
            raise ValueError("working tree/index is dirty; commit your intended changes locally first")
        env = _env()
        policy = _policy_id(args, env)
        state = (_previous(args.previous_run, repo, base, head, policy)
                 if args.previous_run else None)
        out = _out_dir(repo)
        cmd = [sys.executable, "-E", "-s", "-B", "-m", "review", "--dry-run",
               "--repo", str(repo), "--base", base, "--head", head, "--out-dir", str(out),
               "--pr-title=" + args.pr_title, "--pr-description=" + args.pr_description]
        if args.config:
            cmd += ["--config", str(Path(args.config).resolve())]
        for override in args.set:
            cmd += ["--set=" + override]
        if state is not None:
            path = out / "previous-state.json"
            _write(path, state)
            cmd += ["--state-file", str(path)]
        print("Local review: base=%s head=%s artifacts=%s" % (base, head, out), flush=True)
        rc = subprocess.run(cmd, cwd=KIT_DIR, env=env).returncode
        return _result(out, repo, base, head, args, rc, policy)
    except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as e:
        print("local-review: error: %s" % e, file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())

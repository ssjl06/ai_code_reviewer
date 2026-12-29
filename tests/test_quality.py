import time
import contextlib
import io
import json
import tempfile
from pathlib import Path
import unittest
from unittest import mock

from review.aggregate import merge
from review.config import load_config
from review.diff_split import parse_unified_diff
from review.gitutil import git
from review.quality_context import describe_pr, enabled, shared_context
from review.quality import review_chunks
from review.quality_audit import emit
from tests.test_integration_quality import audit_rows
from review.quality_session import normalize_context, normalize_verification
from review.quality_evidence import HeadEvidence, changed_excerpt
from review.quality_verify import _index, _prompt, apply_decisions, candidates, high_risk


def finding(sev="minor", line=1, **kwargs):
    return dict({"file": "a.c", "line": line, "severity": sev, "confidence": 90,
                 "category": "bug", "title": "제목", "detail": "근거"}, **kwargs)


def result(findings, status="ok"):
    return {"index": 0, "status": status, "output": {"summary": "원래 지적",
            "findings": findings, "previous_findings": [{"id": "old", "status": "open"}],
            "diff_reviewed": status == "ok", "incomplete_reason": None}}


class QualityTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(overrides={"quality_min_changed_lines": 1, "quality_mode": "enforce"})
        self.changed = {"a.c": {1, 2, 3, 4}}
        self.chunks = [{"index": 0, "files": ["a.c"]}]
        self.ev = HeadEvidence(".", "HEAD", {"a.c": ["if (x == 2) return;", "other_line();"]},
                               self.cfg, time.monotonic() + 10)

    def test_config_validation(self):
        for key, value in [("quality_mode", "wrong"), ("quality_batch_size", 0),
                           ("quality_context_chars", True), ("quality_max_candidates", 10000)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                load_config(overrides={key: value})

    def test_full_pr_manifest_deletions_renames_and_bound(self):
        diff = ("diff --git a/a.c b/a.c\n--- a/a.c\n+++ b/a.c\n@@ -1 +1 @@ func\n-old();\n+new();\n"
                "diff --git a/old.c b/new.c\nrename from old.c\nrename to new.c\n"
                "diff --git a/gone.c b/gone.c\ndeleted file mode 100644\n--- a/gone.c\n+++ /dev/null\n"
                "@@ -1 +0,0 @@\n-deleted();\n")
        data = describe_pr(parse_unified_diff(diff), self.cfg)
        self.assertEqual((data["totals"]["added"], data["totals"]["removed"]), (1, 2))
        self.assertEqual(data["totals"]["status_counts"], {"M": 1, "R": 1, "D": 1})
        self.assertIn("old.c", shared_context(data, None))
        self.assertTrue(enabled(data, self.cfg))
        self.assertFalse(enabled(data, dict(self.cfg, quality_min_changed_lines=4)))
        self.assertFalse(enabled(data, dict(self.cfg, quality_mode="off")))
        more = parse_unified_diff("".join(diff.replace("a.c", "n%d.c" % n) for n in range(50)))
        small = describe_pr(more, dict(self.cfg, quality_context_chars=1000))
        self.assertGreater(small["omitted_files"], 0)
        self.assertEqual(len(small["files"]) + small["omitted_files"], small["totals"]["text_files"])

    def test_suppress_only_verified_refutation_and_low_risk_speculation(self):
        rs = [result([finding("major"), finding("minor", 2), finding("critical", 3),
                      finding("major", 4, same_as="old")])]
        cs = candidates(rs, self.chunks, self.changed, self.cfg)
        self.assertEqual([c["id"] for c in cs], ["c1-f3", "c1-f1", "c1-f2"])
        ds = {"c1-f1": {"level": "refuted", "reason": "호출 규약", "evidence": [
                  {"file": "a.c", "line": 1, "quote": "if (x == 2) return;"}]},
              "c1-f2": {"level": "speculative", "reason": "취향", "evidence": []},
              "c1-f3": {"level": "speculative", "reason": "불확실", "evidence": []}}
        out, audit = apply_decisions(rs, cs, ds, self.ev, self.cfg)
        self.assertEqual([x["line"] for x in out[0]["output"]["findings"]], [3, 4])
        self.assertEqual(rs[0]["output"]["previous_findings"], out[0]["output"]["previous_findings"])
        self.assertEqual(out[0]["status"], rs[0]["status"])
        self.assertEqual(sum(d["suppressed"] for d in audit), 2)
        self.assertNotIn("원래 지적", out[0]["output"]["summary"])
        self.assertEqual(len(rs[0]["output"]["findings"]), 4)
        shadow, log = apply_decisions(rs, cs, ds, self.ev, dict(self.cfg, quality_mode="shadow"))
        self.assertEqual(shadow, rs)
        self.assertEqual(sum(d["suppressed"] for d in log), 0)

    def test_small_pr_high_risk_selection_matches_blocking_rule(self):
        for f, expected in ((finding("major", confidence=79), False),
                            (finding("major", confidence=80), True),
                            (finding("critical", confidence=50), True),
                            (finding("minor", category="security", confidence=50), True),
                            (finding("minor", confidence=100), False)):
            with self.subTest(finding=f):
                self.assertEqual(high_risk({"finding": f}, self.cfg), expected)
        custom = dict(self.cfg, block_severities=["minor"], block_confidence=90)
        self.assertTrue(high_risk({"finding": finding("minor")}, custom))

    def test_forged_missing_duplicate_and_security_stay(self):
        rs = [result([finding("major"), finding("minor", 2, category="security"), finding("minor", 3)])]
        cs = candidates(rs, self.chunks, self.changed, self.cfg)
        raw = {"decisions": [
            {"id": "c1-f1", "level": "refuted", "reason": "x", "evidence": [
                {"file": "a.c", "line": 1, "quote": "if (x == 9) return;"}]},
            {"id": "c1-f2", "level": "speculative", "reason": "x", "evidence": []},
            {"id": "c1-f3", "level": "speculative", "reason": "x", "evidence": []},
            {"id": "c1-f3", "level": "speculative", "reason": "x", "evidence": []},
            {"id": "unknown", "level": "speculative", "reason": "x", "evidence": []}]}
        ds = _index(normalize_verification(raw), cs)
        self.assertEqual(set(ds), {"c1-f1", "c1-f2"})
        out, audit = apply_decisions(rs, cs, ds, self.ev, self.cfg)
        self.assertEqual(out, rs)
        self.assertFalse(any(a["suppressed"] for a in audit))

    def test_partial_review_never_approves(self):
        rs = [result([finding()], status="partial")]
        cs = candidates(rs, self.chunks, self.changed, self.cfg)
        out, _ = apply_decisions(rs, cs, {"c1-f1": {"level": "speculative", "reason": "x", "evidence": []}},
                                 self.ev, self.cfg)
        verdict = merge(out, self.cfg, [], self.changed, False)
        self.assertEqual(verdict["event"], "COMMENT")
        self.assertFalse(verdict["complete"])

    def test_normalizer_refuses_malformed_context_and_evidence(self):
        self.assertIsNone(normalize_context({"summary": "a"}))
        invalid = normalize_verification({"decisions": [
            {"id": "x", "level": "refuted", "reason": "x", "evidence": [
                {"file": "a.c", "line": True, "quote": "line"}]}]})
        self.assertTrue(invalid["decisions"][0]["invalid"])
        self.assertFalse(self.ev.valid([{"file": "../a.c", "line": 1, "quote": "line"}]))
        self.assertFalse(self.ev.valid([]))

    def test_path_and_scope_filter(self):
        rs = [result([finding(file="b/a.c"), finding(line=20), finding(file="no.c"),
                      finding(confidence=1), finding(same_as="old")])]
        cs = candidates(rs, self.chunks, self.changed, self.cfg)
        self.assertEqual([(x["id"], x["finding"]["file"]) for x in cs], [("c1-f1", "a.c")])

    def test_exact_existing_issue_link_not_verification_candidate(self):
        rs = [result([finding("major"), finding("critical", 1)])]
        prior = [{"id": "old", "file": "a.c", "line": 1, "title": "제목",
                  "severity": "major", "status": "open"}]
        cs = candidates(rs, self.chunks, self.changed, self.cfg, prior)
        self.assertEqual([c["id"] for c in cs], ["c1-f2"])

    def test_whole_file_deletion_uses_old_diff_not_head_evidence(self):
        deleted = {"status": "D", "text": "deleted file mode 100644\n@@ -1,100 +0,0 @@\n"
                   + "".join("-def_%d\n" % n for n in range(1, 101))}
        f = finding("major", line=85)
        cs = candidates([result([f])], self.chunks, {"a.c": {85}}, self.cfg,
                        [dict(f, id="old", status="open", pre="resolved")], {"a.c": "LEFT"})
        prompt = _prompt(cs, "", {}, {"a.c": deleted}, {})
        self.assertIn('"side": "LEFT"', prompt)
        self.assertIn('"head_lines": []', prompt)
        self.assertIn("-def_85", prompt)
        self.assertNotIn("-def_1\\n", prompt)
        self.assertNotIn("-def_100", prompt)

    def test_unchanged_caller_evidence_is_read_from_pinned_commit(self):
        with tempfile.TemporaryDirectory() as repo:
            git(repo, "init", "-q")
            path = Path(repo) / "caller.c"
            original = "if (length < 2) return;"
            path.write_text(original + "\n", encoding="utf-8")
            git(repo, "add", "caller.c")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "base")
            head = git(repo, "rev-parse", "HEAD").strip()
            path.write_text("if (length < 99) return;\n", encoding="utf-8")
            ev = HeadEvidence(repo, head, {}, self.cfg, time.monotonic() + 10)
            self.assertTrue(ev.valid([{"file": "caller.c", "line": 1, "quote": original}]))
            self.assertFalse(ev.valid([{"file": "caller.c", "line": 1, "quote": "if (length < 99) return;"}]))

    def test_diff_excerpt_covers_before_after_and_is_bounded(self):
        f = {"text": "diff --git a/a.c b/a.c\n@@ -1,100 +1,100 @@ fun\n"
                     + "".join(" same%d\n" % n for n in range(49))
                     + "-old_call();\n+new_call();\n"
                     + "".join(" same%d\n" % n for n in range(50, 100))}
        text = changed_excerpt(f, 50)
        self.assertIn("-old_call();", text)
        self.assertIn("+new_call();", text)
        self.assertIn("earlier rows omitted", text)
        self.assertNotIn("same99", text)
        self.assertLess(len(text), 5000)

    def test_audit_write_failure_cannot_drop_a_finding(self):
        rs = [result([finding("major")])]
        filtered = [result([])]
        decisions = [{"id": "c1-f1", "finding": finding("major"), "suppressed": True,
                      "verification": {"level": "refuted", "reason": "caller checks length",
                                       "evidence": [{"file": "a.c", "line": 1, "quote": "new"}]},
                      "disposition": "suppress_refuted"}]
        files = parse_unified_diff("diff --git a/a.c b/a.c\n@@ -1 +1 @@\n-old\n+new\n")
        cfg = dict(self.cfg, quality_session_s=1)
        with tempfile.TemporaryDirectory() as work, \
             mock.patch("review.quality.verify", return_value=(filtered, decisions)), \
             mock.patch("review.quality.build_prompt", return_value="p"), \
             mock.patch("review.quality._write_audit", return_value=False), \
             contextlib.redirect_stdout(io.StringIO()) as log:
            out, audit = review_chunks(self.chunks, {"rules": {}, "pr_title": ""},
                                       {"pr_files": files}, cfg, {"work": work}, {}, "head",
                                       time.monotonic() + 120, lambda *args: rs)
        self.assertEqual(out, rs)
        self.assertEqual(audit["suppressed"], 0)
        self.assertEqual(audit["error"], "audit write failed")
        rows, summary = audit_rows(log.getvalue())
        self.assertFalse(rows[0]["suppressed"])
        self.assertEqual(rows[0]["outcome"], "kept_audit_failure")
        self.assertEqual(summary["would_suppress"], 1)
        self.assertEqual(summary["suppressed"], 0)
        self.assertFalse(summary["artifact_written"])
        self.assertIn("게시 제외 0", log.getvalue())

    def test_unexpected_verifier_exception_still_logs_candidates(self):
        rs = [result([finding("major")])]
        files = parse_unified_diff("diff --git a/a.c b/a.c\n@@ -1 +1 @@\n-old\n+new\n")
        cfg = dict(self.cfg, quality_session_s=1)
        with tempfile.TemporaryDirectory() as work, \
             mock.patch("review.quality.verify", side_effect=RuntimeError("unexpected")), \
             mock.patch("review.quality.build_prompt", return_value="p"), \
             contextlib.redirect_stdout(io.StringIO()) as log:
            out, audit = review_chunks(self.chunks, {"rules": {}, "pr_title": ""},
                                       {"pr_files": files, "changed": self.changed, "previous": []},
                                       cfg, {"work": work}, {}, "head", time.monotonic() + 120,
                                       lambda *args: rs)
        self.assertEqual(out, rs)
        self.assertEqual(audit["error"], "RuntimeError")
        rows, summary = audit_rows(log.getvalue())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["finding"], finding("major"))
        self.assertIsNone(rows[0]["verification"])
        self.assertEqual(rows[0]["outcome"], "kept_no_valid_verification")
        self.assertEqual(summary["levels"]["missing"], 1)
        self.assertEqual(summary["kept"], 1)

    def test_audit_preserves_long_text_and_escapes_log_injection(self):
        # Include fake workflow commands, Unicode line separators, bidi and a lone surrogate.
        detail = "원래 지적 " * 600 + "\n::error::forged\r\x1b[31m\u2028\u0085\u202e\ud800"
        reason = "검증 사유 " * 140 + "\n::group::forged"
        record = {"id": "c1-f1", "finding": finding(detail=detail, suggestion="수정 제안"),
                  "verification": {"level": "refuted", "reason": reason,
                                   "evidence": [{"file": "a.c", "line": 1, "quote": "raw-code-quote"}]},
                  "disposition": "suppress_refuted", "suppressed": True}
        audit = {"mode": "enforce", "decisions": [record], "would_suppress": 1, "suppressed": 1}
        with contextlib.redirect_stdout(io.StringIO()) as log:
            emit(audit, "head", True)
        text = log.getvalue()
        self.assertEqual(len(text.splitlines()), 2)
        self.assertNotIn("raw-code-quote", text)
        self.assertNotIn("\n::", text)
        self.assertNotIn("\x1b", text)
        rows, summary = audit_rows(text)
        self.assertEqual(rows[0]["finding"], record["finding"])
        self.assertEqual(rows[0]["verification"]["reason"], reason)
        self.assertEqual(rows[0]["verification"]["evidence"], [{"file": "a.c", "line": 1}])
        self.assertEqual(summary["levels"]["refuted"], 1)
        self.assertEqual(summary["outcomes"]["suppress_refuted"], 1)

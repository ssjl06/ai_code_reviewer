"""Local wrapper uses the real review CLI, with no Github calls or checkout writes."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import unittest

from tests.fakes import make_wrapper
from tests.test_install import InstallBase, git


class LocalTest(InstallBase):
    def setUp(self):
        super().setUp()
        self.install("--with-local-review-skill")
        self.BASE = self.commit("install kit")
        self.write("src/k.cu", "int k(int *p) {\n  return p[1];\n}\n")
        self.HEAD = self.commit("feature")
        self.env = dict(os.environ, AI_REVIEW_LLM_BASE_URL="http://internal.invalid",
                        AI_REVIEW_LLM_API_KEY="test-secret", TMPDIR=self.tmp,
                        GITHUB_STEP_SUMMARY=os.path.join(self.tmp, "summary"),
                        GITHUB_API_URL="http://127.0.0.1:1", GITHUB_REPOSITORY="o/r",
                        AI_REVIEW_BOT_PAT="bot-secret", AI_REVIEW_BOT_NAME="bot")
        self.env.pop("AI_REVIEW_MODEL", None)
        self.bin_dir = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin_dir)

    def commit(self, msg):
        git(self.T, "add", "-A")
        git(self.T, "commit", "-qm", msg)
        return git(self.T, "rev-parse", "HEAD")

    def run_local(self, scenario, *args, code=0, env=None, base=None):
        binary, self.calls = make_wrapper(self.bin_dir, scenario)
        p = subprocess.run([sys.executable, "-E", "-s", "-B", "-m", "review.local",
                            "--repo", self.T, "--base", base or self.BASE,
                            "--set", "claude_bin=" + binary, *args], cwd=self.kit_dst,
                           env=self.env if env is None else env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        self.assertNotIn("test-secret", p.stdout + p.stderr)
        self.assertNotIn("bot-secret", p.stdout + p.stderr)
        result_lines = [s for s in p.stdout.splitlines() if s.startswith("LOCAL_REVIEW_RESULT ")]
        self.result = json.loads(result_lines[-1].split(" ", 1)[1]) if result_lines else None
        if self.result:
            self.out = Path(self.result["out_dir"])
            self.assertEqual(self.out.stat().st_mode & 0o777, 0o700)
            self.assertEqual(self.out.parent, Path(self.tmp))
            self.assertEqual(json.loads((self.out / "local-result.json").read_text()), self.result)
        self.assertFalse(os.path.exists(self.env["GITHUB_STEP_SUMMARY"]))
        return p

    def snapshot(self):
        return json.loads((self.out / "open-issues.json").read_text())

    def test_full_approval_metadata_and_no_writes(self):
        self.run_local("silent", "--pr-title", "test title", "--pr-description", "test description")
        self.assertEqual(self.result["event"], "APPROVE")
        self.assertEqual(self.result["head"], self.HEAD)
        self.assertEqual(self.result["base"], self.BASE)
        self.assertEqual(self.snapshot()["counts"]["remaining"], 0)
        self.assertEqual(git(self.T, "status", "--porcelain"), "")
        self.assertEqual(git(self.T, "rev-parse", "HEAD"), self.HEAD)
        calls = [json.loads(line) for line in Path(self.calls).read_text().splitlines()]
        self.assertIn("test title", calls[0]["stdin"])
        self.assertNotIn("AI_REVIEW_BOT_PAT", calls[0]["env_keys"])
        self.assertEqual(calls[0]["effort"], "high")

    def test_effort_override_reaches_local_review(self):
        self.run_local("silent", "--set", "review_effort=low")
        calls = [json.loads(line) for line in Path(self.calls).read_text().splitlines()]
        self.assertEqual([c["effort"] for c in calls], ["low", "low"])

    def test_unsupported_effort_rejected_locally_before_model_call(self):
        p = self.run_local("silent", "--set", "review_effort=medium", code=2)
        self.assertIn("review_effort=medium requires unsupported effort", p.stderr)
        self.assertIsNone(self.result)
        self.assertFalse(os.path.exists(self.calls))

    def test_backend_can_explicitly_enable_medium(self):
        self.run_local("silent", "--set", "review_effort=medium",
                       "--set", 'effort_supported_levels=["low","medium","high","xhigh","max"]')
        calls = [json.loads(line) for line in Path(self.calls).read_text().splitlines()]
        self.assertEqual([c["effort"] for c in calls], ["medium", "low"])

    def test_blocker_and_incremental_ledger(self):
        self.run_local("blocking", code=3)
        self.assertEqual(self.result["event"], "REQUEST_CHANGES")
        previous = self.out
        issue_id = self.snapshot()["issues"][0]["id"]
        self.write("src/u.cu", "int unrelated = 42;\n")
        self.commit("another file")
        self.run_local("silent", "--previous-run", str(previous), code=3)
        self.assertEqual(self.result["mode"], "incremental")
        self.assertEqual(self.snapshot()["counts"]["new"], 0)
        self.assertEqual(self.snapshot()["counts"]["remaining"], 1)
        self.assertEqual(self.snapshot()["issues"][0]["id"], issue_id)
        self.assertNotEqual(previous, self.out)

    def test_large_diff_quality_pipeline_and_metadata(self):
        self.write("src/caller.cu", "int call(int *p, int n) {\n  if (n < 2) return 0;\n  return k(p);\n}\n")
        self.write("src/bug.cu", "int *p = nullptr;\nint bad = *p;\n")
        self.write("src/u.cu", "int unrelated = 42;\n")
        self.commit("larger change")
        p = self.run_local("quality", "--pr-title", "test title", "--pr-description", "test description",
                       "--set", "quality_min_changed_lines=1", "--set", "quality_mode=enforce",
                       "--set", "chunk_max_tokens=90", code=3)
        audit = json.loads((self.out / "quality.json").read_text())
        self.assertTrue(audit["enabled"])
        self.assertEqual(audit["suppressed"], 2)
        from tests.test_integration_quality import audit_rows
        rows, summary = audit_rows(p.stdout)
        self.assertEqual(len(rows), 3)
        self.assertEqual(summary["suppressed"], 2)
        self.assertEqual(summary["kept"], 1)
        self.assertEqual(summary["head"], self.result["head"])
        self.assertEqual([i["file"] for i in self.snapshot()["issues"]], ["src/bug.cu"])
        calls = [json.loads(line) for line in Path(self.calls).read_text().splitlines()]
        self.assertEqual(calls[0]["argv"][calls[0]["argv"].index("--agent") + 1], "pr-context")
        self.assertIn("test title", calls[0]["stdin"])
        self.assertIn("test description", calls[0]["stdin"])

    def test_incomplete_is_not_success(self):
        self.run_local("unreviewed", code=4)
        self.assertEqual(self.result["event"], "COMMENT")
        self.assertFalse(self.result["approvable"])

    def test_dirty_is_rejected_before_model(self):
        self.write("untracked.txt", "uncommitted")
        p = self.run_local("silent", code=2)
        self.assertIn("dirty", p.stderr)
        self.assertIsNone(self.result)
        self.assertFalse(Path(self.calls).exists())

    def test_invalid_base_is_rejected(self):
        self.run_local("silent", base="--not-a-ref", code=2)
        self.assertIsNone(self.result)
        self.assertFalse(Path(self.calls).exists())

    def test_session_credentials_and_no_mixed_pair(self):
        env = dict(self.env, ANTHROPIC_BASE_URL="http://internal.invalid",
                   ANTHROPIC_AUTH_TOKEN="test-secret")
        del env["AI_REVIEW_LLM_BASE_URL"]
        self.run_local("silent", env=env, code=2)  # partial explicit pair is rejected
        del env["AI_REVIEW_LLM_API_KEY"]
        self.run_local("silent", env=env)
        self.assertEqual(self.result["event"], "APPROVE")

    def test_incremental_reject_same_head_or_policy_change(self):
        self.run_local("silent")
        previous = str(self.out)
        p = self.run_local("silent", "--previous-run", previous, code=2)
        self.assertIn("unchanged", p.stderr)
        self.write("src/u.cu", "int unrelated = 42;\n")
        self.commit("another file")
        p = self.run_local("silent", "--previous-run", previous, "--set", "quality_mode=off", code=2)
        self.assertIn("policy", p.stderr)

    def test_skipped_incremental_is_not_approval(self):
        self.run_local("blocking", code=3)
        previous = self.out
        self.write(".github/ai-review/README.md", "installed kit docs changed")
        self.commit("excluded change")
        self.run_local("silent", "--previous-run", str(previous), code=4)
        self.assertEqual(self.result["event"], "NO_RESULT")
        self.assertEqual(self.result["previous_run"], str(previous))
        self.assertEqual(json.loads((previous / "open-issues.json").read_text())["counts"]["remaining"], 1)

    def test_checkout_change_invalidates_approval_artifact(self):
        from review.local import _result
        self.run_local("silent")
        self.write("src/k.cu", "modified after review")
        args = SimpleNamespace(base=self.BASE, previous_run=None)
        rc = _result(self.out, Path(self.T), self.BASE, self.HEAD, args, 0, self.result["policy"])
        result = json.loads((self.out / "local-result.json").read_text())
        self.assertEqual(rc, 4)
        self.assertEqual(result["event"], "NO_RESULT")
        self.assertIn("changed", result["reason"])

    def test_no_reviewable_changes_is_not_approval(self):
        self.run_local("silent", base=self.HEAD, code=4)
        self.assertEqual(self.result["event"], "COMMENT")
        self.assertFalse(self.result["approvable"])


class SkillInstallTest(InstallBase):
    def test_opt_in_and_preserves_other_skills(self):
        path = Path(self.T) / ".claude/skills/pre-push-review/SKILL.md"
        self.write(".claude/skills/other/SKILL.md", "existing")
        self.install()
        self.assertFalse(path.exists())
        self.install("--with-local-review-skill")
        original = path.read_text()
        self.assertIn("review.local", original)
        self.install("--with-local-review-skill")
        self.assertEqual(path.read_text(), original)
        self.assertEqual((path.parents[1] / "other/SKILL.md").read_text(), "existing")

        path.write_text("custom")
        old_version = (Path(self.kit_dst) / "VERSION").read_text()
        from tests.test_install import INSTALL
        p = subprocess.run(["bash", INSTALL, "--with-local-review-skill", self.T],
                           capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(path.read_text(), "custom")
        self.assertEqual((Path(self.kit_dst) / "VERSION").read_text(), old_version)


if __name__ == "__main__":
    unittest.main()

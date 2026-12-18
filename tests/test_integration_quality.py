"""End-to-end test through the actual CLI, fake Claude sessions, and fake GHES."""
import json
import os

from review.render import parse_state
from tests.test_integration import IntegrationBase

CALLER = "int call(int *p, int n) {\n  if (n < 2) return 0;\n  return k(p);\n}\n"
BUG = "int *p = nullptr;\nint bad = *p;\n"


class QualityIntegrationTest(IntegrationBase):
    def _prepare(self, bug=False):
        files = {"src/caller.cu": CALLER}
        if bug:
            files["src/bug.cu"] = BUG
        self.gh.head = self.add_commit(files)

    def _run(self, scenario="quality", mode="enforce"):
        # Tiny threshold only for this small fixture; chunks are separate.
        self.assertEqual(self.run_main(scenario, "--repo", self.R, "--pr", "1",
                                       "--set", "quality_min_changed_lines=1",
                                       "--set", "quality_mode=" + mode,
                                       "--set", "chunk_max_tokens=90"), 0)
        with open(os.path.join(self.tmp, "ai-review", "quality.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_refutes_false_positive_and_keeps_real_defect(self):
        self._prepare(bug=True)
        audit = self._run()
        posted = self.gh.posted[-1]
        self.assertEqual(posted["event"], "REQUEST_CHANGES")
        self.assertEqual([x["path"] for x in posted["comments"]], ["src/bug.cu"])
        self.assertEqual(audit["suppressed"], 2)
        self.assertEqual([x["file"] for x in parse_state(posted["body"])["issues"]], ["src/bug.cu"])
        calls = self.fake_calls()
        agents = [(c["argv"][c["argv"].index("--agent") + 1], c) for c in calls]
        self.assertEqual(agents[0][0], "pr-context")
        self.assertTrue(any(k == "pr-verify" for k, _ in agents))
        for k, c in agents:
            self.assertNotIn("AI_REVIEW_BOT_PAT", c["env_keys"])
            if k == "pr-reviewer":
                self.assertIn("PR 전체 변경 맥락", c["stdin"])
        self.assertEqual(len({c["config_dir"] for k, c in agents}), len(agents))

    def test_shadow_keeps_original_findings(self):
        self._prepare()
        audit = self._run(mode="shadow")
        self.assertEqual(self.gh.posted[-1]["event"], "REQUEST_CHANGES")
        self.assertEqual(audit["would_suppress"], 2)
        self.assertEqual(audit["suppressed"], 0)

    def test_false_positive_only_approves(self):
        self._prepare()
        audit = self._run()
        self.assertEqual(self.gh.posted[-1]["event"], "APPROVE")
        self.assertEqual(audit["suppressed"], 2)
        self.assertEqual(parse_state(self.gh.posted[-1]["body"])["issues"], [])
        self.assertTrue(parse_state(self.gh.posted[-1]["body"])["complete"])

    def test_forged_evidence_keeps_blocker(self):
        self._prepare()
        audit = self._run("quality_forged")
        self.assertEqual(self.gh.posted[-1]["event"], "REQUEST_CHANGES")
        self.assertEqual(audit["suppressed"], 1)

    def test_verifier_failure_keeps_original_findings(self):
        self._prepare()
        audit = self._run("quality_failed")
        self.assertEqual(self.gh.posted[-1]["event"], "REQUEST_CHANGES")
        self.assertEqual(audit["suppressed"], 0)
        self.assertTrue(all(d["disposition"] == "keep_unverified" for d in audit["decisions"]))

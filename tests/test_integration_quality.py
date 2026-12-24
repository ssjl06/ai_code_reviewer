"""End-to-end test through the actual CLI, fake Claude sessions, and fake GHES."""
import json
import os

from review.render import parse_state
from tests.test_integration import IntegrationBase

CALLER = "int call(int *p, int n) {\n  if (n < 2) return 0;\n  return k(p);\n}\n"
BUG = "int *p = nullptr;\nint bad = *p;\n"


def audit_rows(stdout):
    """Recover the exact machine-readable rows from mixed runner output."""
    candidates = [json.loads(line.split("quality-audit candidate ", 1)[1])
                  for line in stdout.splitlines()
                  if line.startswith("[main] quality-audit candidate ")]
    summaries = [json.loads(line.split("quality-audit summary ", 1)[1])
                 for line in stdout.splitlines()
                 if line.startswith("[main] quality-audit summary ")]
    assert len(summaries) == 1, summaries
    return candidates, summaries[0]


class QualityIntegrationTest(IntegrationBase):
    def _prepare(self, bug=False):
        files = {"src/caller.cu": CALLER}
        if bug:
            files["src/bug.cu"] = BUG
        self.gh.head = self.add_commit(files)

    def _run(self, scenario="quality", mode="enforce", *settings):
        # Tiny threshold only for this small fixture; chunks are separate.
        self.assertEqual(self.run_main(scenario, "--repo", self.R, "--pr", "1",
                                       "--set", "quality_min_changed_lines=1",
                                       "--set", "quality_mode=" + mode,
                                       "--set", "chunk_max_tokens=90", *settings), 0)
        with open(os.path.join(self.tmp, "ai-review", "quality.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_refutes_false_positive_and_keeps_real_defect(self):
        self._prepare(bug=True)
        audit = self._run()
        posted = self.gh.posted[-1]
        self.assertEqual(posted["event"], "REQUEST_CHANGES")
        self.assertEqual([x["path"] for x in posted["comments"]], ["src/bug.cu"])
        self.assertEqual(audit["suppressed"], 2)
        rows, summary = audit_rows(self.stdout)
        self.assertEqual(len(rows), 3)
        self.assertEqual(summary["suppressed"], 2)
        self.assertEqual(summary["kept"], 1)
        self.assertEqual(summary["received"], 3)
        self.assertEqual(summary["levels"]["refuted"], 1)
        self.assertEqual(summary["levels"]["speculative"], 1)
        self.assertEqual(summary["levels"]["confirmed"], 1)
        for row, original in zip(rows, audit["decisions"]):
            self.assertEqual(row["id"], original["id"])
            self.assertEqual(row["finding"], original["finding"])
            self.assertEqual(row["verification"]["reason"], original["verification"]["reason"])
            self.assertEqual(row["suppressed"], original["suppressed"])
            self.assertEqual(row["head"], self.gh.head)
        self.assertIn("실행 로그 quality-audit", posted["body"])
        self.assertEqual([x["file"] for x in parse_state(posted["body"])["issues"]], ["src/bug.cu"])
        calls = self.fake_calls()
        agents = [(c["argv"][c["argv"].index("--agent") + 1], c) for c in calls]
        self.assertEqual(agents[0][0], "pr-context")
        self.assertTrue(any(k == "pr-verify" for k, _ in agents))
        for k, c in agents:
            self.assertNotIn("AI_REVIEW_BOT_PAT", c["env_keys"])
            self.assertEqual(c["effort"], "low")
            if k == "pr-reviewer":
                self.assertIn("PR 전체 변경 맥락", c["stdin"])
        self.assertEqual(len({c["config_dir"] for k, c in agents}), len(agents))

    def test_small_pr_verifies_only_high_risk_candidates(self):
        self._prepare(bug=True)
        audit = self._run("quality", "enforce", "--set", "quality_min_changed_lines=1000")
        self.assertEqual(audit["verification_scope"], "high_risk")
        self.assertIsNone(audit["context_analysis"])
        self.assertEqual(len(audit["decisions"]), 2)
        self.assertEqual(audit["suppressed"], 1)
        posted = self.gh.posted[-1]
        self.assertEqual(posted["event"], "REQUEST_CHANGES")
        self.assertEqual({c["path"] for c in posted["comments"]}, {"src/u.cu", "src/bug.cu"})
        agents = [(c["argv"][c["argv"].index("--agent") + 1], c["effort"])
                  for c in self.fake_calls()]
        self.assertEqual(set(agents), {("pr-reviewer", "low"), ("pr-verify", "low")})

    def test_small_clean_pr_runs_only_primary_review(self):
        self._prepare()
        audit = self._run("silent", "shadow", "--set", "quality_min_changed_lines=1000")
        self.assertFalse(audit["enabled"])
        self.assertEqual(self.gh.posted[-1]["event"], "APPROVE")
        self.assertTrue(all("pr-reviewer" in c["argv"] and c["effort"] == "low"
                            for c in self.fake_calls()))

    def test_small_pr_quality_off_bypasses_verifier(self):
        self._prepare()
        audit = self._run("quality", "off", "--set", "quality_min_changed_lines=1000")
        self.assertFalse(audit["enabled"])
        self.assertEqual(self.gh.posted[-1]["event"], "REQUEST_CHANGES")
        self.assertTrue(all("pr-reviewer" in c["argv"] for c in self.fake_calls()))

    def test_small_pr_shadow_does_not_suppress(self):
        self._prepare()
        audit = self._run("quality", "shadow", "--set", "quality_min_changed_lines=1000")
        self.assertEqual(audit["verification_scope"], "high_risk")
        self.assertEqual(audit["would_suppress"], 1)
        self.assertEqual(audit["suppressed"], 0)
        self.assertEqual(self.gh.posted[-1]["event"], "REQUEST_CHANGES")

    def test_small_pr_no_verification_budget_keeps_blocker(self):
        self._prepare()
        audit = self._run("quality", "enforce", "--set", "quality_min_changed_lines=1000",
                          "--set", "quality_verify_budget_s=0")
        self.assertEqual(audit["verification_scope"], "high_risk")
        self.assertEqual(len(audit["decisions"]), 1)
        self.assertEqual(audit["decisions"][0]["disposition"], "keep_unverified")
        self.assertEqual(self.gh.posted[-1]["event"], "REQUEST_CHANGES")
        self.assertTrue(all("pr-reviewer" in c["argv"] for c in self.fake_calls()))

    def test_opt_in_auto_selects_high_only_for_quality_stages(self):
        self._prepare()
        self._run("quality", "enforce", "--set", "effort=auto")
        agents = {(c["argv"][c["argv"].index("--agent") + 1], c["effort"])
                  for c in self.fake_calls()}
        self.assertEqual(agents, {("pr-reviewer", "low"), ("pr-context", "high"),
                                  ("pr-verify", "high")})

    def test_stage_specific_effort_reaches_quality_processes(self):
        self._prepare(bug=True)
        self._run("quality", "enforce", "--set", "effort=low",
                  "--set", "quality_context_effort=xhigh", "--set", "quality_verify_effort=high")
        expected = {"pr-reviewer": "low", "pr-context": "xhigh", "pr-verify": "high"}
        seen = set()
        for c in self.fake_calls():
            agent = c["argv"][c["argv"].index("--agent") + 1]
            seen.add(agent)
            self.assertEqual(c["effort"], expected[agent])
        self.assertEqual(seen, set(expected))

    def test_effort_policy_matches_dry_run_and_pr(self):
        self._prepare()
        settings = ("--set", "review_effort=low", "--set", "quality_context_effort=xhigh")
        self._run("quality", "enforce", *settings)
        def levels(calls):
            return sorted((c["argv"][c["argv"].index("--agent") + 1], c["effort"]) for c in calls)
        pr = levels(self.fake_calls())
        count = len(self.fake_calls())
        self.assertEqual(self.run_main("quality", "--repo", self.R, "--dry-run", "--base", self.BASE,
                                       "--head", self.gh.head, "--out-dir", os.path.join(self.tmp, "dry"),
                                       "--set", "quality_min_changed_lines=1", "--set", "quality_mode=enforce",
                                       "--set", "chunk_max_tokens=90", *settings), 0)
        self.assertEqual(pr, levels(self.fake_calls()[count:]))

    def test_shadow_keeps_original_findings(self):
        self._prepare()
        audit = self._run(mode="shadow")
        self.assertEqual(self.gh.posted[-1]["event"], "REQUEST_CHANGES")
        self.assertEqual(audit["would_suppress"], 2)
        self.assertEqual(audit["suppressed"], 0)
        rows, summary = audit_rows(self.stdout)
        self.assertEqual(summary["would_suppress"], 2)
        self.assertEqual(summary["suppressed"], 0)
        self.assertEqual(summary["outcomes"], {"kept_shadow": 2})
        self.assertTrue(all(not row["suppressed"] for row in rows))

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
        rows, summary = audit_rows(self.stdout)
        row = next(r for r in rows if r["finding"]["file"] == "src/k.cu")
        self.assertEqual(row["verification"]["level"], "refuted")
        self.assertEqual(row["outcome"], "kept_refutation_evidence_not_validated")
        self.assertEqual(summary["suppressed"], 1)

    def test_verifier_failure_keeps_original_findings(self):
        self._prepare()
        audit = self._run("quality_failed")
        self.assertEqual(self.gh.posted[-1]["event"], "REQUEST_CHANGES")
        self.assertEqual(audit["suppressed"], 0)
        self.assertTrue(all(d["disposition"] == "keep_unverified" for d in audit["decisions"]))
        rows, summary = audit_rows(self.stdout)
        self.assertEqual(summary["levels"]["missing"], len(audit["decisions"]))
        self.assertEqual(summary["received"], 0)
        self.assertEqual(len(rows), len(audit["decisions"]))
        self.assertTrue(all(r["verification"] is None and not r["suppressed"] for r in rows))

    def test_candidates_over_budget_are_also_logged(self):
        self._prepare(bug=True)
        self.assertEqual(self.run_main("quality", "--repo", self.R, "--pr", "1",
                                       "--set", "quality_min_changed_lines=1",
                                       "--set", "quality_mode=enforce",
                                       "--set", "quality_max_candidates=1",
                                       "--set", "chunk_max_tokens=90"), 0)
        rows, summary = audit_rows(self.stdout)
        self.assertEqual(summary["candidates"], 3)
        self.assertEqual(summary["received"], 1)
        self.assertEqual(summary["levels"]["missing"], 2)
        self.assertEqual(summary["suppressed"], 0)
        self.assertEqual(len(rows), 3)

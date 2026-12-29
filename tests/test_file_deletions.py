"""Whole-file deletions through the real CLI, Git, fake Claude and fake GHES."""
import json
import os
import unittest

from review.render import parse_state
from review.scope import determine
from review.config import load_config
from review.validate import compact_issue, expand_issue
from tests.test_convergence import find, rule
from tests.test_integration import IntegrationBase, git


class DeletionReviewTest(IntegrationBase):
    def setUp(self):
        super().setUp()
        self.path = "src/k.cu"
        self.C1 = self.gh.base = self.add_commit({"CMakeLists.txt": "add_library(k src/k.cu)\n"})
        git(self.R, "rm", "-q", self.path)
        self.gh.head = self.commit()
        self.finding = find(self.path, 2, "삭제된 소스가 빌드 대상에 남습니다.",
                            detail="CMakeLists.txt가 삭제된 src/k.cu를 계속 참조합니다.")
        self.script([rule("+++ /dev/null", [self.finding])])

    def script(self, rules):
        with open(os.path.join(self.bin_dir, "script.json"), "w", encoding="utf-8") as f:
            json.dump(rules, f)

    def commit(self):
        git(self.R, "commit", "-q", "-m", "remove")
        return git(self.R, "rev-parse", "HEAD")

    def run_review(self, scenario="silent", *args, code=0):
        self.assertEqual(self.run_main(scenario, "--repo", self.R, "--pr", "1", *args), code)
        with open(os.path.join(self.tmp, "ai-review", "open-issues.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_deletion_only_is_reviewed_in_dry_run(self):
        self.assertEqual(self.run_main("silent", "--repo", self.R, "--dry-run", "--base", self.C1,
                                       "--head", self.gh.head), 0)
        self.assertIn("검토 완전성: COMPLETE · 대상 파일 1/1", self.stdout)
        self.assertIn("판정: APPROVE", self.stdout)
        self.assertIn("-  return p[1];", self.fake_calls()[0]["stdin"])
        self.assertFalse(self.gh.requests)

    def test_mixed_deletion_and_modification_are_both_reviewed(self):
        self.gh.head = self.add_commit({"README.md": "r\nmore\n"})
        snap = self.run_review()
        self.assertEqual(snap["coverage"]["complete_files"], ["README.md", self.path])
        prompt = self.fake_calls()[0]["stdin"]
        self.assertIn("+++ /dev/null", prompt)
        self.assertIn("+more", prompt)

    def test_deletion_finding_is_not_an_inline_head_comment(self):
        snap = self.run_review("script")
        self.assertEqual(snap["event"], "REQUEST_CHANGES")
        self.assertEqual([(i["file"], i["line"], i["side"]) for i in snap["issues"]],
                         [(self.path, 2, "LEFT")])
        post = self.gh.posted[-1]
        self.assertFalse(post["comments"])
        self.assertIn("삭제 전", post["body"])
        self.assertEqual(parse_state(post["body"])["issues"][0]["side"], "LEFT")

    def test_deletion_blocker_survives_push_until_explicitly_resolved(self):
        first = self.run_review("script")
        fid = first["issues"][0]["id"]
        self.gh.head = self.add_commit({"README.md": "r\nmore\n"})
        second = self.run_review()
        self.assertEqual(second["event"], "REQUEST_CHANGES")
        self.assertEqual([(i["id"], i["status"]) for i in second["issues"]], [(fid, "open")])
        self.assertIn("-  return p[1];", self.fake_calls()[-1]["stdin"])
        self.gh.head = self.add_commit({"CMakeLists.txt": "# k removed\n"})
        third = self.run_review("resolved")
        self.assertEqual((third["event"], third["issues"]), ("APPROVE", []))

    def test_incomplete_deletion_cannot_approve(self):
        snap = self.run_review("crash", code=1)
        self.assertEqual((snap["coverage"]["status"], snap["event"]), ("FAILED", "COMMENT"))
        self.assertFalse(snap["approvable"])

    def test_report_mode_rechecks_deletion_without_a_head_blob(self):
        args = ("--set", "publish_mode=report")
        snap = self.run_review("script", *args)
        issue = snap["issues"][0]
        self.assertEqual(self.gh.statuses[-1]["state"], "failure")
        self.assertIn("삭제 전", self.gh.issue_comments[0]["body"])
        self.gh.head = self.add_commit({"README.md": "r\nmore\n"})
        second = self.run_review("silent", *args)
        self.assertEqual(second["issues"][0]["id"], issue["id"])
        self.assertEqual(self.gh.statuses[-1]["state"], "failure")
        self.assertEqual(len(self.gh.issue_comments), 1)
        self.assertFalse(self.gh.posted)

    def test_restoring_path_resolves_the_deletion_and_does_not_hide_a_new_head_issue(self):
        self.run_review("script")
        self.gh.head = self.add_commit({self.path: "int k() {\n  return 0;\n}\n"})
        self.script([rule(findings=[find(self.path, 2)])])
        snap = self.run_review("script")
        self.assertEqual(snap["event"], "REQUEST_CHANGES")
        self.assertEqual(len(snap["issues"]), 1)
        self.assertNotIn("side", snap["issues"][0])
        self.assertEqual(self.gh.posted[-1]["comments"][0]["side"], "RIGHT")
        state = parse_state(self.gh.posted[-1]["body"])
        old = next(i for i in state["issues"] if i.get("side") == "LEFT")
        self.assertEqual(old["status"], "resolved")
        self.assertEqual(expand_issue(self.path, compact_issue(old))["side"], "LEFT")

    def test_empty_file_deletion_is_a_file_level_finding(self):
        path = "src/__init__.py"
        self.gh.base = self.add_commit({path: ""})
        git(self.R, "rm", "-q", path)
        self.gh.head = self.commit()
        self.script([rule(findings=[find(path, 1, "패키지 초기화 파일 삭제")])])
        snap = self.run_review("script")
        self.assertEqual(snap["issues"][0]["side"], "FILE")
        self.assertFalse(self.gh.posted[-1]["comments"])
        self.assertIn("src/__init__.py (파일 삭제)", self.gh.posted[-1]["body"])
        state = parse_state(self.gh.posted[-1]["body"])
        self.assertEqual(determine(self.R, self.gh.base, self.gh.head, state, load_config())["mode"],
                         "unchanged")

    def test_old_complete_marker_without_deletion_coverage_does_not_skip_same_head(self):
        legacy = {"sha": self.gh.head, "complete": True, "seen": {}, "seen_files": {}}
        scope = determine(self.R, self.gh.base, self.gh.head, legacy, load_config())
        self.assertEqual(scope["mode"], "incremental")
        self.assertEqual(scope["changed"][self.path], {1, 2, 3})

    def test_invalid_old_line_is_not_accepted(self):
        self.script([rule(findings=[dict(self.finding, line=4)])])
        snap = self.run_review("script")
        self.assertEqual(snap["issues"], [])
        self.assertFalse(self.gh.posted[-1]["comments"])


if __name__ == "__main__":
    unittest.main()

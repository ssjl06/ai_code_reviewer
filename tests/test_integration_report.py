import json
import os
from unittest import mock

from review import cli
from review.render import parse_state
from tests.test_integration import IntegrationBase, BUGGY, FIXED, LINE_ONLY_IN_C1


class ReviewReportTest(IntegrationBase):
    def run_report(self, scenario, *args):
        return self.run_main(scenario, "--repo", self.R, "--pr", "1",
                             "--set", "publish_mode=report", *args)

    def test_one_report_for_multiple_pushes_and_full_ledger(self):
        self.assertEqual(self.run_report("blocking"), 0)
        c = self.gh.issue_comments[0]
        fid = parse_state(c["body"])["issues"][0]["id"]
        self.assertEqual(self.gh.statuses[-1]["state"], "failure")
        self.assertFalse(self.gh.posted)
        self.gh.head = self.add_commit({"src/k.cu": BUGGY + "int z;\n"})
        self.assertEqual(self.run_report("silent"), 0)
        self.assertEqual(len(self.gh.issue_comments), 1)
        self.assertIn(fid, c["body"])
        self.assertIn("잔여 이슈: 1건", c["body"])
        self.gh.head = self.add_commit({"src/k.cu": FIXED})
        self.assertEqual(self.run_report("resolved"), 0)
        self.assertEqual(len(self.gh.issue_comments), 1)
        self.assertIn("잔여 이슈: 0건", c["body"])
        self.assertEqual(self.gh.statuses[-1]["state"], "success")
        self.assertEqual(self.gh.statuses[-1]["sha"], self.gh.head)
        self.assertFalse(self.gh.posted)
        self.assertEqual(self.gh.review_comments, [])

    def test_setup_failure_after_begin_clears_pending_status(self):
        # Local checkout moves past the PR head: report mode's checkout check raises
        # after begin() already posted pending. The gate must not stay pending.
        self.add_commit({"src/u.cu": LINE_ONLY_IN_C1 + "\nint moved = 1;\n"})
        self.assertEqual(self.run_report("silent"), 1)
        self.assertEqual(self.gh.statuses[-1]["state"], "error")
        self.assertFalse(self.gh.issue_comments)

    def test_unsupported_effort_is_rejected_before_report_pending(self):
        self.assertEqual(self.run_report("silent", "--set", "review_effort=medium"), 2)
        self.assertEqual(self.gh.requests, [])
        self.assertEqual(self.gh.statuses, [])
        self.assertFalse(os.path.exists(self.log))

    def test_report_retry_same_head_recovers_status_without_llm(self):
        self.assertEqual(self.run_report("silent"), 0)
        self.assertEqual(self.run_report("crash"), 0)
        self.assertEqual(len(self.gh.issue_comments), 1)
        self.assertEqual(self.gh.statuses[-1]["state"], "success")

    def test_report_never_overwrites_human_marker(self):
        self.gh.add_issue_comment("<!-- ai-review-report v1 review_id=0 -->\nhello", login="alice")
        self.assertEqual(self.run_report("silent"), 0)
        self.assertEqual(len(self.gh.issue_comments), 2)
        self.assertIn("hello", self.gh.issue_comments[0]["body"])

    def test_head_changed_before_publish(self):
        original = cli.review_chunks
        def moved(*args, **kwargs):
            result = original(*args, **kwargs)
            self.gh.head = self.add_commit({"other.c": "int b;\n"})
            return result
        with mock.patch.object(cli, "review_chunks", moved):
            self.assertEqual(self.run_report("silent"), 1)
        self.assertFalse(self.gh.issue_comments)
        self.assertFalse(any(s["state"] == "success" for s in self.gh.statuses))

    def test_unconfirmed_tool_error_blocks_approval_and_retries(self):
        self.assertEqual(self.run_report("tool_unconfirmed"), 0)
        c = self.gh.issue_comments[0]
        self.assertIn("PARTIAL", c["body"])
        self.assertIn("탐색 도구 실패 복구 또는 결과 수신 미확인", c["body"])
        self.assertIn("복구 미확인 1", self.stdout)
        self.assertEqual(self.gh.statuses[-1]["state"], "failure")
        self.assertFalse(parse_state(c["body"])["complete"])
        self.assertEqual(self.run_report("tool_recovered"), 0)
        self.assertIn("COMPLETE", c["body"])
        self.assertIn("커널 호출 관계와 배열 접근을 확인했다", c["body"])
        self.assertEqual(self.gh.statuses[-1]["state"], "success")
        self.assertEqual(len(self.gh.issue_comments), 1)

    def test_dry_run_has_same_coverage_and_no_api_calls(self):
        out = os.path.join(self.tmp, "dry")
        self.assertEqual(self.run_main("tool_unconfirmed", "--repo", self.R, "--dry-run",
                                       "--base", self.BASE, "--head", self.C1,
                                       "--out-dir", out, "--set", "publish_mode=report"), 0)
        with open(os.path.join(out, "open-issues.json")) as f:
            snap = json.load(f)
        self.assertEqual((snap["event"], snap["coverage"]["status"]), ("COMMENT", "PARTIAL"))
        self.assertEqual(self.gh.requests, [])

    def test_resume_does_not_hide_first_attempt_error(self):
        self.assertEqual(self.run_report("tool_error_resume"), 0)
        c = self.gh.issue_comments[0]
        self.assertIn("PARTIAL", c["body"])
        self.assertIn("탐색 도구 실패 복구 또는 결과 수신 미확인", c["body"])
        self.assertIn("복구 미확인 1", self.stdout)
        self.assertEqual(self.gh.statuses[-1]["state"], "failure")

    def test_explicit_material_context_gap_without_tool_error(self):
        self.assertEqual(self.run_report("essential_missing"), 0)
        self.assertIn("PARTIAL", self.gh.issue_comments[0]["body"])
        self.assertEqual(self.gh.statuses[-1]["state"], "failure")

    def test_invalid_input_count_does_not_alone_block(self):
        self.assertEqual(self.run_report("tool_invalid"), 0)
        self.assertNotIn("잘못된 입력", self.gh.issue_comments[0]["body"].split("<!--")[0])
        self.assertIn('"invalid": 1', self.stdout)
        self.assertEqual(self.gh.statuses[-1]["state"], "success")

    def test_typo_then_corrected_path_allows_complete_report(self):
        self.assertEqual(self.run_report("tool_typo"), 0)
        self.assertIn("COMPLETE", self.gh.issue_comments[0]["body"])
        self.assertIn('"missing_path": 1', self.stdout)
        self.assertEqual(self.gh.statuses[-1]["state"], "success")

    def test_verified_alternative_tool_allows_complete_report(self):
        self.assertEqual(self.run_report("tool_alternative"), 0)
        self.assertIn("COMPLETE", self.gh.issue_comments[0]["body"])
        self.assertIn('"reported_recovered": 1', self.stdout)
        self.assertEqual(self.gh.statuses[-1]["state"], "success")

    def test_corrected_tool_path_dry_run_is_complete_without_api(self):
        out = os.path.join(self.tmp, "dry")
        self.assertEqual(self.run_main("tool_typo", "--repo", self.R, "--dry-run",
                                       "--base", self.BASE, "--head", self.C1,
                                       "--out-dir", out, "--set", "publish_mode=report"), 0)
        with open(os.path.join(out, "open-issues.json")) as f:
            snap = json.load(f)
        self.assertEqual((snap["event"], snap["coverage"]["status"]), ("APPROVE", "COMPLETE"))
        self.assertEqual(self.gh.requests, [])

    def test_unrelated_success_and_forged_recovery_stay_partial(self):
        for scenario in ("tool_unrelated", "tool_forged_recovery"):
            self.assertEqual(self.run_report(scenario), 0)
            self.assertIn("PARTIAL", self.gh.issue_comments[0]["body"])
            self.assertEqual(self.gh.statuses[-1]["state"], "failure")

    def test_excluded_only_push_updates_report_head_and_status(self):
        self.assertEqual(self.run_report("silent"), 0)
        self.gh.head = self.add_commit({"vendor/ignore.txt": "x\n"})
        self.assertEqual(self.run_report("crash"), 0)
        st = parse_state(self.gh.issue_comments[0]["body"])
        self.assertEqual(st["sha"], self.gh.head)
        self.assertEqual(self.gh.statuses[-1]["sha"], self.gh.head)
        self.assertEqual(self.gh.statuses[-1]["state"], "success")

    def test_base_changed_with_same_head_does_not_reuse_success(self):
        self.assertEqual(self.run_report("silent"), 0)
        self.gh.base = self.C1  # now the PR has no reviewable diff
        self.assertEqual(self.run_report("silent"), 0)
        self.assertEqual(self.gh.statuses[-1]["state"], "failure")
        self.assertEqual(parse_state(self.gh.issue_comments[0]["body"])["review_base"], self.C1)

    def test_failed_status_publication_recovered_from_report(self):
        original = cli.review_chunks
        def fail_status(*args, **kwargs):
            result = original(*args, **kwargs)
            self.gh.fail_next_post(403, "/statuses/")
            return result
        with mock.patch.object(cli, "review_chunks", fail_status):
            self.assertEqual(self.run_report("silent"), 1)
        self.assertEqual(len(self.gh.issue_comments), 1)
        self.assertEqual(self.gh.statuses[-1]["state"], "pending")
        self.assertEqual(self.run_report("crash"), 0)
        self.assertEqual(self.gh.statuses[-1]["state"], "success")
        self.assertEqual(len(self.gh.issue_comments), 1)

    def test_report_to_native_rechecks_and_preserves_issue(self):
        self.assertEqual(self.run_report("blocking"), 0)
        fid = parse_state(self.gh.issue_comments[0]["body"])["issues"][0]["id"]
        self.assertEqual(self.run_main("silent", "--repo", self.R, "--pr", "1"), 0)
        state = parse_state(self.gh.posted[-1]["body"])
        self.assertEqual(state["issues"][0]["id"], fid)
        self.assertEqual(self.gh.posted[-1]["event"], "REQUEST_CHANGES")


from tests.mention_case import MentionBase, BLOCKING_REVIEW, answer


class ReportMentionTest(MentionBase):
    def test_withdrawal_updates_one_report_and_status_without_native_vote(self):
        self.script(review=BLOCKING_REVIEW)
        self.assertEqual(self.run_phases("--set", "publish_mode=report"), 0, self.stdout + self.stderr)
        c = self.gh.issue_comments[0]
        fid = parse_state(c["body"])["issues"][0]["id"]
        self.assertEqual(self.gh.statuses[-1]["state"], "failure")
        m = self.mention("@ai-bot /철회 %s 의도된 동작" % fid)
        self.script(mention=[{"out": answer("철회합니다."), "withdraw_all": True}])
        self.assertEqual(self.run_phases("--set", "publish_mode=report"), 0, self.stdout + self.stderr)
        self.assertEqual(parse_state(c["body"])["issues"][0]["status"], "waived")
        self.assertIn("최근 자동 검토", c["body"])
        self.assertEqual(self.gh.statuses[-1]["state"], "success")
        self.assertEqual([r["event"] for r in self.gh.posted], ["COMMENT"])
        self.assertEqual(len(self.replies(m["key"])), 1)

class CompactNativeTest(IntegrationBase):
    def test_native_gate_preserved_and_one_visible_report(self):
        def run(scenario):
            return self.run_main(scenario, "--repo", self.R, "--pr", "1", "--set", "publish_mode=compact")
        self.assertEqual(run("blocking"), 0)
        self.assertEqual(len(self.gh.issue_comments), 1)
        self.assertEqual(self.gh.posted[-1]["event"], "REQUEST_CHANGES")
        self.assertEqual(self.gh.posted[-1]["comments"], [])
        self.assertNotIn("배열 범위를 벗어난 접근", self.gh.posted[-1]["body"].split("<!-- ai-review-state")[0])
        self.gh.head = self.add_commit({"src/k.cu": FIXED})
        self.assertEqual(run("resolved"), 0)
        self.assertEqual(len(self.gh.issue_comments), 1)
        self.assertEqual(self.gh.posted[-1]["event"], "APPROVE")
        self.assertEqual(self.gh.dismissed, [1])
        self.assertIn("잔여 이슈: 0건", self.gh.issue_comments[0]["body"])
        self.assertFalse(self.gh.statuses)

import json
import os
import time
from unittest import TestCase, mock

from review import final_summary
from review.config import load_config
from review.render import parse_state
from review.validate import normalize_state
from tests.test_integration import IntegrationBase, LINE_ONLY_IN_C1
from tests.test_integration_quality import CALLER, BUG


class FinalSummaryTest(TestCase):
    def review(self):
        return {"event": "APPROVE", "findings": [], "coverage": {
            "status": "COMPLETE", "target_files": 1, "complete_files": ["x.c"],
            "incomplete_files": [], "notes": [{"status": "ok", "summary": "호출 규약 확인",
                                              "limitation": None}]}}

    def test_shape_and_length_validation(self):
        row = "호출부의 입력 검증을 확인했습니다."
        self.assertEqual(final_summary.normalize({"checks": [row, row]}), [row])
        for obj in (None, {}, {"checks": []}, {"checks": [row] * 5}, {"checks": [1]},
                    {"checks": ["\n" + row]}, {"checks": ["가" * 181]},
                    {"checks": ["c2: " + row]}, {"checks": ["조각 2 " + row]},
                    {"checks": ["English only"]}, {"checks": [row], "event": "APPROVE"}):
            with self.subTest(obj=obj):
                self.assertIsNone(final_summary.normalize(obj))

    def test_no_call_if_time_exhausted_or_disabled_or_no_notes(self):
        cfg = load_config()
        with mock.patch.object(final_summary, "run_process") as run:
            self.assertEqual(final_summary.generate(self.review(), "full", cfg, ".", ".", {},
                                                     time.monotonic())["status"], "deadline")
            self.assertEqual(final_summary.generate(self.review(), "full", dict(cfg, final_summary_timeout_s=0),
                                                     ".", ".", {}, time.monotonic() + 500)["status"], "disabled")
            review = self.review()
            review["coverage"]["notes"] = []
            self.assertEqual(final_summary.generate(review, "full", cfg, ".", ".", {},
                                                     time.monotonic() + 500)["status"], "no_notes")
            run.assert_not_called()

    def test_only_complete_sentences_for_known_unique_issue_ids_are_accepted(self):
        sentence = "삭제된 토큰 기준의 경고가 시간 제한 키를 대체 설정으로 잘못 안내합니다."
        rows = [{"id": key, "sentence": value} for key, value in (
            ("93cc2c0a", sentence), ("unknown", sentence), ("dup", sentence), ("dup", sentence),
            ("truncated", "기존 config 파일에 이 키와"), ("fragment", "기존 config 파일에 이 키와."),
            ("long", "가" * 179 + "다."), ("two", sentence + " " + sentence),
            ("internal", "c1에서 확인했습니다."), ("ellipsis", "기존 설정을... 확인했습니다."),
            ("newline", "이전 설정을\n확인했습니다."), ("markup", "<b>오류가 있습니다."))]
        result = {"subtype": "success", "structured_output": {"checks": [sentence], "issue_summaries": rows}}
        valid = final_summary._extract(result, {r["id"] for r in rows} - {"unknown"})
        self.assertEqual(valid["issue_summaries"], {"93cc2c0a": sentence})
        self.assertEqual(valid["checks"], [sentence])

    def test_issue_inputs_include_rechecks_and_preserve_ids_when_details_do_not_fit(self):
        review = self.review()
        base = {"file": "a.py", "line": 35, "title": "안내 오류", "severity": "minor"}
        review["findings"] = [dict(base, id="new", detail="가" * 13000)]
        review["previous"] = [dict(base, id="93cc2c0a", status="open", excerpt="기존 config 파일에 이 키와",
                                  note="삭제된 설정과 시간 제한의 단위가 다릅니다."),
                              dict(base, id="fixed", status="resolved")]
        items = final_summary._data(review, "incremental")["final_issues"]["items"]
        by_id = {i["id"]: i for i in items}
        self.assertEqual(set(by_id), {"new", "93cc2c0a"})
        self.assertNotIn("detail", by_id["new"])
        self.assertEqual(by_id["93cc2c0a"]["note"], review["previous"][0]["note"])
        self.assertEqual(by_id["93cc2c0a"]["previous_excerpt"], review["previous"][0]["excerpt"])

    def test_bounded_prompt_keeps_whole_records_and_omission_count(self):
        review = self.review()
        review["coverage"]["notes"] = [
            {"status": "ok", "summary": "가" * 70000, "limitation": None},
            {"status": "ok", "summary": "다른 호출부 확인", "limitation": None}]
        data = final_summary._data(review, "incremental")
        self.assertEqual(data["review_notes"]["omitted"], 1)
        self.assertEqual(data["review_notes"]["items"][0]["summary"], "다른 호출부 확인")
        self.assertEqual(data["mode"], "incremental")


class FinalSummaryIntegrationTest(IntegrationBase):
    def snapshot(self, out=None):
        with open(os.path.join(out or os.path.join(self.tmp, "ai-review"), "open-issues.json"),
                  encoding="utf-8") as f:
            return json.load(f)

    def calls(self):
        return self.fake_calls(include_summary=True)

    def run_online(self, scenario, *args):
        return self.run_main(scenario, "--repo", self.R, "--pr", "1", *args)

    def test_one_no_tool_summary_after_quality_and_ledger_in_both_modes(self):
        self.gh.head = self.add_commit({"src/caller.cu": CALLER, "src/bug.cu": BUG})
        settings = ("--set", "quality_min_changed_lines=1", "--set", "quality_mode=enforce",
                    "--set", "chunk_max_tokens=90", "--set", "summary_effort=high")
        self.assertEqual(self.run_online("quality", *settings), 0)
        calls = self.calls()
        self.assertGreater(len([c for c in calls if "pr-reviewer" in c["argv"]]), 1)
        self.assertEqual(len([c for c in calls if "pr-summary" in c["argv"]]), 1)
        self.assertIn("pr-summary", calls[-1]["argv"])
        self.assertEqual(calls[-1]["argv"][calls[-1]["argv"].index("--tools") + 1], "")
        self.assertEqual(calls[-1]["effort"], "high")
        self.assertNotIn("AI_REVIEW_BOT_PAT", calls[-1]["env_keys"])
        self.assertNotIn("--resume", calls[-1]["argv"])
        data = json.loads(calls[-1]["stdin"].split("\n", 1)[1])
        self.assertEqual(data["final_event"], "REQUEST_CHANGES")
        self.assertEqual(data["final_issue_counts"]["remaining"], 1)
        self.assertEqual([x["file"] for x in data["final_issues"]["items"]], ["src/bug.cu"])
        self.assertEqual(data["review_notes"]["omitted"], 0)
        self.assertEqual(len(data["review_notes"]["items"]), len(self.snapshot()["coverage"]["notes"]))
        posted = self.gh.posted[-1]
        body = posted["body"].split("<!-- ai-review-state")[0]
        self.assertIn("### 주요 검토 내용 (모델 보고)", body)
        self.assertNotIn("조각", body)
        self.assertNotIn("chunks", body)
        self.assertNotIn("도구 오류", body)
        self.assertEqual([c["path"] for c in posted["comments"]], ["src/bug.cu"])
        self.assertEqual(self.snapshot()["final_summary"]["status"], "ok")
        self.assertIn("summary-audit", self.stdout)
        prev_count = len(calls)
        out = os.path.join(self.tmp, "dry")
        self.assertEqual(self.run_main("quality", "--repo", self.R, "--dry-run", "--base", self.BASE,
                                       "--head", self.gh.head, "--out-dir", out, *settings), 0)
        dry = self.snapshot(out)
        self.assertEqual(dry["counts"], self.snapshot()["counts"])
        self.assertEqual(dry["final_summary"], self.snapshot()["final_summary"])
        dry_calls = self.calls()[prev_count:]
        self.assertEqual(len([c for c in dry_calls if "pr-summary" in c["argv"]]), 1)

    def test_summary_cannot_erase_an_existing_issue(self):
        self.assertEqual(self.run_online("blocking"), 0)
        first = self.gh.posted[-1]
        issue = normalize_state(parse_state(first["body"]))["issues"][0]
        sentence = "길이가 1인 버퍼에서 두 번째 원소를 읽습니다."
        self.assertEqual(issue["display_summary"], sentence)
        self.assertIn(sentence, first["body"].split("<!--")[0])
        self.assertIn(issue["excerpt"], first["comments"][0]["body"])
        self.assertNotEqual(issue["excerpt"], sentence)
        self.gh.head = self.add_commit({"src/u.cu": LINE_ONLY_IN_C1 + "\nint next = 1;\n"})
        self.assertEqual(self.run_online("silent"), 0)
        data = json.loads(self.calls()[-1]["stdin"].split("\n", 1)[1])
        self.assertEqual(data["final_issue_counts"]["new"], 0)
        self.assertEqual(data["final_issue_counts"]["previous_open"], 1)
        self.assertEqual(data["final_issues"]["items"][0]["id"], issue["id"])
        self.assertEqual(self.snapshot()["final_summary"]["issue_summaries"], {issue["id"]: sentence})
        self.assertIn(sentence, self.gh.posted[-1]["body"].split("<!--")[0])
        self.assertEqual(self.gh.posted[-1]["event"], "REQUEST_CHANGES")
        self.assertIn("잔여 이슈: 1건", self.gh.posted[-1]["body"])

    def test_summary_invalid_crash_or_timeout_does_not_prevent_report(self):
        for scenario, status in (("summary_invalid", "invalid_output"),
                                 ("summary_crash", "failed"), ("summary_hang", "timeout")):
            with self.subTest(scenario=scenario):
                before = len(self.calls()) if os.path.exists(getattr(self, "log", "")) else 0
                # Each run reviews a new pinned head.
                self.gh.head = self.add_commit({"src/u.cu": LINE_ONLY_IN_C1 + "\nint " + scenario + " = 1;\n"})
                self.assertEqual(self.run_online(scenario, "--set", "publish_mode=report",
                                                 "--set", "final_summary_timeout_s=2"), 0)
                self.assertEqual(self.snapshot()["final_summary"]["status"], status)
                self.assertEqual(self.snapshot()["event"], "APPROVE")
                self.assertEqual(self.gh.statuses[-1]["state"], "success")
                self.assertTrue(parse_state(self.gh.issue_comments[0]["body"])["complete"])
                self.assertEqual(len([c for c in self.calls()[before:] if "pr-summary" in c["argv"]]), 1)
                self.assertIn("종합 요약을 생성하지 못했습니다", self.gh.issue_comments[0]["body"])

    def test_disabled_and_same_head_do_not_run_summary(self):
        self.assertEqual(self.run_online("silent", "--set", "final_summary_timeout_s=0"), 0)
        self.assertEqual(self.snapshot()["final_summary"]["status"], "disabled")
        self.assertFalse(any("pr-summary" in c["argv"] for c in self.calls()))
        previous = len(self.calls())
        self.assertEqual(self.run_online("silent"), 0)
        self.assertEqual(len(self.calls()), previous)

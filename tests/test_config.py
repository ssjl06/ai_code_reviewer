import contextlib
import io
import json
import os
import tempfile
import unittest

from review.config import load_config


class ConfigTest(unittest.TestCase):
    def test_bounded_conclusion_defaults_and_validation(self):
        cfg = load_config()
        self.assertEqual((cfg["conclusion_max_turns"], cfg["submit_max_turns"],
                          cfg["conclusion_timeout_s"], cfg["submit_timeout_s"]), (2, 2, 600, 240))
        for key in ("conclusion_max_turns", "submit_max_turns", "conclusion_timeout_s", "submit_timeout_s"):
            for value in (True, 0, -1, 1801, "2"):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    load_config(overrides={key: value})

    def test_defaults_have_spec_values(self):
        c = load_config()
        self.assertEqual(c["chunk_max_tokens"], 20000)
        self.assertEqual(c["max_chunks"], 40)
        self.assertEqual(c["recheck_max_chars"], 8000)
        self.assertEqual(c["concurrency"], 3)
        self.assertEqual(c["max_turns"], 30)
        self.assertEqual(c["explore_budget"], 20)
        self.assertEqual(c["deny_repeat_limit"], 3)
        self.assertEqual(c["deny_total_limit"], 20)
        self.assertEqual(c["deadline_s"], 18000)
        self.assertEqual((c["llm_timeout_ms"], c["fallback_timeout_s"], c["chunk_timeout_s"]),
                         (600000, 600, 3600))
        self.assertEqual(c["block_severities"], ["critical", "major"])
        self.assertEqual(c["block_confidence"], 80)
        self.assertEqual(c["min_confidence"], 50)
        self.assertEqual((c["quality_mode"], c["quality_min_changed_lines"]), ("shadow", 1000))
        self.assertEqual(c["exclude_globs"], [
            "vendor/**", "third_party/**", "**/*.lock", "**/package-lock.json",
            "**/*.min.js", "**/*.pb.go", "**/*_pb2.py", ".github/ai-review/**",
            ".github/ai-review-rules/**"])

    def test_review_attempt_cap(self):
        self.assertEqual(load_config()["review_attempt_timeout_s"], 3000)
        self.assertEqual(load_config(overrides={"review_attempt_timeout_s": 0})["review_attempt_timeout_s"], 0)
        for value in (-1, 3601, True, "300"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "review_attempt_timeout_s"):
                load_config(overrides={"review_attempt_timeout_s": value})

    def test_removed_small_diff_limits_are_ignored_in_file_and_overrides(self):
        legacy = {"review_small_attempt_timeout_s": 300, "review_small_max_tokens": 8000}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cfg.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(dict(legacy, review_attempt_timeout_s=900), f)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                cfg = load_config(path, legacy)
        self.assertEqual(cfg, load_config(overrides={"review_attempt_timeout_s": 900}))
        for key in legacy:
            self.assertNotIn(key, cfg)
        warnings = err.getvalue().splitlines()
        token_warnings = [line for line in warnings if "review_small_max_tokens" in line]
        timeout_warnings = [line for line in warnings if "review_small_attempt_timeout_s" in line]
        self.assertEqual((len(token_warnings), len(timeout_warnings)), (2, 2))
        for message in token_warnings:
            self.assertIn("remove it", message)
            self.assertIn("no replacement", message)
            self.assertNotIn("review_attempt_timeout_s", message)
            self.assertNotIn("chunk_max_tokens", message)
        for message in timeout_warnings:
            self.assertIn("use review_attempt_timeout_s", message)

    def test_final_summary_timeout(self):
        self.assertEqual(load_config()["final_summary_timeout_s"], 90)
        for value in (0, 1, 300):
            self.assertEqual(load_config(overrides={"final_summary_timeout_s": value})["final_summary_timeout_s"], value)
        for value in (-1, 301, True, None, "90"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "final_summary_timeout_s"):
                load_config(overrides={"final_summary_timeout_s": value})

    def test_mention_defaults(self):
        c = load_config()
        for k, v in [("mention_explore_budget", 20), ("mention_session_s", 600),
                     ("mention_deadline_s", 1500), ("mention_publish_reserve_s", 120),
                     ("mention_conversation_chars", 12000), ("mention_code_lines", 40),
                     ("mention_rules_chars", 6000), ("rules_max_chars", 6000),
                     ("mention_since", ""), ("mention_head_tries", 10),
                     ("mention_head_delay_s", 3)]:
            self.assertEqual(c[k], v, k)
        self.assertIn(".github/ai-review-rules/**", c["exclude_globs"])

    def test_file_and_overrides_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cfg.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"concurrency": 2}, f)
            c = load_config(path, {"max_chunks": 4})
        self.assertEqual((c["concurrency"], c["max_chunks"]), (2, 4))
        self.assertEqual(c["max_turns"], 30)

    def test_max_turns_raised_to_fit_budget(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            c = load_config(None, {"explore_budget": 15, "max_turns": 16})
        self.assertEqual(c["max_turns"], 19)
        self.assertIn("warning: max_turns 16", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as quiet:
            self.assertEqual(load_config(None, {"max_turns": 54})["max_turns"], 54)
        self.assertEqual(quiet.getvalue(), "")

    def test_retired_deny_limit_is_ignored_with_a_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cfg.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"deny_limit": 9, "concurrency": 2}, f)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                c = load_config(path, {"deny_limit": 7})
        self.assertNotIn("deny_limit", c)
        self.assertEqual((c["concurrency"], c["deny_repeat_limit"], c["deny_total_limit"]), (2, 3, 20))
        self.assertEqual(err.getvalue().count("deny_limit"), 2)

    def test_unknown_key_rejected(self):
        with self.assertRaises(KeyError):
            load_config(None, {"max_turn": 5})

    def test_unknown_key_in_file_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cfg.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"max_turn": 5}, f)
            with self.assertRaises(KeyError):
                load_config(path)


if __name__ == "__main__":
    unittest.main()

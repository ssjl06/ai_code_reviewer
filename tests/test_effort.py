"""Effort policy is deterministic: low-first discovery, high for verification."""
import unittest

from review.config import load_config
from review.effort import (CONCRETE_LEVELS, ENV_KEY, LEVELS, TASK_KEYS, select_effort, simple_mention,
                           with_effort)

CFG = load_config(overrides={"effort": "auto"})


def chunk(path="src/a.py", old="x = 1", new="x = 2", **extra):
    diff = ("diff --git a/{0} b/{0}\n--- a/{0}\n+++ b/{0}\n@@ -1 +1 @@\n"
            "-{1}\n+{2}\n").format(path, old, new)
    return dict({"files": [path], "est_tokens": 50, "diff": diff}, **extra)


class EffortTest(unittest.TestCase):
    def test_default_policy_uses_low_for_every_task(self):
        cfg = load_config()
        self.assertEqual(cfg["effort"], "low")
        for task in TASK_KEYS:
            with self.subTest(task=task):
                self.assertEqual(select_effort(cfg, task, chunk("src/a.cu"), parent="high"), "low")
        self.assertEqual(load_config(overrides={"effort_supported_levels": ["low"]})["effort"], "low")

    def test_auto_review_is_low_even_for_risky_code(self):
        for path in ("src/a.py", "src/a.cpp", "README.md"):
            with self.subTest(path=path):
                self.assertEqual(select_effort(CFG, "review_effort", chunk(path)), "low")
        for path, old, new in (
                ("src/a.cpp", "auto x = 1;", "MPI_Barrier(comm);"),
                ("src/a.cpp", "std::mutex m;", "int m;"),
                ("src/a.cpp", "m.lock();", "m.unlock();"),
                ("src/a.cpp", "return p[0];", "return p[1];"),
                ("src/a.cpp", "int x = 1;", "cudaMemcpy(dst, src, n, kind);"),
                ("src/a.cpp", "int x = 1;", "free(p);"),
                ("src/a.cpp", "int x = 1;", "if (x) return;"),
                ("src/a.cpp", "int x = 1;", "char *p = q;"),
                ("src/a.cu", "int x = 1;", "int x = 2;"),
                ("src/a.cuh", "int x = 1;", "int x = 2;"),
                ("src/a.h", "int x = 1;", "int x = 2;"),
                ("src/auth/a.py", "x = 1", "x = 2"),
                ("CMakeLists.txt", "x = 1", "x = 2"),
                ("unknown.xyz", "x = 1", "x = 2")):
            with self.subTest(path=path, new=new):
                self.assertEqual(select_effort(CFG, "review_effort", chunk(path, old, new)), "low")

    def test_auto_large_or_incomplete_or_recheck_starts_low(self):
        for item in (chunk(files=["a.py", "b.py"]), chunk(est_tokens=2001),
                     chunk(has_rechecks=True), chunk(cut={"src/a.py": [1]}),
                     chunk(diff="not a diff"), chunk(diff=chunk()["diff"] + "[truncated by ai-review]\n"),
                     chunk(diff=chunk()["diff"] + "+x\n" * 126 + "-x\n" * 44),
                     chunk(diff=chunk()["diff"] * 5), {}):
            with self.subTest(item=item):
                self.assertEqual(select_effort(CFG, "review_effort", item), "low")

    def test_auto_phase_defaults(self):
        for key, level in (("quality_context_effort", "high"), ("quality_verify_effort", "high"),
                           ("mention_effort", "high"), ("summary_effort", "low"), ("submit_effort", "low")):
            self.assertEqual(select_effort(CFG, key, {}), level)
        self.assertEqual(select_effort(CFG, "mention_effort", {"simple_mention": True}), "low")
        for level in ("low", "high", "default"):
            self.assertEqual(select_effort(CFG, "conclusion_effort", {}, parent=level), "low")
            self.assertEqual(select_effort(dict(CFG, conclusion_effort="inherit"), "conclusion_effort", {}, parent=level), level)

    def test_explicit_stage_overrides_global_effort(self):
        cfg = load_config(overrides={"effort": "low", "review_effort": "high",
                                     "quality_verify_effort": "medium", "summary_effort": "default",
                                     "effort_supported_levels": list(CONCRETE_LEVELS)})
        self.assertEqual(select_effort(cfg, "review_effort", chunk()), "high")
        self.assertEqual(select_effort(cfg, "quality_context_effort", {}), "low")
        self.assertEqual(select_effort(cfg, "quality_verify_effort", {}), "medium")
        self.assertEqual(select_effort(cfg, "summary_effort", {}), "default")
        self.assertEqual(select_effort(cfg, "conclusion_effort", {}, parent="high"), "low")
        cfg = load_config(overrides={"effort": "high", "review_effort": "auto",
                                     "conclusion_effort": "low"})
        self.assertEqual(select_effort(cfg, "review_effort", chunk()), "low")
        self.assertEqual(select_effort(cfg, "conclusion_effort", {}, parent="high"), "low")

    def test_auto_mention_is_narrow_allowlist(self):
        base = {"kind": "general", "command": None, "ids": []}
        for body in ("@ai-bot 고마워!", "@AI-BOT 감사합니다.", "@ai-bot thanks"):
            self.assertTrue(simple_mention(dict(base, body=body), "ai-bot", []))
        for m in (dict(base, body="@ai-bot 이거 왜 문제야?"),
                  dict(base, body="@ai-bot 고마워. 철회해"),
                  dict(base, body="@ai-bot 고마워", kind="inline-reply"),
                  dict(base, body="@ai-bot 고마워", command="withdraw"),
                  dict(base, body="@ai-bot 고마워", ids=["old"])):
            self.assertFalse(simple_mention(m, "ai-bot", []))
        self.assertFalse(simple_mention(dict(base, body="@ai-bot 고마워"), "ai-bot", ["issue"]))

    def test_config_validation(self):
        for key in ("effort",) + TASK_KEYS:
            for invalid in ("HIGH", "", None, 3, [], {}):
                with self.subTest(key=key, invalid=invalid), self.assertRaisesRegex(ValueError, key):
                    load_config(overrides={key: invalid})
            for level in LEVELS:
                self.assertEqual(load_config(overrides={key: level,
                                                       "effort_supported_levels": list(CONCRETE_LEVELS)})[key],
                                 level)
        with self.assertRaises(ValueError):
            load_config(overrides={"effort": "inherit"})

    def test_medium_rejected_by_default_in_every_scope(self):
        self.assertEqual(CFG["effort_supported_levels"], ["low", "high", "xhigh", "max"])
        for key in ("effort",) + TASK_KEYS:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key + "=medium"):
                load_config(overrides={key: "medium"})

    def test_medium_opt_in_for_a_backend_that_supports_it(self):
        cfg = load_config(overrides={"effort_supported_levels": list(CONCRETE_LEVELS),
                                     "effort": "medium"})
        self.assertEqual(select_effort(cfg, "review_effort", chunk()), "medium")
        self.assertEqual(select_effort(cfg, "quality_verify_effort", {}), "medium")
        self.assertEqual(select_effort(dict(cfg, conclusion_effort="inherit"), "conclusion_effort", {}, parent="medium"), "medium")

    def test_supported_levels_list_validation(self):
        for invalid in ("low,high", None, 3, ["low", "low"], ["low", "auto"],
                        ["default"], ["inherit"], ["banana"], [1], [[]], [{}]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "effort_supported_levels"):
                load_config(overrides={"effort_supported_levels": invalid})

    def test_auto_requires_every_possible_level_before_review(self):
        for only, task in ((["low"], "quality_context_effort"), (["high"], "review_effort"),
                           ([], "review_effort")):
            with self.subTest(only=only), self.assertRaisesRegex(ValueError, task + "=auto"):
                load_config(overrides={"effort": "auto", "effort_supported_levels": only})
        # A backend may support only one concrete level if no active policy can request another.
        cfg = load_config(overrides={"effort_supported_levels": ["high"], "effort": "high",
                                     "conclusion_effort": "inherit", "submit_effort": "inherit"})
        self.assertEqual(select_effort(cfg, "review_effort", chunk()), "high")
        with self.assertRaisesRegex(ValueError, "summary_effort=auto"):
            load_config(overrides={"effort_supported_levels": ["high"], "effort": "high",
                                   "summary_effort": "auto"})
        # No concrete level is needed for a backend using only its own defaults.
        cfg = load_config(overrides={"effort_supported_levels": [], "effort": "default",
                                     "conclusion_effort": "inherit", "submit_effort": "inherit"})
        self.assertEqual(select_effort(cfg, "review_effort", chunk()), "default")
        self.assertEqual(select_effort(cfg, "conclusion_effort", {}, parent="default"), "default")

    def test_env_is_session_local_and_default_omits_effort(self):
        base = {ENV_KEY: "high", "keep": "1"}
        low = with_effort(base, "low")
        default = with_effort(base, "default")
        self.assertEqual(base[ENV_KEY], "high")
        self.assertEqual(low[ENV_KEY], "low")
        self.assertEqual(default, {"keep": "1"})

import os
import subprocess
import tempfile
import unittest
from unittest import mock

from review.gitutil import (GitError, blob_id, changed_paths, diff_text, git, is_ancestor, read_blobs,
                           renames_between, revision_hint)


def run(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                          text=True).stdout.strip()


class GitUtilTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = cls._tmp.name
        run(cls.repo, "init", "-q")
        run(cls.repo, "config", "user.email", "t@example.com")
        run(cls.repo, "config", "user.name", "t")
        cls.c1 = cls._commit("a.txt", "first\n")
        cls.c2 = cls._commit("a.txt", "first\nsecond\n")
        cls.c3 = cls._commit("한글.txt", "x\n")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @classmethod
    def _commit(cls, name, content):
        with open(os.path.join(cls.repo, name), "w", encoding="utf-8") as f:
            f.write(content)
        run(cls.repo, "add", name)
        run(cls.repo, "commit", "-q", "-m", "m")
        return run(cls.repo, "rev-parse", "HEAD")

    def test_revision_hint_uses_exact_local_commits_not_branch_names(self):
        hint = revision_hint(self.repo, self.c1[:10], self.c2[:10])
        self.assertIn("git diff %s...%s" % (self.c1, self.c2), hint)
        self.assertIn("git show %s:파일경로" % self.c1, hint)
        self.assertIn("git show %s:파일경로" % self.c2, hint)
        self.assertIn("merge-base=" + self.c1, hint)

    def test_read_blobs(self):
        c = self._commit("bin.txt", "ok\n")
        with open(os.path.join(self.repo, "bad.txt"), "wb") as f:
            f.write(b"a\xffb\nlast")
        run(self.repo, "add", "bad.txt")
        run(self.repo, "commit", "-q", "-m", "bad")
        got = read_blobs(self.repo, "HEAD", ["a.txt", "nope.txt", "bad.txt", "한글.txt", "x\ny"])
        self.assertEqual(got, {"a.txt": ["first", "second"], "bad.txt": ["a\ufffdb", "last"],
                               "한글.txt": ["x"]})
        self.assertEqual(read_blobs(self.repo, c, []), {})

    def test_read_blobs_skips_non_blobs_without_desync(self):
        os.makedirs(os.path.join(self.repo, "dir"), exist_ok=True)
        self._commit("dir/in.txt", "inner\n")
        sub = run(self.repo, "rev-parse", "HEAD")
        run(self.repo, "update-index", "--add", "--cacheinfo", "160000,%s,sub" % sub)
        run(self.repo, "commit", "-q", "-m", "gitlink")
        got = read_blobs(self.repo, "HEAD", ["dir", "sub", "a.txt", "dir/in.txt"])
        self.assertEqual(got, {"a.txt": ["first", "second"], "dir/in.txt": ["inner"]})

    def test_blob_id(self):
        a1 = blob_id(self.repo, self.c1, "a.txt")
        self.assertRegex(a1, r"^[0-9a-f]{40}$")
        self.assertNotEqual(a1, blob_id(self.repo, self.c2, "a.txt"))
        self.assertEqual(blob_id(self.repo, self.c3, "a.txt"), blob_id(self.repo, self.c2, "a.txt"))
        self.assertIsNone(blob_id(self.repo, self.c1, "한글.txt"))
        self.assertIsNone(blob_id(self.repo, self.c1, "nope.txt"))
        self.assertIsNone(blob_id(self.repo, "0" * 40, "a.txt"))

    def test_diff_text_two_and_three_dot(self):
        self.assertIn("+second", diff_text(self.repo, self.c1, self.c2, merge_base=True))
        self.assertIn("+second", diff_text(self.repo, self.c1, self.c2, merge_base=False))

    def test_is_ancestor(self):
        self.assertTrue(is_ancestor(self.repo, self.c1, self.c2))
        self.assertFalse(is_ancestor(self.repo, self.c2, self.c1))
        self.assertFalse(is_ancestor(self.repo, "0" * 40, self.c2))

    def test_git_error_raises(self):
        with self.assertRaises(GitError):
            git(self.repo, "show", "no-such-ref")

    def test_timeout_raises_git_error(self):
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["git"], 1)):
            with self.assertRaises(GitError):
                git(self.repo, "status")

    def test_renames_between(self):
        start = run(self.repo, "rev-parse", "HEAD")
        self._commit("ren src.txt", "".join("row %d\n" % i for i in range(20)))
        mid = run(self.repo, "rev-parse", "HEAD")
        run(self.repo, "mv", "ren src.txt", "ren dst.txt")
        run(self.repo, "commit", "-q", "-m", "mv")
        end = run(self.repo, "rev-parse", "HEAD")
        self.assertEqual(renames_between(self.repo, mid, end), {"ren src.txt": "ren dst.txt"})
        self.assertEqual(renames_between(self.repo, start, end), {})
        for rev in ("", "0" * 40, "--output=x", "HEAD"):
            self.assertEqual(renames_between(self.repo, rev, end), {}, rev)

    def test_changed_paths(self):
        self._commit("cp src.txt", "".join("row %d\n" % i for i in range(20)))
        mid = run(self.repo, "rev-parse", "HEAD")
        run(self.repo, "mv", "cp src.txt", "cp dst.txt")
        self._commit("other.txt", "o\n")
        end = run(self.repo, "rev-parse", "HEAD")
        self.assertEqual(sorted(changed_paths(self.repo, mid, end)),
                         ["cp dst.txt", "cp src.txt", "other.txt"])
        self.assertEqual(changed_paths(self.repo, end, end), [])
        for rev in ("", "0" * 40, "--output=x"):
            self.assertIsNone(changed_paths(self.repo, rev, end), rev)

    def test_unicode_path_not_quoted(self):
        self.assertIn("b/한글.txt", diff_text(self.repo, self.c2, self.c3, merge_base=True))


if __name__ == "__main__":
    unittest.main()

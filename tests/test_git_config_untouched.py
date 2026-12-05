"""Lab-side branch clean-up must not replace .git/config (the sandbox mounts it read-only)."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from the_lab import git_ops


def _git(args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost"] + args,
                   cwd=cwd, check=True, capture_output=True, text=True)


class ConfigIsNotReplaced(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        _git(["init", "-q", "-b", "main", "."], self.repo)
        _git(["config", "user.name", "t"], self.repo)
        _git(["config", "user.email", "t@localhost"], self.repo)
        (self.repo / "f.txt").write_text("base\n")
        _git(["add", "f.txt"], self.repo)
        _git(["commit", "-q", "-m", "base"], self.repo)
        self.config = self.repo / ".git" / "config"

    def tearDown(self):
        self.tmp.cleanup()

    def _inode(self):
        return os.stat(self.config).st_ino

    def test_delete_branch_removes_the_ref_and_keeps_the_config_file(self):
        _git(["branch", "tmp"], self.repo)
        before = self._inode()
        git_ops.delete_branch("tmp", cwd=self.repo)
        self.assertEqual(self._inode(), before, ".git/config was replaced")
        out = subprocess.run(["git", "branch", "--list", "tmp"], cwd=self.repo, capture_output=True, text=True).stdout
        self.assertEqual(out.strip(), "")

    def test_git_branch_dash_D_would_replace_it(self):
        # The behaviour of git this change works around; if git stops doing it, this test says so.
        _git(["branch", "tmp"], self.repo)
        before = self._inode()
        _git(["branch", "-D", "tmp"], self.repo)
        self.assertNotEqual(self._inode(), before)

    def test_merge_with_conflicts_cleans_up_without_replacing_the_config(self):
        for name, text in (("a", "from a\n"), ("b", "from b\n")):
            _git(["checkout", "-q", "-b", name, "main"], self.repo)
            (self.repo / "f.txt").write_text(text)
            _git(["commit", "-q", "-am", name], self.repo)
        _git(["checkout", "-q", "main"], self.repo)
        before = self._inode()
        conflicts = git_ops.create_branch_from_merge("merged", ["a", "b"], cwd=self.repo)
        self.assertEqual(conflicts, ["f.txt"])
        self.assertEqual(self._inode(), before, ".git/config was replaced by the clean-up")
        out = subprocess.run(["git", "branch", "--list", "merged"], cwd=self.repo, capture_output=True, text=True).stdout
        self.assertEqual(out.strip(), "", "the trial branch is still there")
        head = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo, capture_output=True, text=True).stdout.strip()
        self.assertEqual(head, "main")


if __name__ == "__main__":
    unittest.main()

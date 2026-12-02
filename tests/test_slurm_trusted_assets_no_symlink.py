"""Staging the trusted preamble must never write through a link shipped by the commit."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from the_lab.executors.slurm import SlurmExecutor


class TrustedAssetsStagingTest(unittest.TestCase):
    def _executor(self):
        # ssh_host "local": commands run with bash on this machine, files are copied locally.
        return SlurmExecutor("local", {"partition": "p", "shared_fs": True, "remote_base": "/tmp/jobs"})

    def _repo(self, tmp: Path, with_bin: bool = False) -> tuple[Path, Path]:
        repo = tmp / "repo"
        (repo / ".the_lab").mkdir(parents=True)
        (repo / ".the_lab" / "preamble.sh").write_text("echo trusted preamble\n")
        if with_bin:
            (repo / ".the_lab" / "bin").mkdir()
            (repo / ".the_lab" / "bin" / "tool").write_text("#!/bin/sh\necho trusted tool\n")
        script = repo / "run.sh"
        script.write_text("source .the_lab/preamble.sh\n.the_lab/bin/tool\n" if with_bin else "source .the_lab/preamble.sh\n")
        return repo, script

    def test_preamble_symlink_in_the_checkout_is_replaced_not_followed(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            repo, script = self._repo(tmp)
            victim = tmp / "victim.txt"
            victim.write_text("do not touch\n")
            worktree = tmp / "worktree"
            (worktree / ".the_lab").mkdir(parents=True)
            (worktree / ".the_lab" / "preamble.sh").symlink_to(victim)   # what a commit could ship

            self._executor()._stage_runtime_assets(repo, str(worktree), script)

            staged = worktree / ".the_lab" / "preamble.sh"
            self.assertEqual(victim.read_text(), "do not touch\n")
            self.assertFalse(staged.is_symlink())
            self.assertEqual(staged.read_text(), "echo trusted preamble\n")

    def test_lab_directory_symlink_in_the_checkout_is_replaced_not_followed(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            repo, script = self._repo(tmp)
            elsewhere = tmp / "elsewhere"
            elsewhere.mkdir()
            worktree = tmp / "worktree"
            worktree.mkdir()
            (worktree / ".the_lab").symlink_to(elsewhere)                 # the whole folder is a link

            self._executor()._stage_runtime_assets(repo, str(worktree), script)

            self.assertEqual(list(elsewhere.iterdir()), [])
            self.assertFalse((worktree / ".the_lab").is_symlink())
            self.assertEqual((worktree / ".the_lab" / "preamble.sh").read_text(), "echo trusted preamble\n")

    def test_bin_from_the_checkout_is_dropped_before_the_trusted_one_is_staged(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            repo, script = self._repo(tmp, with_bin=True)
            victim = tmp / "victim.txt"
            victim.write_text("do not touch\n")
            worktree = tmp / "worktree"
            (worktree / ".the_lab" / "bin").mkdir(parents=True)
            (worktree / ".the_lab" / "bin" / "tool").symlink_to(victim)
            (worktree / ".the_lab" / "bin" / "extra").write_text("shipped by the commit\n")

            self._executor()._stage_runtime_assets(repo, str(worktree), script)

            tool = worktree / ".the_lab" / "bin" / "tool"
            self.assertEqual(victim.read_text(), "do not touch\n")
            self.assertFalse(tool.is_symlink())
            self.assertIn("trusted tool", tool.read_text())
            self.assertFalse((worktree / ".the_lab" / "bin" / "extra").exists())

    def test_plain_checkout_still_gets_its_preamble(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            repo, script = self._repo(tmp)
            worktree = tmp / "worktree"
            worktree.mkdir()
            self.assertTrue(self._executor()._stage_runtime_assets(repo, str(worktree), script))
            self.assertEqual((worktree / ".the_lab" / "preamble.sh").read_text(), "echo trusted preamble\n")


if __name__ == "__main__":
    unittest.main()

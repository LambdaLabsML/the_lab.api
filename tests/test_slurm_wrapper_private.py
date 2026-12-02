"""The Slurm wrapper carries the run's bearer token: it is neither linked nor served."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from the_lab.executors.slurm import SlurmExecutor
from the_lab.routes import experiments as experiment_routes


class WrapperIsPrivateTest(unittest.TestCase):
    def test_wrapper_is_not_linked_into_the_experiment_dir(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            job = root / "jobs" / "inst1" / "12.3"
            job.mkdir(parents=True)
            (job / "wrapper.sh").write_text("export THE_LAB_TOKEN=secret\n")
            (job / "script.sh").write_text("echo hi\n")
            (job / "script.log").write_text("log\n")
            exp = root / "repo" / ".the_lab" / "experiments" / "12" / "3"
            exp.mkdir(parents=True)

            SlurmExecutor("local", {"remote_base": str(root / "jobs")}, instance_id="inst1").link_results("12.3", exp)

            self.assertTrue((exp / "script.log").is_symlink())
            self.assertFalse((exp / "wrapper.sh").exists())
            self.assertFalse((exp / "script.sh").exists())

    def test_wrapper_is_in_both_private_sets(self):
        self.assertIn("wrapper.sh", SlurmExecutor._LINK_SKIP)
        self.assertIn("wrapper.sh", experiment_routes._JOB_DIR_PRIVATE)
        # the two lists describe the same thing and must not drift apart
        self.assertEqual(set(SlurmExecutor._LINK_SKIP), set(experiment_routes._JOB_DIR_PRIVATE))


if __name__ == "__main__":
    unittest.main()

"""A local Slurm submission must not hand the server's credentials to jobs."""
from __future__ import annotations

import os
import subprocess
import unittest
from unittest.mock import patch

from the_lab.executors.slurm import SlurmExecutor


class LocalSlurmEnvironmentTest(unittest.TestCase):
    def test_local_slurm_commands_receive_only_the_allow_list(self):
        seen = {}

        def fake_run(argv, **kwargs):
            seen["env"] = kwargs.get("env")
            return subprocess.CompletedProcess(argv, 0, stdout="123\n", stderr="")

        server_env = {"PATH": "/usr/bin", "HOME": "/home/u", "LC_ALL": "C",
                      "SBATCH_CPUS_PER_GPU": "32", "THE_LAB_USER": "admin",
                      "THE_LAB_PASSWORD": "secret", "ANTHROPIC_API_KEY": "k",
                      "CUDA_VISIBLE_DEVICES": ""}
        executor = SlurmExecutor("local", {"partition": "p"})
        with patch.dict(os.environ, server_env, clear=True), \
                patch("the_lab.executors.slurm.subprocess.run", fake_run):
            executor._ssh("sbatch --parsable wrapper.sh")
        self.assertEqual(seen["env"], {"PATH": "/usr/bin", "HOME": "/home/u", "LC_ALL": "C",
                                       "SBATCH_CPUS_PER_GPU": "32"})

    def test_remote_ssh_keeps_default_environment(self):
        seen = {}

        def fake_run(argv, **kwargs):
            seen["env"] = kwargs.get("env", "absent")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with patch("the_lab.executors.slurm.subprocess.run", fake_run):
            SlurmExecutor("slurm-host", {"partition": "p"})._ssh("squeue")
        self.assertIsNone(seen["env"])


class SacctWithoutRestartsFieldTest(unittest.TestCase):
    def test_slurm_23_sacct_without_restarts_still_yields_terminal_evidence(self):
        calls = []

        def fake_run(argv, **kwargs):
            command = argv[-1]
            calls.append(command)
            if "Restarts" in command:
                return subprocess.CompletedProcess(argv, 1, stdout="",
                    stderr='sacct: error: Invalid field requested: "Restarts"\n')
            return subprocess.CompletedProcess(argv, 0, stderr="", stdout=(
                "1437|COMPLETED|0:0|2026-12-01T21:02:08|2026-12-01T21:02:32\n"
                "1437.batch|COMPLETED|0:0|2026-12-01T21:02:08|2026-12-01T21:02:32\n"))

        with patch("the_lab.executors.slurm.subprocess.run", fake_run):
            evidence = SlurmExecutor("local", {"partition": "p"}).accounting_status("1437")
        self.assertEqual(len(calls), 2)
        self.assertEqual(evidence["state"], "COMPLETED")
        self.assertEqual((evidence["exit_code"], evidence["signal"]), (0, 0))
        self.assertNotIn("restart_count", evidence)
        self.assertTrue(evidence["started_at"].startswith("2026-12-01T21:02:08"))
        self.assertTrue(evidence["finished_at"].startswith("2026-12-01T21:02:32"))


if __name__ == "__main__":
    unittest.main()

"""Operator switches: THE_LAB_SLURM_ONLY and THE_LAB_SANDBOX_GPU."""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from the_lab import queue as queue_mod
from the_lab import sandbox
from the_lab.runner import ExperimentRunner


class SlurmOnlyTest(unittest.TestCase):
    def test_local_resource_refused_when_slurm_only(self):
        local = queue_mod.Resource(name="local-gpu", kind="local", unit_kind="gpu", capacity=1)
        with patch.dict(os.environ, {"THE_LAB_SLURM_ONLY": "1"}):
            with self.assertRaises(ValueError):
                queue_mod._validate_resource(local)
        with patch.dict(os.environ, {"THE_LAB_SLURM_ONLY": ""}):
            queue_mod._validate_resource(local)  # default behaviour unchanged

    def test_dispatch_never_starts_locally_when_slurm_only(self):
        runner = ExperimentRunner.__new__(ExperimentRunner)

        class _Store:
            def list_all_experiments(self):
                return [{"id": 1, "label": "1.1", "status": "queued", "meta": {}}]

        runner._store = _Store()
        local = queue_mod.Resource(name="local-gpu", kind="local", unit_kind="gpu", capacity=1)

        async def fail_start(*_a, **_k):
            raise AssertionError("local start must not happen")

        runner.start = fail_start
        runner._start_slurm = fail_start
        with patch.dict(os.environ, {"THE_LAB_SLURM_ONLY": "1"}):
            asyncio.run(runner._dispatch_once([local]))


class SandboxGpuSwitchTest(unittest.TestCase):
    def test_gpu_nodes_withheld_when_switch_is_zero(self):
        fake = ["--dev-bind-try", "/dev/nvidia0", "/dev/nvidia0"]
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(sandbox, "gpu_device_binds", return_value=fake):
            repo = Path(tmp)
            with patch.dict(os.environ, {"THE_LAB_SANDBOX_GPU": "0"}):
                self.assertNotIn("/dev/nvidia0", sandbox.build_bwrap_args(repo, {}))
            with patch.dict(os.environ, {"THE_LAB_SANDBOX_GPU": ""}):
                self.assertIn("/dev/nvidia0", sandbox.build_bwrap_args(repo, {}))


class SandboxHideSwitchTest(unittest.TestCase):
    def test_listed_paths_are_masked_and_default_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"; repo.mkdir()
            hidden_dir = Path(tmp) / "munge"; hidden_dir.mkdir()
            hidden_file = Path(tmp) / "bus.sock"; hidden_file.write_text("")
            spec = f"{hidden_dir}::relative/path:{hidden_file}:{Path(tmp) / 'missing'}"
            with patch.dict(os.environ, {"THE_LAB_SANDBOX_HIDE": spec}):
                args = sandbox.build_bwrap_args(repo, {})
            joined = " ".join(args)
            self.assertIn(f"--tmpfs {hidden_dir}", joined)
            self.assertIn(f"--ro-bind /dev/null {hidden_file}", joined)
            self.assertNotIn("missing", joined)
            self.assertNotIn("relative/path", joined)
            # masks come after every other mount, just before --chdir
            self.assertLess(args.index(str(hidden_dir)), args.index("--chdir"))
            self.assertGreater(args.index(str(hidden_dir)), args.index("--dev"))
            with patch.dict(os.environ, {"THE_LAB_SANDBOX_HIDE": ""}):
                self.assertNotIn(str(hidden_dir), sandbox.build_bwrap_args(repo, {}))


if __name__ == "__main__":
    unittest.main()

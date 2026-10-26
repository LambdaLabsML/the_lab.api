"""Shared pools preserve sizing, enforce reservations and fence held work."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, AsyncMock, patch

from fastapi import HTTPException
from the_lab.deps import reject_runtime_meta_keys, LAB_WRITTEN_META_KEYS
from the_lab.executors.allocation import (
    slurm_executor_config, allocation_receipt, validate_slurm_options,
)
from the_lab.executors.slurm import SlurmExecutor
from the_lab.queue import Resource, match_resource
from the_lab.runner import ExperimentRunner
from the_lab.store import Store


def gpu():
    return Resource(name="b200-shared", kind="slurm", unit_kind="gpu", capacity=16,
                    tags=["shared-gpu", "capability-default"], executor_config={
                        "ssh_host": "local", "partition": "b200_1", "qos": "short",
                        "mem": "300G", "time": "10:00:00", "ntasks": 1,
                        "cpu_profile": "paired_24", "cpus_per_task": 48,
                        "threads_per_core": 2, "cpu_bind": "cores", "gpus": 1,
                    })


class AllocationTests(unittest.TestCase):
    def test_distinct_models_share_pool_with_distinct_sizing(self):
        pool = gpu()
        for memory in ("160G", "300G", "650G", "900G"):
            req = {"kind": "gpu", "tags": ["shared-gpu"], "units": 1}
            self.assertIs(match_resource([pool], req), pool)
            cfg = slurm_executor_config(pool, {"slurm_options": {"mem": memory, "time": "02:00:00"}}, [0])
            self.assertEqual((cfg["mem"], cfg["time"], cfg["cpus_per_task"]), (memory, "02:00:00", 48))
        self.assertEqual(pool.executor_config["mem"], "300G")

    def test_gpu_request_matches_reserved_units_in_actual_wrapper(self):
        pool = gpu()
        cfg = slurm_executor_config(pool, {}, [0, 1])
        ex = SlurmExecutor("local", cfg)
        wrapper = ex._build_wrapper("1.1", "/tmp/job", "/tmp/worktree", unit_kind="gpu", env_vars={})
        self.assertIn("#SBATCH --gres=gpu:2", wrapper)
        self.assertIn("#SBATCH --cpus-per-task=48", wrapper)

    def test_cpu_units_cover_all_task_cpus(self):
        pool = Resource(name="cpu-shared", kind="slurm", unit_kind="cpu", capacity=384,
                        executor_config={"ntasks": 1, "partition": "cpu_1", "qos": "cpu"})
        with self.assertRaisesRegex(ValueError, "must be >= 25"):
            slurm_executor_config(pool, {"slurm_options": {"ntasks": 25}}, [0])
        cfg = slurm_executor_config(pool, {"slurm_options": {"ntasks": 25}}, list(range(25)))
        self.assertEqual((cfg["ntasks"], cfg["gpus"]), (25, 0))
        self.assertIsNone(match_resource([pool], {"kind": "gpu"}))
        self.assertEqual(match_resource([pool, gpu()], {}).name, "b200-shared")
        self.assertIs(match_resource([pool, gpu()], {"kind": "cpu"}), pool)

    def test_frozen_allocation_survives_pool_default_changes(self):
        pool = gpu()
        original = slurm_executor_config(pool, {"slurm_options": {"mem": "650G"}}, [0, 1])
        meta = {"slurm_allocation": allocation_receipt(original), "slurm_options": {"mem": "160G"}}
        pool.executor_config.update(mem="900G", time="01:00:00", gpus=8)
        recovered = slurm_executor_config(pool, meta)
        self.assertEqual(allocation_receipt(recovered), allocation_receipt(original))

    def test_only_sizing_can_be_overridden(self):
        for options in ({"ssh_host": "elsewhere"}, {"remote_base": "/tmp"},
                        {"mem": "1G\n#SBATCH --exclusive"}, {"time": "00:00:00"},
                        {"qos": "short;id"}, {"ntasks": True}, {"gpus": 8}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                validate_slurm_options(options)
        with self.assertRaises(HTTPException):
            reject_runtime_meta_keys({"slurm_options": {"mem": "bad"}})
        self.assertIn("slurm_allocation", LAB_WRITTEN_META_KEYS)
        with self.assertRaises(HTTPException):
            reject_runtime_meta_keys({"slurm_allocation": {"gpus": 4}})


class HoldTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_sizing_fails_before_submission(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            idea = store.create_idea("test", [], "main"); store.save_idea(idea)
            exp = store.create_experiment(idea["id"], "bad sizing", meta={"slurm_options": {"ntasks": 25}})
            runner = ExperimentRunner.__new__(ExperimentRunner)
            runner._store = store
            pool = Resource(name="cpu-shared", kind="slurm", unit_kind="cpu", capacity=384)
            with patch("the_lab.executors.slurm.SlurmExecutor") as executor:
                result = await runner._start_slurm(exp["label"], exp, pool, [0], {})
            executor.assert_not_called()
            self.assertEqual(result["status"], "error")
            self.assertEqual(store.get_experiment(exp["label"])["status"], "failed")

    async def test_held_experiment_never_reserves_or_submits(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            idea = store.create_idea("test", [], "main"); store.save_idea(idea)
            exp = store.create_experiment(idea["id"], "held", meta={"queue_hold": True})
            store.update_experiment(exp["label"], status="queued")
            runner = ExperimentRunner.__new__(ExperimentRunner)
            runner._store, runner._allocator = store, Mock()
            runner._start_slurm = AsyncMock()
            await runner._dispatch_once([gpu()])
            runner._allocator.reserve.assert_not_called()
            runner._start_slurm.assert_not_called()
            self.assertEqual(store.get_experiment(exp["label"])["status"], "queued")


if __name__ == "__main__":
    unittest.main()

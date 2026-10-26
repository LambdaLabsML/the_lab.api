"""One GPU pool supports mixed job sizes, with no Slurm submissions."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi import HTTPException
from pydantic import ValidationError

from the_lab.deps import reject_runtime_meta_keys
from the_lab.executors.allocation import slurm_executor_config
from the_lab.executors.slurm import SlurmExecutor
from the_lab.queue import Allocator, Resource, validate_requirements
from the_lab.runner import ExperimentRunner
from the_lab.schemas import ResourceRequirements
from the_lab.store import Store


def pool():
    return Resource(name="shared-gpu", kind="slurm", unit_kind="gpu", capacity=8,
        jobs_per_unit=1.0, executor_config={"ssh_host": "local", "partition": "gpu", "gpus": 8})


class VariableGpuAllocationTests(unittest.TestCase):
    def test_eight_gpu_pool_emits_the_per_job_gpu_count_instead_of_pool_default(self):
        resource = pool()
        allocator = Allocator()
        for count in (1, 2, 4, 8):
            with self.subTest(count=count):
                assigned = allocator.reserve(str(count), resource, count)
                config = slurm_executor_config(resource, {}, assigned)
                wrapper = SlurmExecutor("local", config)._build_wrapper("1.1", "/tmp/job", "/tmp/work", unit_kind="gpu")
                self.assertIn(f"#SBATCH --gres=gpu:{count}\n", wrapper)
                self.assertEqual(config['gpus'], count)
                allocator.release(str(count))
        self.assertEqual(resource.executor_config['gpus'], 8, "pool defaults must remain unchanged")

    def test_mixed_sizes_share_capacity_without_overlap_or_partial_reservations(self):
        resource = pool()
        allocator = Allocator()
        one = allocator.reserve('one', resource, 1)
        seven = allocator.reserve('seven', resource, 7)
        self.assertEqual(set(one) | set(seven), set(range(8)))
        self.assertFalse(set(one) & set(seven))
        self.assertIsNone(allocator.reserve('all', resource, 8))
        allocator.release('one'); allocator.release('seven')
        self.assertEqual(allocator.reserve('all', resource, 8), list(range(8)))
        self.assertIsNone(allocator.reserve('too-large', resource, 9))

    def test_invalid_units_are_rejected_at_api_meta_and_allocator_boundaries(self):
        for value in (-1, True, False, 1.5, '8'):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    ResourceRequirements(units=value)
                with self.assertRaises(ValueError):
                    validate_requirements({'units': value})
                with self.assertRaises(HTTPException):
                    reject_runtime_meta_keys({'requirements': {'units': value}})
        for value in (-1, 0, True, 1.5):
            with self.subTest(reservation=value), self.assertRaises(ValueError):
                Allocator().reserve('invalid', pool(), value)
        self.assertEqual(ResourceRequirements(units=0).units, 0)
        self.assertEqual(validate_requirements({'units': 0}), {'units': 0})
        with self.assertRaises(ValidationError):
            ResourceRequirements(gpus=8)
        with self.assertRaises(ValueError):
            validate_requirements({'gpus': 8})

    def test_slurm_refuses_empty_duplicate_or_out_of_range_reservations(self):
        for assigned in ([], [0, 0], [-1], [8], [True]):
            with self.subTest(assigned=assigned), self.assertRaises(ValueError):
                slurm_executor_config(pool(), {}, assigned)


class VariableGpuDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_waits_for_all_eight_then_dispatches_the_eight_gpu_job(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder))
            idea = store.create_idea('Variable sizes', [], 'main'); store.save_idea(idea)
            small = store.create_experiment(idea['id'], 'One GPU', meta={'priority': 2, 'requirements': {'kind': 'gpu', 'units': 1}})
            large = store.create_experiment(idea['id'], 'Eight GPUs', meta={'requirements': {'kind': 'gpu', 'units': 8}})
            for exp in (small, large): store.update_experiment(exp['label'], status='queued')
            runner = ExperimentRunner.__new__(ExperimentRunner)
            runner._store, runner._allocator = store, Allocator()
            dispatched = []
            async def start(label, experiment, resource, assigned, environment):
                config = slurm_executor_config(resource, experiment['meta'], assigned)
                dispatched.append((label, config['gpus'], list(assigned), environment))
                store.update_experiment(label, status='running')
                return {'status': 'running'}
            runner._start_slurm = start
            await runner._dispatch_once([pool()])
            self.assertEqual([(label, gpus) for label, gpus, _, _ in dispatched], [(small['label'], 1)])
            self.assertEqual(store.get_experiment(large['label'])['status'], 'queued')
            self.assertNotIn('CUDA_VISIBLE_DEVICES', dispatched[0][3], 'Slurm chooses the physical GPU IDs')
            runner._allocator.release(small['label'])
            store.update_experiment(small['label'], status='completed')
            await runner._dispatch_once([pool()])
            self.assertEqual(dispatched[1][:3], (large['label'], 8, list(range(8))))
            self.assertEqual(store.get_experiment(large['label'])['meta']['assigned_units'], list(range(8)))

    async def test_invalid_legacy_meta_fails_without_reserving_or_submitting(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder))
            idea = store.create_idea('Malformed old config', [], 'main'); store.save_idea(idea)
            exp = store.create_experiment(idea['id'], 'Bad request', meta={'requirements': {'units': -1}})
            store.update_experiment(exp['label'], status='queued')
            runner = ExperimentRunner.__new__(ExperimentRunner)
            runner._store, runner._allocator = store, Allocator()
            runner._start_slurm = AsyncMock()
            await runner._dispatch_once([pool()])
            runner._start_slurm.assert_not_called()
            self.assertEqual(runner._allocator.all(), {})
            failed = store.get_experiment(exp['label'])
            self.assertEqual(failed['status'], 'failed')
            self.assertIn('requirements.units', failed['error'])

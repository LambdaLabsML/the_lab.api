"""Synthetic scheduler contracts; these tests never submit executor jobs."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import threading

import pytest

from the_lab import queue
from the_lab.queue import Allocator, QueueConfig, Resource, match_resource, validate_requirements


def gpu(name="gpu", capacity=8, **kwargs):
    return Resource(name=name, kind="slurm", unit_kind="gpu", capacity=capacity, **kwargs)


def test_duplicate_reservation_cannot_replace_existing_ownership():
    allocator = Allocator()
    first, second = gpu(), gpu("other")
    assert allocator.reserve("job", first, 2) == [0, 1]
    assert allocator.reserve("job", first, 1) is None
    assert allocator.reserve("job", second, 1) is None
    assert allocator.all() == {"job": {"resource": "gpu", "units": [0, 1]}}
    assert allocator.release("job") == {"resource": "gpu", "units": [0, 1]}
    assert allocator.release("job") is None
    assert allocator.get("job") is None
    assert allocator.reserve("job", second, 1) == [0]


def test_all_allocator_snapshots_are_independent():
    allocator, resource = Allocator(), gpu()
    assigned = allocator.reserve("job", resource, 2)
    assigned.clear()
    allocation = allocator.get("job")
    allocation["units"].append(7)
    allocation["resource"] = "wrong"
    allocations = allocator.all()
    allocations["job"]["units"].clear()
    allocations["job"]["resource"] = "wrong"
    usage = allocator.utilization(resource)
    usage["holders"][0]["units"].clear()
    assert allocator.get("job") == {"resource": "gpu", "units": [0, 1]}
    assert allocator.utilization(resource) == {
        "name": "gpu", "capacity": 8, "in_use_units": 2, "free_units": 6,
        "running_jobs": 1, "max_parallel_jobs": 8, "default_units_per_job": 1,
        "holders": [{"experiment_label": "job", "units": [0, 1]}],
    }
    assert allocator.reserve("next", resource, 6) == list(range(2, 8))


def test_ratio_limits_holders_and_release_reopens_slots():
    allocator, resource = Allocator(), gpu(jobs_per_unit=0.25)
    assert resource.default_units_per_job == 4
    assert resource.max_parallel_jobs == 2
    # Explicit smaller jobs still honor the pool's parallel-job ceiling.
    assert allocator.reserve("one", resource, 1) == [0]
    assert allocator.reserve("two", resource, 1) == [1]
    assert allocator.reserve("three", resource, 1) is None
    allocator.release("one")
    assert allocator.reserve("three", resource, 4) == [0, 2, 3, 4]


def test_restore_preserves_legacy_jobs_and_detaches_persisted_units():
    allocator, resource = Allocator(), gpu()
    allocator.reserve("stale", resource, 8)
    units = [1, 4]
    allocator.restore_from_running([
        {"label": "restored", "meta": {"assigned_resource": "gpu", "assigned_units": units}},
        {"id": 42, "meta": {"assigned_resource": "gpu", "assigned_units": [6]}},
        {"label": "pre-queue"},
        {"label": "old-meta", "meta": None},
    ])
    units.clear()
    assert allocator.all() == {
        "restored": {"resource": "gpu", "units": [1, 4]},
        "42": {"resource": "gpu", "units": [6]},
    }
    assert allocator.reserve("new", resource, 5) == [0, 2, 3, 5, 7]
    allocator.restore_from_running([])
    assert allocator.all() == {}


@pytest.mark.parametrize("meta", [
    "old-meta", {"assigned_resource": ["gpu"], "assigned_units": [0]},
    {"assigned_resource": "gpu", "assigned_units": "0"},
])
def test_restore_skips_malformed_legacy_assignments(meta):
    allocator = Allocator()
    allocator.restore_from_running([{"label": "old", "meta": meta}])
    assert allocator.all() == {}


@pytest.mark.parametrize("units, expected", [
    ([], []), ([True], []), ([-1], []), ([1, 1], [1]), (["0"], []),
    ([[0]], []), ([1, "bad", 3, True, None, -1, 1], [1, 3]),
])
def test_restore_conserves_known_units_and_empty_legacy_holders(units, expected):
    allocator, resource = Allocator(), gpu(jobs_per_unit=0.125)
    allocator.restore_from_running([
        {"label": "old", "meta": {"assigned_resource": "gpu", "assigned_units": units}},
    ])
    assert allocator.get("old") == {"resource": "gpu", "units": expected}
    assert allocator.reserve("new", resource, 1) is None
    allocator.release("old")
    assert allocator.reserve("new", resource, 1) == [0]


def test_restore_skips_missing_identifiers_and_preserves_zero_id_fallback():
    allocator = Allocator()
    assignment = {"assigned_resource": "gpu", "assigned_units": [0]}
    allocator.restore_from_running([
        {"meta": assignment},
        {"id": None, "meta": assignment},
        {"label": "", "id": None, "meta": assignment},
        {"id": 0, "meta": assignment},
    ])
    assert allocator.all() == {"0": {"resource": "gpu", "units": [0]}}


def test_concurrent_reservations_and_mutated_snapshots_preserve_ownership():
    allocator, resource = Allocator(), gpu(capacity=8)
    barrier = threading.Barrier(8)

    def reserve(index):
        barrier.wait(timeout=10)
        units = allocator.reserve(str(index), resource, 2)
        snapshot = allocator.all()
        for allocation in snapshot.values():
            allocation["units"].clear()
        return units

    with ThreadPoolExecutor(max_workers=8) as executor:
        reservations = list(executor.map(reserve, range(8)))
    successful = [units for units in reservations if units is not None]
    assert len(successful) == 4
    assert sorted(unit for units in successful for unit in units) == list(range(8))
    assert allocator.utilization(resource)["in_use_units"] == 8


@pytest.mark.parametrize("units", [None, 0, 1, 4])
def test_matching_kind_tags_and_legacy_default_counts(units):
    resource = gpu(tags=["a", "b"], jobs_per_unit=0.25)
    request = validate_requirements({"kind": "gpu", "tags": ["b", "a"], "units": units})
    assert match_resource([resource], request) is resource
    assert match_resource([resource], {"kind": "cpu"}) is None
    assert match_resource([resource], {"tags": ["missing"]}) is None


def test_matching_rejects_impossible_counts_and_preserves_default_pool_policy():
    small = gpu("small", capacity=2, tags=["capability-default"])
    big = gpu("big", capacity=8)
    assert match_resource([small, big], {}) is small
    assert match_resource([small, big], {"kind": "any", "units": 4}) is None
    assert match_resource([small, big], {"kind": "gpu", "units": 4}) is big
    assert match_resource([small, big], {"units": 9}) is None
    assert match_resource([gpu(capacity=2, jobs_per_unit=0.25)], {}) is None
    cpu = Resource(name="cpu", unit_kind="cpu", capacity=64)
    assert match_resource([small, cpu], {"units": 8}) is None
    assert match_resource([small, cpu], {"kind": "cpu", "units": 8}) is cpu


def test_requirements_copy_mutable_tags_and_preserve_nulls():
    original = {"kind": None, "tags": ["gpu"], "units": None}
    validated = validate_requirements(original)
    original["tags"].clear()
    assert validated == {"kind": None, "tags": ["gpu"], "units": None}
    assert validate_requirements(None) == {}


@pytest.mark.parametrize("requirements", [
    [], {"kind": "slurm"}, {"tags": "gpu"}, {"tags": ["gpu", 1]},
])
def test_invalid_requirements_fail_at_validation(requirements):
    with pytest.raises(ValueError):
        validate_requirements(requirements)


@pytest.fixture
def config_cache(monkeypatch):
    monkeypatch.setattr(queue, "_config_cache", None)


def test_config_cache_isolates_all_mutable_return_values(tmp_path, config_cache):
    queue.save_config(tmp_path, [gpu(tags=["kept"], executor_config={"model_server": {"port": 8000}})], QueueConfig())
    for _ in range(2):
        resources, config = queue.load_config(tmp_path)
        assert resources[0].tags == ["kept"]
        assert resources[0].executor_config["model_server"]["port"] == 8000
        assert config.paused is False
        resources[0].tags.clear()
        resources[0].executor_config["model_server"]["port"] = 9999
        config.paused = True


def test_loaded_resource_and_queue_mutations_can_be_saved(tmp_path, config_cache):
    queue.save_config(tmp_path, [gpu(executor_config={"gpus": 8})], QueueConfig())
    resources, config = queue.load_config(tmp_path)
    resources[0].capacity = 4
    resources[0].executor_config["gpus"] = 4
    resources[0].tags.append("updated")
    config.paused = True
    config.dispatch_interval_s = 5
    queue.save_config(tmp_path, resources, config)
    reloaded, reloaded_config = queue.load_config(tmp_path)
    assert reloaded[0].capacity == 4
    assert reloaded[0].executor_config == {"gpus": 4}
    assert reloaded[0].tags == ["updated"]
    assert reloaded_config == QueueConfig(paused=True, dispatch_interval_s=5)


def test_config_cache_distinguishes_repositories_with_identical_mtime(tmp_path, config_cache):
    first, second = tmp_path / "first", tmp_path / "second"
    for path, name in ((first, "first"), (second, "second")):
        queue.save_config(path, [gpu(name)], QueueConfig(paused=name == "second"))
        os.utime(path / ".the_lab" / "queue.json", ns=(1_000_000, 1_000_000))
    for path, expected in ((first, "first"), (second, "second"), (first, "first")):
        resources, config = queue.load_config(path)
        assert resources[0].name == expected
        assert config.paused == (expected == "second")


def test_config_cache_detects_atomic_replacement_with_preserved_mtime(tmp_path, config_cache):
    queue.save_config(tmp_path, [gpu("old")], QueueConfig())
    config_path = tmp_path / ".the_lab" / "queue.json"
    old_stat = config_path.stat()
    assert queue.load_config(tmp_path)[0][0].name == "old"
    queue.save_config(tmp_path, [gpu("new")], QueueConfig(paused=True))
    os.utime(config_path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    resources, config = queue.load_config(tmp_path)
    assert resources[0].name == "new"
    assert config.paused is True


def test_concurrent_config_reads_return_the_requested_repository(tmp_path, config_cache):
    paths = [tmp_path / "first", tmp_path / "second"]
    for path in paths:
        queue.save_config(path, [gpu(path.name)], QueueConfig())
    barrier = threading.Barrier(2)

    def read(path: Path):
        barrier.wait(timeout=10)
        for _ in range(50):
            resources, _ = queue.load_config(path)
            assert resources[0].name == path.name
            resources[0].tags.append("caller-local")
        assert queue.load_config(path)[0][0].tags == []

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(read, paths))

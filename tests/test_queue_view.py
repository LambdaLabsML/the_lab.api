"""Queue inspection through its normal HTTP and client-publication boundary."""
from copy import deepcopy
from dataclasses import asdict
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from the_lab.app_services import bindings
from the_lab.queue import Allocator, QueueConfig, Resource
from the_lab.routes import queue


@pytest.fixture
def queue_view(monkeypatch, tmp_path):
    records = []
    resource = Resource(name="gpu", unit_kind="gpu", capacity=4, tags=["fast"])
    config = QueueConfig(paused=True, dispatch_interval_s=3.5)
    allocator = Allocator()
    allocator.reserve("running", resource, 2)
    monkeypatch.setattr(queue.queue_mod, "load_config", lambda repo: ([resource], config))
    app = FastAPI()
    app.include_router(queue.router)
    store = SimpleNamespace(list_all_experiments=lambda: records)
    runner = SimpleNamespace(_allocator=allocator)
    with bindings.override(store=store, runner=runner, repo_dir=tmp_path), TestClient(app) as client:
        yield client, records, resource, config, allocator


def test_queue_dispatch_running_order_and_full_payload(queue_view):
    client, records, resource, config, allocator = queue_view
    detailed = {
        "id": 42, "label": "running", "idea_id": 3, "description": "training",
        "status": "running", "created_at": "2026-01-01", "started_at": "2026-01-03",
        "actual_started_at": "2026-01-04", "attempt_started_at": "2026-01-05",
        "attempt": 2, "runtime_seconds": 12.5, "queued_at": "2026-01-02",
        "finished_at": None, "tags": ["smoke"], "error": None, "metrics": {"score": 7},
        "meta": {
            "priority": "3", "requirements": {"kind": "gpu", "units": 2},
            "depends_on": ["parent"], "queue_hold": True, "queue_hold_reason": "review",
            "slurm_options": {"partition": "gpu"}, "assigned_resource": "gpu",
            "assigned_units": [0, 1], "slurm_state": "PENDING",
        },
    }
    records.extend([
        {"label": "later", "status": "queued", "created_at": "2026-01-02"},
        detailed,
        {"label": "early-running", "status": "running", "started_at": None, "meta": None},
        {"label": "high-first", "status": "pending", "meta": {"priority": 4}},
        {"label": "high-second", "status": "queued", "created_at": "2026-01-01", "meta": {"priority": 4}},
        {"label": "early", "status": "queued", "created_at": "2026-01-01", "meta": {"priority": None}},
        {"label": "ignored", "status": "draft"},
    ])
    original = deepcopy(records)
    response = client.get("/api/v1/queue")
    assert response.status_code == 200
    body = response.json()
    assert list(body) == ["queued", "running", "recent", "resources", "config"]
    assert [row["label"] for row in body["queued"]] == ["high-first", "high-second", "early", "later"]
    assert [row["label"] for row in body["running"]] == ["early-running", "running"]
    assert body["running"][1] == {
        **{key: value for key, value in detailed.items() if key != "meta"},
        **detailed["meta"], "priority": 3,
    }
    defaults = body["running"][0]
    assert defaults["requirements"] == defaults["slurm_options"] == {}
    assert defaults["depends_on"] == defaults["tags"] == []
    assert defaults["queue_hold"] is False
    assert defaults["assigned_resource"] is defaults["assigned_units"] is None
    assert body["resources"] == [{**resource.to_dict(), "utilization": allocator.utilization(resource)}]
    assert body["config"] == asdict(config)
    assert body["recent"] == []
    assert records == original


@pytest.mark.parametrize("history", [0, 1, 20, 200])
def test_recent_history_is_stable_bounded_and_falls_back_for_legacy_rows(queue_view, history):
    client, records, *_ = queue_view
    records.extend([
        {"label": "no-time-first", "status": "cancelled"},
        {"label": "fallback-tie", "status": "cancelled", "created_at": "2026-01-03"},
        {"label": "finished-tie", "status": "failed", "created_at": "2026-01-01", "finished_at": "2026-01-03"},
        {"label": "empty-finished-tie", "status": "completed", "created_at": "2026-01-03", "finished_at": ""},
        {"label": "newest", "status": "completed", "created_at": "2025-01-01", "finished_at": "2026-01-04"},
        {"label": "no-time-second", "status": "failed", "created_at": None, "finished_at": None},
        *({"label": f"older-{index}", "status": "completed", "finished_at": "2026-01-02"} for index in range(210)),
    ])
    expected = ["newest", "fallback-tie", "finished-tie", "empty-finished-tie"]
    expected += [f"older-{index}" for index in range(210)]
    expected += ["no-time-first", "no-time-second"]
    response = client.get("/api/v1/queue", params={"history": history})
    assert response.status_code == 200
    assert [row["label"] for row in response.json()["recent"]] == expected[:history]


def test_history_without_timestamps_keeps_input_order(queue_view):
    client, records, *_ = queue_view
    records.extend({"label": str(index), "status": "cancelled"} for index in range(30))
    assert [row["label"] for row in client.get("/api/v1/queue").json()["recent"]] == [str(index) for index in range(20)]


@pytest.mark.parametrize("history", [0, 1])
def test_only_selected_history_rows_are_projected(queue_view, history):
    client, records, *_ = queue_view

    class UnprojectableMeta:
        def get(self, *args):
            raise AssertionError("discarded history metadata must not be read")

    records.extend([
        {"label": "old", "status": "completed", "finished_at": "2026-01-01", "meta": UnprojectableMeta()},
        {"label": "new", "status": "completed", "finished_at": "2026-01-02"},
    ])
    assert [row["label"] for row in client.get("/api/v1/queue", params={"history": history}).json()["recent"]] == ["new"][:history]


@pytest.mark.parametrize("history", [-1, 201, "invalid", "1.5"])
def test_history_query_validation(queue_view, history):
    client, *_ = queue_view
    assert client.get("/api/v1/queue", params={"history": history}).status_code == 422


def test_queue_publishes_safe_nested_values_without_mutating_records(queue_view):
    client, records, *_ = queue_view
    records.append({
        "label": "done", "status": "completed", "description": "api_key=private-description",
        "error": "Bearer private-error", "metrics": {"score": 2, "api_key": "private-metric"},
        "meta": {"requirements": {"api_key": "private-requirement", "kind": "gpu"}},
    })
    original = deepcopy(records)
    response = client.get("/api/v1/queue")
    assert response.status_code == 200
    row = response.json()["recent"][0]
    assert row["description"] == "api_key=[REDACTED]"
    assert row["error"] == "Bearer [REDACTED]"
    assert row["metrics"] == {"score": 2}
    assert row["requirements"] == {"kind": "gpu"}
    assert records == original

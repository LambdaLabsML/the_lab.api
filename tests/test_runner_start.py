"""Local runner validation without starting experiment processes."""

import asyncio

from the_lab.runner import ExperimentRunner
from the_lab.store import Store


def test_missing_script_marks_experiment_failed(tmp_path):
    store = Store(tmp_path)
    idea = store.create_idea("missing script", [], "main")
    store.save_idea(idea)
    experiment = store.create_experiment(idea["id"], "run")
    runner = ExperimentRunner(store)

    result = asyncio.run(runner.start(experiment["label"]))

    assert result["status"] == "error"
    assert "script not found" in result["reason"]
    updated = store.get_experiment(experiment["label"])
    assert updated is not None
    assert updated["status"] == "failed"
    assert updated["status_msg"] == "error: script not found"
    assert updated["error"] == result["reason"]
    assert updated["finished_at"] is not None
